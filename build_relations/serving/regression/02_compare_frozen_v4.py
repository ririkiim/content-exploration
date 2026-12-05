import os, json, hashlib, sys
from pathlib import Path
from collections import Counter
from decimal import Decimal
from datetime import datetime

import psycopg
from psycopg import sql
from dotenv import load_dotenv
from regression_common_v2 import (
    require, sha256, encode, project, ordered_rows, merge
)

load_dotenv(dotenv_path=Path.cwd()/".env")
base = Path(os.environ["KONTEXT_REGRESSION_BASE"])
manifest = json.loads((base/"regression_manifest.json").read_text())
scores = set(manifest["normalized_score_fields"])
folder = Path(__file__).resolve().parent
contract_path = Path(os.environ.get(
    "KONTEXT_REGRESSION_CONTRACT",
    str(folder/"regression_contract_v2.json")
))

tables = {
    "book_eligibility": "public.book_service_effective_v3",
    "graph_nodes": "serving_v2.node",
    "graph_edges": "serving_v2.edge",
    "b04_manifest": "serving_integration_v1.b04_serving_manifest_v1",
    "book_v3_manifest": "public.book_service_policy_manifest_v3"
}

def parse(line):
    return json.loads(line, parse_float=Decimal)

contract = {}
print("=== 1. Baseline integrity ===", flush=True)

for name, meta in manifest["datasets"].items():
    path = base/f"{name}.normalized.jsonl"
    require(sha256(path)==meta["sha256"], f"Hash mismatch: {name}")
    with path.open() as f:
        columns = sorted(parse(next(f)).keys())
    contract[name] = {
        "primary_key": meta["primary_key"],
        "columns": columns,
        "baseline_sha256": meta["sha256"],
        "rows": meta["rows"],
        "source": tables[name]
    }
    print(name, "PASS", flush=True)

if contract_path.exists():
    require(json.loads(contract_path.read_text())==contract,
            "Frozen column contract mismatch")
else:
    with contract_path.open("x") as f:
        json.dump(contract,f,ensure_ascii=False,indent=2)

stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
out = base.parent/"regression_runs"/stamp
out.mkdir(parents=True,exist_ok=False)
report = {}
failed = False

print("\n=== 2. Key-based regression ===", flush=True)

with psycopg.connect(os.environ["ENRICHMENT_DB_DSN"]) as conn:
    conn.execute(
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    conn.execute("SET LOCAL statement_timeout='600s'")
    conn.execute("SET LOCAL max_parallel_workers_per_gather=0")

    for name, spec in contract.items():
        pk = spec["primary_key"]
        cols = spec["columns"]
        source = tables[name]
        table = sql.Identifier(*source.split("."))
        order = sql.Identifier(pk)
        if pk != "content_id":
            order += sql.SQL(' COLLATE "C"')

        query = sql.SQL(
            "SELECT to_jsonb(t)::text FROM "
            "(SELECT {} FROM {}) t ORDER BY {}"
        ).format(
            sql.SQL(",").join(map(sql.Identifier,cols)),
            table, order
        )

        counts = Counter()
        fields = Counter()
        h = hashlib.sha256()

        with (base/f"{name}.normalized.jsonl").open() as f, \
             (out/f"{name}.diff.jsonl").open("x") as d, \
             conn.cursor(name="reg2_"+name) as cur:

            cur.execute(query)
            old = ordered_rows((parse(line) for line in f),pk)
            new = ordered_rows(
                (project(parse(r[0]),cols,scores) for r in cur),pk)

            for kind,key,a,b in merge(old,new):
                if b is not None:
                    counts["CURRENT"] += 1
                    h.update((encode(b)+"\n").encode())
                if kind == "MATCHED":
                    changed = [k for k in cols
                               if encode(a[k])!=encode(b[k])]
                    if not changed:
                        counts["UNCHANGED"] += 1
                        continue
                    kind = "CHANGED"
                    fields.update(changed)
                else:
                    changed = []

                counts[kind] += 1
                d.write(encode({
                    "kind":kind,"id":key,
                    "changed_fields":changed,
                    "before":a,"after":b
                })+"\n")

        ok = (
            counts["CURRENT"] == spec["rows"]
            and not any(counts[k] for k in
                        ["ADDED","REMOVED","CHANGED"])
            and h.hexdigest() == spec["baseline_sha256"]
        )
        failed |= not ok
        report[name] = {
            "pass":ok, "counts":dict(counts),
            "changed_fields":dict(fields),
            "sha256":h.hexdigest()
        }
        print(name,"PASS" if ok else "FAIL",
              "rows=",counts["CURRENT"],
              "added=",counts["ADDED"],
              "removed=",counts["REMOVED"],
              "changed=",counts["CHANGED"],flush=True)

(out/"report.json").write_text(
    json.dumps(report,ensure_ascii=False,indent=2))

print("\n=== R05-D REGRESSION V2",
      "FAIL" if failed else "PASS","===")
print("Report:",out)
print("DB 변경 없음")
sys.exit(int(failed))
