# Load contextual ranking artifacts (relevance, overlap) into serving_integration_v1.

import argparse
import hashlib
import json
from pathlib import Path

from psycopg.rows import tuple_row
from .sync_extraction import connect_local

p = argparse.ArgumentParser()
p.add_argument("artifact_dir", type=Path)
p.add_argument("--apply", action="store_true")
a = p.parse_args()

policy = json.loads((a.artifact_dir / "policy.json").read_text())
assert policy["version"] == "contextual-ranking-v1"

specs = [
    ("contextual_relevance_v1", "relevance.tsv",
     "content_key,concept_key", "relevance", "relevance_count"),
    ("contextual_overlap_v1", "duplicates.tsv",
     "left_key,right_key", "similarity", "duplicate_pair_count"),
]

with connect_local() as conn:
    conn.row_factory = tuple_row
    conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
    conn.execute("SET LOCAL jit=off")
    conn.execute("SET LOCAL work_mem='64MB'")
    conn.execute("SET LOCAL max_parallel_workers_per_gather=0")
    conn.execute("SET LOCAL lock_timeout='5s'")
    conn.execute("SET LOCAL statement_timeout='300s'")

    conn.execute("""
        SELECT pg_advisory_xact_lock(
            hashtextextended('content_policy_v1.refresh', 0)
        )
    """)

    conn.execute("""
        SELECT pg_advisory_xact_lock(
            hashtext('contextual-ranking-v1')
        )
    """)

    for table, filename, keys, score, count_key in specs:
        target = "serving_integration_v1." + table
        tmp = "stage_" + table
        k1, k2 = keys.split(",")
        raw = (a.artifact_dir / filename).read_bytes()

        assert hashlib.sha256(raw).hexdigest() == \
            policy["artifact_sha256"][filename]

        conn.execute(f"""
            CREATE TEMP TABLE {tmp}
            (LIKE {target} INCLUDING ALL) ON COMMIT DROP
        """)

        with conn.cursor().copy(
            f"COPY {tmp} ({keys},{score}) FROM STDIN"
        ) as copy:
            copy.write(raw)

        count = conn.execute(
            f"SELECT count(*) FROM {tmp}"
        ).fetchone()[0]

        assert count == policy[count_key] and count > 0
        conn.execute(f"ANALYZE {tmp}")

        for key in (k1, k2):
            missing = conn.execute(f"""
                SELECT count(*)
                FROM {tmp} s
                LEFT JOIN graph_store_v1.node n
                  ON n.node_key = s.{key}
                WHERE n.node_key IS NULL
            """).fetchone()[0]
            assert missing == 0, (table, key, missing)

        before, added, updated, removed = conn.execute(f"""
            SELECT
                count(a.{k1}),
                count(*) FILTER (WHERE a.{k1} IS NULL),
                count(*) FILTER (
                    WHERE a.{k1} IS NOT NULL
                      AND b.{k1} IS NOT NULL
                      AND a.{score} IS DISTINCT FROM b.{score}
                ),
                count(*) FILTER (WHERE b.{k1} IS NULL)
            FROM {target} a
            FULL JOIN {tmp} b USING ({keys})
        """).fetchone()

        conn.execute(f"""
            LOCK TABLE {target} IN SHARE ROW EXCLUSIVE MODE
        """)

        conn.execute(f"""
            DELETE FROM {target} a
            WHERE NOT EXISTS (
                SELECT 1 FROM {tmp} b
                WHERE a.{k1}=b.{k1}
                  AND a.{k2}=b.{k2}
            )
        """)

        conn.execute(f"""
            INSERT INTO {target} AS a ({keys},{score})
            SELECT {keys},{score} FROM {tmp}
            ON CONFLICT ({keys}) DO UPDATE
            SET {score}=EXCLUDED.{score}
            WHERE a.{score} IS DISTINCT FROM EXCLUDED.{score}
        """)

        diff = conn.execute(f"""
            SELECT count(*)
            FROM {target} a
            FULL JOIN {tmp} b USING ({keys})
            WHERE a.{score} IS DISTINCT FROM b.{score}
        """).fetchone()[0]

        assert diff == 0
        assert before + added - removed == count

        conn.execute(f"ANALYZE {target}")

        print(json.dumps({
            "table": table,
            "before": before,
            "after": count,
            "added": added,
            "updated": updated,
            "removed": removed,
            "unchanged": before - updated - removed,
            "diff": diff
        }, indent=2))

    if a.apply:
        conn.commit()
        print("RANKING COMMIT PASS")
    else:
        conn.rollback()
        print("RANKING DRY RUN PASS")
