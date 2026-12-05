import argparse
import hashlib
import json
import os
from pathlib import Path

import psycopg
from dotenv import load_dotenv

parser = argparse.ArgumentParser()
parser.add_argument("artifact_dir", type=Path)
parser.add_argument("--apply", action="store_true")
args = parser.parse_args()

d = args.artifact_dir
policy = json.loads((d / "policy.json").read_text())
assert policy["version"] == "contextual-ranking-v1"

load_dotenv(Path.cwd() / ".env")

specs = [
    ("contextual_relevance_v1", "relevance.tsv",
     "content_key,concept_key", "relevance", "relevance_count"),
    ("contextual_overlap_v1", "duplicates.tsv",
     "left_key,right_key", "similarity", "duplicate_pair_count"),
]

with psycopg.connect(os.environ["ENRICHMENT_DB_DSN"]) as conn:
    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    conn.execute("SET LOCAL lock_timeout='5s'")
    conn.execute("SET LOCAL statement_timeout='180s'")
    conn.execute("SET LOCAL jit=off")

    if args.apply:
        conn.execute("""
            SELECT pg_advisory_xact_lock(
                hashtext('contextual-ranking-v1')
            )
        """)

    for table, filename, keys, score, count_key in specs:
        target = "serving_integration_v1." + table
        tmp = "stage_" + table
        raw = (d / filename).read_bytes()
        expected = policy.get("artifact_sha256", {}).get(filename)
        if expected is not None:
            assert hashlib.sha256(raw).hexdigest() == expected, filename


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

        for key in keys.split(","):
            missing = conn.execute(f"""
                SELECT count(*) FROM {tmp} s
                LEFT JOIN service_api_v1.node n
                  ON n.node_key=s.{key}
                WHERE n.node_key IS NULL
            """).fetchone()[0]
            assert missing == 0, (table, key, missing)

        if args.apply:
            conn.execute(f"DELETE FROM {target}")
            conn.execute(f"""
                INSERT INTO {target} ({keys},{score})
                SELECT {keys},{score} FROM {tmp}
            """)
            conn.execute(f"ANALYZE {target}")

        diff = conn.execute(f"""
            SELECT count(*) FROM {target} a
            FULL JOIN {tmp} b USING ({keys})
            WHERE a.{score} IS DISTINCT FROM b.{score}
        """).fetchone()[0]

        print(filename, "rows:", count, "diff:", diff)
        print("SHA256:", hashlib.sha256(raw).hexdigest())
        assert diff == 0, (table, diff)

    if args.apply:
        conn.commit()
        print("Ranking load: PASS")
    else:
        conn.rollback()
        print("Ranking verification: PASS")
