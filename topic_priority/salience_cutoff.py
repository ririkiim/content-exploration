# Create and validate one salience run from the finished LLM results (PASS/FAIL, no activation).

import argparse
import hashlib
import json
import time
from collections import Counter
from datetime import datetime

from paths import TOPIC_PRIORITY_DIR as H
from topic_priority import build_features as bf
from topic_priority import salience_judge as P

PRIORITY_POLICY = "mt-salience-v1:central-or-core"   # 확정 (08_finalize/final_policy.json)


def priority(sal, core):
    return "primary" if sal == "central" or core else "secondary"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--cutoff", help="이 시각 이후에 끝난 LLM 결과는 쓰지 않음 (로컬 시각, ISO)")
    a = ap.parse_args()
    t0 = time.perf_counter()
    cut = datetime.fromisoformat(a.cutoff).timestamp() if a.cutoff else None
    topics = [t for t in json.loads(bf.DEFAULTS["topics"].read_text()) if t["content_type"] in ("movie", "tv")]
    by = {}
    for t in topics:
        by.setdefault(int(t["content_id"]), []).append(int(t["topic_id"]))
    rows, cnt = [], Counter()
    for cid, tids in sorted(by.items()):
        tids = sorted(tids)
        d = P.RUNS / str(cid) / "r1"
        v = json.loads((d / "validation.json").read_text()) if (d / "validation.json").exists() else None
        use = None
        if len(tids) == 1:
            src = "SINGLE_TOPIC"
        elif not v or v.get("status") != "PASSED" or not (d / "response.json").exists():
            src = "FALLBACK_HEURISTIC"; cnt["no_llm" if not v else f"llm_{v.get('status')}"] += 1
        elif cut and (d / "validation.json").stat().st_mtime > cut:
            src = "FALLBACK_HEURISTIC"; cnt["after_cutoff"] += 1
        elif v.get("prompt_sha256") != P.PROMPT_SHA:
            src = "FALLBACK_HEURISTIC"; cnt["prompt_mismatch"] += 1
        else:
            resp = json.loads((d / "response.json").read_text())
            if sorted(t["topic_id"] for t in resp["topics"]) != tids:
                src = "FALLBACK_HEURISTIC"; cnt["stale_topic_set"] += 1
            else:
                src = "LLM"; use = resp
        cnt[src] += 1
        if use:
            core = set(use["core"])
            for t in use["topics"]:
                c = t["topic_id"] in core
                rows.append((a.run_id, cid, t["topic_id"], t["salience"], t["rank"], t["type"], t["reason"], c,
                             src, priority(t["salience"], c)))
        else:
            for i, tid in enumerate(tids, 1):
                rows.append((a.run_id, cid, tid, None, i if src == "SINGLE_TOPIC" else None, None, None, None, src, None))
    import psycopg
    with psycopg.connect(bf.load_dsn("DATABASE_URL"), autocommit=True) as conn:
        with conn.transaction():
            conn.execute("ALTER TABLE topic_quality_v1.topic_salience_row ADD COLUMN IF NOT EXISTS source text")
            conn.execute("ALTER TABLE topic_quality_v1.topic_salience_row ADD COLUMN IF NOT EXISTS priority text")
            conn.execute("ALTER TABLE topic_quality_v1.topic_salience_run ADD COLUMN IF NOT EXISTS priority_policy text")
            conn.execute("ALTER TABLE topic_quality_v1.topic_salience_run ADD COLUMN IF NOT EXISTS cutoff_at timestamptz")
            st = conn.execute("SELECT validation_status, activated_at FROM topic_quality_v1.topic_salience_run WHERE run_id=%s", (a.run_id,)).fetchone()
            if st:
                assert st[1] is None, "활성화된 run 은 다시 쓰지 않음"
                conn.execute("DELETE FROM topic_quality_v1.topic_salience_row WHERE run_id=%s", (a.run_id,))
                conn.execute("DELETE FROM topic_quality_v1.topic_salience_run WHERE run_id=%s", (a.run_id,))
            conn.execute("""INSERT INTO topic_quality_v1.topic_salience_run (run_id, model, prompt_version, prompt_sha256, priority_policy, cutoff_at)
                            VALUES (%s,%s,%s,%s,%s,%s)""", (a.run_id, P.MODEL, P.PROMPT_VERSION, P.PROMPT_SHA, PRIORITY_POLICY,
                                                          datetime.fromtimestamp(cut).astimezone() if cut else None))
            with conn.cursor().copy("COPY topic_quality_v1.topic_salience_row (run_id, content_id, topic_id, salience, rank, type, reason, is_core, source, priority) FROM STDIN") as cp:
                for r in rows:
                    cp.write_row(r)
        q = lambda s: conn.execute(s, (a.run_id,)).fetchone()[0]
        R = "FROM topic_quality_v1.topic_salience_row WHERE run_id=%s"
        checks = {
            "all_mt_topics_once": q(f"SELECT count(*) {R}") == len(topics) and q(f"SELECT count(DISTINCT topic_id) {R}") == len(topics),
            "works": q(f"SELECT count(DISTINCT content_id) {R}") == len(by),
            "llm_enums_valid": q(f"SELECT count(*) {R} AND source='LLM' AND (salience NOT IN ('central','major','minor') OR type NOT IN ('THEME','MOTIF','EVENT','SETTING','META') OR priority NOT IN ('primary','secondary'))") == 0,
            "llm_rank_permutation": q(f"SELECT count(*) FROM (SELECT content_id, count(*) n, min(rank) mn, max(rank) mx, count(DISTINCT rank) d {R} AND source='LLM' GROUP BY 1) x WHERE NOT (mn=1 AND mx=n AND d=n)") == 0,
            "llm_core_1_3": q(f"SELECT count(*) FROM (SELECT content_id, sum(is_core::int) c {R} AND source='LLM' GROUP BY 1) x WHERE c NOT BETWEEN 1 AND 3") == 0,
            "fallback_empty": q(f"SELECT count(*) {R} AND source<>'LLM' AND (salience IS NOT NULL OR priority IS NOT NULL)") == 0,
            "one_source_per_work": q(f"SELECT count(*) FROM (SELECT content_id {R} GROUP BY 1 HAVING count(DISTINCT source)>1) x") == 0,
        }
        status = "PASS" if all(checks.values()) else "FAIL"
        dist = {"sources_works": dict(cnt),
                "salience": dict(conn.execute(f"SELECT salience, count(*) {R} AND source='LLM' GROUP BY 1", (a.run_id,)).fetchall()),
                "type": dict(conn.execute(f"SELECT type, count(*) {R} AND source='LLM' GROUP BY 1", (a.run_id,)).fetchall()),
                "priority": dict(conn.execute(f"SELECT priority, count(*) {R} AND source='LLM' GROUP BY 1", (a.run_id,)).fetchall())}
        rep = {"checks": checks, "distribution": dist, "rows": len(rows), "seconds": round(time.perf_counter() - t0, 1),
               "rows_sha256": hashlib.sha256(json.dumps(rows, ensure_ascii=False).encode()).hexdigest()}
        conn.execute("UPDATE topic_quality_v1.topic_salience_run SET validation_status=%s, validation_report=%s WHERE run_id=%s AND validation_status='PENDING'",
                     (status, json.dumps(rep, ensure_ascii=False), a.run_id))
    rep["status"] = status
    (H / "reports").mkdir(exist_ok=True)
    (H / "reports" / f"salience_{a.run_id}.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1))
    print(json.dumps(rep, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
