"""Load a topic priority export into the local database and point the service view at it.

Store: serving_integration_v1.topic_priority_v1 (topic_key, priority, policy_version,
salience), one row per topic and version; older versions stay for rollback.
View:  service_api_v1.topic_priority (topic_key, priority, policy_version) shows one
version. service/contextual_provider.py reads it when present; topics missing from it
keep the provider's provisional rule.

Usage:
  python -m build_relations.enrichment_v2.pipeline.serving_addon.load_topic_priority \
      --csv topic_priority.csv [--commit]
  python -m build_relations.enrichment_v2.pipeline.serving_addon.load_topic_priority \
      --rollback-to <policy_version> | --rollback-drop  [--commit]
"""

import argparse
import csv
import json
from pathlib import Path

from ..incremental.sync_extraction import connect_local

DDL = """
CREATE TABLE IF NOT EXISTS serving_integration_v1.topic_priority_v1 (
    topic_key text NOT NULL,
    priority text NOT NULL CHECK (priority IN ('primary', 'secondary')),
    policy_version text NOT NULL,
    salience text CHECK (salience IN ('central', 'major', 'minor')),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (policy_version, topic_key)
);
CREATE INDEX IF NOT EXISTS topic_priority_v1_key
ON serving_integration_v1.topic_priority_v1 (topic_key);
"""


def point_view(conn, version):
    conn.execute(f"""
        CREATE OR REPLACE VIEW service_api_v1.topic_priority AS
        SELECT topic_key, priority, policy_version
        FROM serving_integration_v1.topic_priority_v1
        WHERE policy_version = '{version.replace("'", "''")}'
    """)
    if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = 'service_read'").fetchone():
        conn.execute("GRANT SELECT ON service_api_v1.topic_priority TO service_read")


def main():
    parser = argparse.ArgumentParser()
    g = parser.add_mutually_exclusive_group(required=True)
    g.add_argument("--csv", type=Path)
    g.add_argument("--rollback-to")
    g.add_argument("--rollback-drop", action="store_true")
    parser.add_argument("--commit", action="store_true")
    args = parser.parse_args()

    with connect_local() as conn:
        report = {}
        if args.rollback_drop:
            conn.execute("DROP VIEW IF EXISTS service_api_v1.topic_priority")
            report["view"] = "dropped"
        elif args.rollback_to:
            n = conn.execute(
                "SELECT count(*) FROM serving_integration_v1.topic_priority_v1 WHERE policy_version = %s",
                (args.rollback_to,),
            ).fetchone()[0]
            assert n > 0, "unknown policy_version"
            point_view(conn, args.rollback_to)
            report = {"view": args.rollback_to, "rows": n}
        else:
            rows = list(csv.DictReader(args.csv.open()))
            versions = {r["policy_version"] for r in rows}
            assert len(versions) == 1, versions
            version = versions.pop()
            conn.execute(DDL)
            conn.execute(
                "DELETE FROM serving_integration_v1.topic_priority_v1 WHERE policy_version = %s", (version,)
            )
            with conn.cursor().copy(
                "COPY serving_integration_v1.topic_priority_v1 "
                "(topic_key, priority, policy_version, salience) FROM STDIN"
            ) as copy:
                for r in rows:
                    copy.write_row((r["topic_key"], r["priority"], version, r.get("salience") or None))
            point_view(conn, version)
            got = conn.execute("SELECT count(*) FROM service_api_v1.topic_priority").fetchone()[0]
            unknown = conn.execute("""
                SELECT count(*) FROM service_api_v1.topic_priority p
                WHERE NOT EXISTS (
                    SELECT 1 FROM content_policy_v1.topic_owner o
                    WHERE 'topic:' || o.topic_id = p.topic_key
                )
            """).fetchone()[0]
            assert got == len(rows), (got, len(rows))
            report = {"policy_version": version, "rows": got, "topics_without_owner": unknown,
                      "primary": sum(r["priority"] == "primary" for r in rows)}
        report["committed"] = args.commit
        if args.commit:
            conn.commit()
        else:
            conn.rollback()
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
