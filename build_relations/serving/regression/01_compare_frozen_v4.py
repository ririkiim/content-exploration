import hashlib
import json
import os
import sys
from pathlib import Path
from decimal import Decimal, ROUND_HALF_EVEN
from itertools import zip_longest

import psycopg
from dotenv import load_dotenv

load_dotenv(dotenv_path=Path.cwd()/".env")

base=Path.home()/"Downloads/KONTEXT_regression_v1"
manifest=json.loads((base/"regression_manifest.json").read_text())
times=set(manifest["excluded_top_level_fields"])
scores=set(manifest["normalized_score_fields"])

def normalize(v,key=None):
    if isinstance(v,dict):
        return {k:normalize(x,k) for k,x in v.items()}
    if isinstance(v,list):
        return [normalize(x,key) for x in v]
    if isinstance(v,Decimal) and key in scores:
        return v.quantize(
            Decimal("0.000001"),rounding=ROUND_HALF_EVEN)
    return v

def encode(v):
    if isinstance(v,Decimal):
        return "0" if v==0 else format(v.normalize(),"f")
    if isinstance(v,dict):
        return "{"+",".join(
            encode(k)+":"+encode(v[k]) for k in sorted(v)
        )+"}"
    if isinstance(v,list):
        return "["+",".join(map(encode,v))+"]"
    return json.dumps(v,ensure_ascii=False,
                      separators=(",",":"),allow_nan=False)

specs={
    "book_eligibility":("public.book_service_effective_v3","content_id"),
    "graph_nodes":("serving_v2.node","node_key"),
    "graph_edges":("serving_v2.edge","edge_key"),
    "b04_manifest":(
        "serving_integration_v1.b04_serving_manifest_v1","policy_version"),
    "book_v3_manifest":(
        "public.book_service_policy_manifest_v3","policy_version"),
}

failed=False
with psycopg.connect(os.environ["ENRICHMENT_DB_DSN"]) as conn:
    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    conn.execute("SET LOCAL statement_timeout='600s'")
    conn.execute("SET LOCAL max_parallel_workers_per_gather=0")

    for name,(table,pk) in specs.items():
        path=base/f"{name}.normalized.jsonl"
        expected=manifest["datasets"][name]
        h=hashlib.sha256()
        baseline_hash=hashlib.sha256()
        count=diff=0
        order=pk if pk=="content_id" else f'{pk} COLLATE "C"'
        seen=set()
        with path.open("rb") as f, conn.cursor(name="reg_"+name) as cur:
            cur.execute(
                f"SELECT to_jsonb(t)::text FROM {table} t ORDER BY {order}")
            for old,new in zip_longest(f,cur):
                if old is not None:
                    baseline_hash.update(old)
                if new is not None:
                    row=json.loads(new[0],parse_float=Decimal)
                    assert row[pk] not in seen
                    seen.add(row[pk])
                    row={k:v for k,v in row.items() if k not in times}
                    current=(encode(normalize(row))+"\n").encode("utf-8")
                    h.update(current)
                    count+=1
                else:
                    current=None
                if old!=current:
                    diff+=1
        assert baseline_hash.hexdigest()==expected["sha256"], name
        ok=(diff==0 and count==expected["rows"]
            and h.hexdigest()==expected["sha256"])
        failed |= not ok
        print(name,"PASS" if ok else "FAIL",
              "rows=",count,"line_diff=",diff,flush=True)

print("=== REGRESSION", "FAIL" if failed else "PASS","===")
print("DB 변경 없음")
sys.exit(int(failed))
