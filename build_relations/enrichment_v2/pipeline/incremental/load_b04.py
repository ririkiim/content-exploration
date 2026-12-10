import argparse
import json
import re
from collections import Counter

from psycopg import sql
from psycopg.types.json import Jsonb

if __package__:
    from .sync_extraction import connect_local
else:
    from sync_extraction import connect_local
if __package__:
    from .prepare_b04_evidence import BASE, read, rows, sha
else:
    from prepare_b04_evidence import BASE, read, rows, sha

SCHEMA = "serving_integration_v1"
VIEW = f"{SCHEMA}.topic_relation_candidate"
HOLD = f"{SCHEMA}.b04_review_hold_snapshot_v1"

def ident(name):
    return sql.Identifier(SCHEMA, name)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--candidate-dir", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    assert re.fullmatch(r"\d{8}T\d+Z", args.snapshot)

    base = BASE / args.snapshot / args.candidate_dir
    ranking = base / "evidence_ranking_v1"
    serving = ranking / "serving_policy_v1"

    manifest = read(serving / "manifest.json")
    path = serving / "serving_candidates.jsonl"

    assert manifest["snapshot_id"] == args.snapshot
    assert sha(path) == manifest["output_sha256"]["serving"]

    data = list(rows(path))
    assert len(data) == manifest["serving_count"]

    suffix = args.snapshot.lower()
    new_table = f"b04_serving_snapshot_r{suffix}"
    new_manifest = f"b04_serving_manifest_r{suffix}"

    with connect_local() as conn:
        conn.execute(
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
        )
        conn.execute("SET LOCAL jit = off")
        conn.execute("SET LOCAL lock_timeout = '5s'")
        conn.execute("SET LOCAL statement_timeout = '300s'")

        conn.execute("""
            SELECT pg_advisory_xact_lock(
                hashtextextended('content_policy_v1.refresh', 0)
            )
        """)

        active_release = conn.execute("""
            SELECT DISTINCT release_id
            FROM dictionary_quality_v1.active_mapping
        """).fetchall()

        assert active_release == [
            (manifest["dictionary_release_id"],)
        ]

        active_b03 = conn.execute("""
            SELECT DISTINCT policy_id
            FROM serving_integration_v1.topic_concept_link
        """).fetchall()

        assert active_b03 == [(manifest["b03_policy"],)]

        definition = conn.execute(
            "SELECT pg_get_viewdef(%s::regclass, true)",
            (VIEW,)
        ).fetchone()[0]

        old_table = re.search(
            rf"FROM {SCHEMA}\.(b04_serving_snapshot_\w+) n\b",
            definition
        ).group(1)

        old_manifest = re.search(
            rf"JOIN {SCHEMA}\.(b04_serving_manifest_\w+) m\b",
            definition
        ).group(1)

        assert old_table != new_table

        before = {
            (a, b): tier
            for a, b, tier in conn.execute(f"""
                SELECT source_topic_id, target_topic_id,
                       candidate_lane
                FROM {VIEW}
                WHERE integration_candidate_eligible
            """)
        }

        holds = conn.execute(
            f"SELECT count(*) FROM {HOLD}"
        ).fetchone()[0]

        for target, parent in (
            (new_table, old_table),
            (new_manifest, old_manifest)
        ):
            conn.execute(sql.SQL("""
                CREATE TABLE {} (LIKE {} INCLUDING ALL)
            """).format(ident(target), ident(parent)))

            # LIKE does not copy foreign keys.
            fks = conn.execute("""
                SELECT pg_get_constraintdef(oid)
                FROM pg_constraint
                WHERE conrelid = %s::regclass
                  AND contype = 'f'
            """, (f"{SCHEMA}.{parent}",)).fetchall()

            for (fk,) in fks:
                conn.execute(sql.SQL(
                    "ALTER TABLE {} ADD {}"
                ).format(ident(target), sql.SQL(fk)))

        with conn.cursor() as cur:
            with cur.copy(sql.SQL("""
                COPY {} (
                    source_topic_id, target_topic_id,
                    source_content_id, target_content_id,
                    candidate_tier, ce_score, ranking_score,
                    source_topic_rank, relation_accepted,
                    service_activated, quality_gate_passed,
                    payload
                ) FROM STDIN
            """).format(ident(new_table))) as cp:

                for r in data:
                    assert r["proposed_serving_tier"] in (
                        "PRIMARY", "EXPANSION"
                    )
                    assert r["ce_score"] > -3
                    assert not r["relation_accepted"]
                    assert not r["service_activated"]
                    assert not r["quality_gate_passed"]

                    cp.write_row((
                        r["source_topic_id"],
                        r["target_topic_id"],
                        r["source_content_id"],
                        r["target_content_id"],
                        r["proposed_serving_tier"],
                        r["ce_score"],
                        r["ranking_score"],
                        r["source_topic_rank"],
                        False, False, False, Jsonb(r)
                    ))

        conn.execute(sql.SQL("""
            INSERT INTO {} (
                policy_version, snapshot_id,
                input_sha256, manifest, created_at
            )
            VALUES (%s,%s,%s,%s,now())
        """).format(ident(new_manifest)), (
            manifest["policy_version"],
            args.snapshot,
            manifest["output_sha256"]["ranked"],
            Jsonb(manifest)
        ))

        invalid = conn.execute(sql.SQL("""
            WITH endpoints AS (
                SELECT source_topic_id AS tid,
                       source_content_id AS cid FROM {}
                UNION
                SELECT target_topic_id,
                       target_content_id FROM {}
            )
            SELECT count(*)
            FROM endpoints e
            LEFT JOIN content_policy_v1.topic_owner o
              ON o.topic_id = e.tid
             AND o.content_id = e.cid
            WHERE o.topic_id IS NULL
               OR NOT content_policy_v1.is_eligible(
                   e.cid, 'serving'
               )
        """).format(
            ident(new_table), ident(new_table)
        )).fetchone()[0]

        assert invalid == 0, invalid

        updated = definition.replace(
            f"FROM {SCHEMA}.{old_table} n",
            f"FROM {SCHEMA}.{new_table} n"
        ).replace(
            f"JOIN {SCHEMA}.{old_manifest} m",
            f"JOIN {SCHEMA}.{new_manifest} m"
        )

        updated = re.sub(
            r"'\d{8}T\d+Z:'::text",
            "(m.snapshot_id || ':'::text)",
            updated
        )

        assert updated != definition

        conn.execute(sql.SQL(
            "CREATE OR REPLACE VIEW {} AS {}"
        ).format(
            ident("topic_relation_candidate"),
            sql.SQL(updated)
        ))

        after = {
            (a, b): tier
            for a, b, tier in conn.execute(f"""
                SELECT source_topic_id, target_topic_id,
                       candidate_lane
                FROM {VIEW}
                WHERE integration_candidate_eligible
            """)
        }

        violations = conn.execute(f"""
            SELECT count(*)
            FROM {VIEW} v
            JOIN {HOLD} h
              ON least(v.source_topic_id,v.target_topic_id)
                 = least(h.source_topic_id,h.target_topic_id)
             AND greatest(v.source_topic_id,v.target_topic_id)
                 = greatest(h.source_topic_id,h.target_topic_id)
            WHERE v.integration_candidate_eligible
        """).fetchone()[0]

        assert violations == 0
        assert conn.execute(
            f"SELECT count(*) FROM {HOLD}"
        ).fetchone()[0] == holds

        print(json.dumps({
            "previous": len(before),
            "staged": len(data),
            "effective_serving": len(after),
            "retained": len(before.keys() & after.keys()),
            "added": len(after.keys() - before.keys()),
            "removed": len(before.keys() - after.keys()),
            "tiers": dict(Counter(after.values())),
            "preserved_hold_rows": holds,
            "hold_violations": violations,
            "invalid_endpoints": invalid
        }, ensure_ascii=False, indent=2))

        if args.apply:
            conn.commit()
            print("COMMIT PASS")
        else:
            conn.rollback()
            print("DRY RUN PASS / ROLLBACK")

if __name__ == "__main__":
    main()
