"""Build one topic priority export: movie/TV salience rows + book v2 rows from the local database.

Movie/TV: rows of a salience export (topic_priority.csv of one mt run), kept as they are.
Books: every active topic of a current book-topic-v2* release. central -> primary; a work
with no central topic gets its first topic (major before minor, extraction order) as
primary; the rest secondary. Book topics still on v1 are left out (provider rule).

Checks before writing: no duplicate topic, every topic active, every covered work has a
primary. Writes <out>/topic_priority.csv and manifest.json; load it with load_topic_priority.

Usage:
  python -m build_relations.enrichment_v2.pipeline.serving_addon.build_topic_priority \
      --mt-csv .../exports/mt_salience_final1/topic_priority.csv \
      --policy-version 'mt-salience-v1:central-or-core@mt_salience_final1+book_v2' --out DIR
"""

import argparse
import csv
import hashlib
import json
from collections import Counter
from pathlib import Path

from ..incremental.sync_extraction import connect_local

BOOK_SQL = """
WITH b AS (
    SELECT a.content_id, a.topic_id, t.raw_topic->>'salience' AS salience,
           row_number() OVER (
               PARTITION BY a.content_id
               ORDER BY CASE t.raw_topic->>'salience'
                            WHEN 'central' THEN 0 WHEN 'major' THEN 1 ELSE 2 END,
                        t.topic_index
           ) AS rk
    FROM enrichment.active_topics a
    JOIN enrichment.topic_candidate t USING (topic_id)
    WHERE a.release_version LIKE 'book-topic-v2%%'
)
SELECT 'topic:' || topic_id AS topic_key,
       CASE WHEN salience = 'central' OR rk = 1 THEN 'primary' ELSE 'secondary' END AS priority,
       salience
FROM b ORDER BY topic_id
"""

CHECK_SQL = """
SELECT a.content_type,
       count(DISTINCT a.content_id) AS works,
       count(DISTINCT a.content_id) FILTER (WHERE p.priority = 'primary') AS works_with_primary
FROM unnest(%s::text[], %s::text[]) AS p(topic_key, priority)
JOIN enrichment.active_topics a ON 'topic:' || a.topic_id = p.topic_key
GROUP BY 1 ORDER BY 1
"""


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mt-csv", type=Path, required=True)
    parser.add_argument("--policy-version", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    mt = [dict(r, policy_version=args.policy_version) for r in csv.DictReader(args.mt_csv.open())]
    with connect_local() as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        book = [
            {"topic_key": k, "priority": p, "policy_version": args.policy_version, "salience": s}
            for k, p, s in conn.execute(BOOK_SQL).fetchall()
        ]
        rows = mt + book
        keys = [r["topic_key"] for r in rows]
        dup = len(keys) - len(set(keys))
        coverage = conn.execute(CHECK_SQL, (keys, [r["priority"] for r in rows])).fetchall()
        active = sum(w for _, w, _ in coverage)
        matched = conn.execute(
            "SELECT count(*) FROM enrichment.active_topics WHERE 'topic:' || topic_id = ANY(%s)", (keys,)
        ).fetchone()[0]

    checks = {
        "all_topics_active": matched == len(keys),
        "no_duplicates": dup == 0,
        "books_present": len(book) > 0,
        "every_work_has_primary": all(w == wp for _, w, wp in coverage),
    }
    args.out.mkdir(parents=True, exist_ok=True)
    out_csv = args.out / "topic_priority.csv"
    with out_csv.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["topic_key", "priority", "policy_version", "salience"])
        w.writeheader()
        w.writerows(rows)
    count = lambda rs: dict(Counter(r["priority"] for r in rs))  # noqa: E731
    manifest = {
        "policy_version": args.policy_version,
        "rows": len(rows),
        "primary": sum(r["priority"] == "primary" for r in rows),
        "movie_tv": {"rows": len(mt), **count(mt), "source": str(args.mt_csv)},
        "book_v2": {"rows": len(book), **count(book)},
        "coverage": [{"content_type": t, "works": w, "works_with_primary": wp} for t, w, wp in coverage],
        "covered_works": active,
        "checks": checks,
        "status": "PASS" if all(checks.values()) else "FAIL",
        "csv_sha256": hashlib.sha256(out_csv.read_bytes()).hexdigest(),
    }
    (args.out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1))
    print(json.dumps(manifest, ensure_ascii=False, indent=1))
    if manifest["status"] != "PASS":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
