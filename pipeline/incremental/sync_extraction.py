# Import exported extraction releases into the local database; connect_local() is the shared local DB connection.

import os
import argparse
import csv
import json
import subprocess
import sys
from pathlib import Path

import psycopg
from psycopg import sql

TABLES = {
    "pipeline_config": "config_id",
    "content_input": "input_id",
    "extraction_job": "job_id",
    "extraction_run": "run_id",
    "topic_candidate": "topic_id",
    "candidate_evidence": "evidence_id",
    "setting_candidate": "setting_id",
    "content_release": "release_id",
}

REVIEW_FIELDS = [
    "validation_status",
    "semantic_review_status",
    "review_flags",
    "exclusion_reasons",
]

MUTABLE = {
    "topic_candidate": REVIEW_FIELDS,
    "setting_candidate": REVIEW_FIELDS + [
        "era_code", "mapping_status",
        "mapping_note", "mapped_at",
    ],
    "content_release": ["is_current", "retired_at"],
}


def connect_local():
    password = subprocess.check_output([
        "docker", "exec",
        "content-exploration-pgdatabase-1",
        "sh", "-c", 'printf "%s" "$POSTGRES_PASSWORD"'
    ], text=True)

    return psycopg.connect(
        host="127.0.0.1",
        port=5433,
        dbname=os.environ.get("AF_LOCAL_DB", "content_exploration"),
        user="root",
        password=password,
    )


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def read_releases(conn):
    return {
        r["release_id"]: r
        for (r,) in conn.execute("""
            SELECT to_jsonb(t)
            FROM enrichment.content_release t
        """)
    }


def sync(conn, snapshot, commit):
    q = conn.execute

    q("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    q("SET LOCAL TIME ZONE 'UTC'")
    q("SET LOCAL jit=off")
    q("SET LOCAL lock_timeout='5s'")
    q("SET LOCAL statement_timeout='300s'")

    q(
        "LOCK TABLE "
        + ",".join(f"enrichment.{t}" for t in TABLES)
        + " IN SHARE ROW EXCLUSIVE MODE"
    )

    require(not q("""
        SELECT EXISTS (
            SELECT 1 FROM enrichment.extraction_job
            WHERE status='RUNNING'
        )
    """).fetchone()[0], "Local extraction worker is active")

    q("""
        CREATE TEMP TABLE incoming (
            table_name text,
            payload jsonb
        ) ON COMMIT DROP
    """)

    csv.field_size_limit(sys.maxsize)

    with conn.cursor() as cur:
        with cur.copy(
            "COPY incoming(table_name,payload) FROM STDIN"
        ) as copy:
            sources = [snapshot / "snapshot.csv"]

            if (snapshot / "evidence.csv").exists():
                sources.append(snapshot / "evidence.csv")

            for source in sources:
                with source.open() as f:
                    for table, payload in csv.reader(f):
                        require(table in TABLES, f"Unknown table: {table}")
                        copy.write_row((table, payload))

    # Convert JSON into the actual PostgreSQL column types.
    for table, pk in TABLES.items():
        q(f"""
            CREATE TEMP TABLE s_{table} ON COMMIT DROP AS
            SELECT (
                jsonb_populate_record(
                    NULL::enrichment.{table}, payload
                )
            ).*
            FROM incoming
            WHERE table_name=%s
        """, (table,))

        q(f"ALTER TABLE s_{table} ADD PRIMARY KEY ({pk})")

    require(not q("""
        SELECT EXISTS (
            SELECT 1 FROM s_candidate_evidence e
            WHERE NOT EXISTS (
                SELECT 1 FROM s_topic_candidate t
                WHERE t.topic_id=e.topic_id
            )
        )
    """).fetchone()[0], "Unexpected evidence owner")

    evidence_count = q("""
        SELECT count(*) FROM s_candidate_evidence
    """).fetchone()[0]

    topic_count = q("""
        SELECT count(*) FROM s_topic_candidate
    """).fetchone()[0]

    require(
        topic_count == 0 or evidence_count > 0,
        "Missing evidence snapshot"
    )

    baseline = {
        r["release_id"]: r
        for r in map(
            json.loads,
            (snapshot / "local_releases.jsonl")
            .read_text().splitlines()
        )
    }

    remote = {
        r["release_id"]: r
        for (r,) in q("""
            SELECT to_jsonb(t) FROM s_content_release t
        """)
    }

    current = read_releases(conn)

    require(baseline.keys() <= current.keys(),
            "Local baseline release missing")

    require(current.keys() <= remote.keys(),
            "Unexpected local-only release")

    for key, row in current.items():
        require(
            row == baseline.get(key) or row == remote[key],
            f"Local release conflict: {key}"
        )

    for key, row in baseline.items():
        old = {k: v for k, v in row.items()
               if k not in MUTABLE["content_release"]}
        new = {k: v for k, v in remote[key].items()
               if k not in MUTABLE["content_release"]}

        require(old == new, f"Release identity conflict: {key}")

    for table in ["extraction_job", "extraction_run"]:
        require(not q(f"""
            SELECT EXISTS (
                SELECT 1 FROM s_{table}
                WHERE status <> 'SUCCESS'
            )
        """).fetchone()[0], f"Non-success row: {table}")

    # Reject conflicting IDs before modifying existing data.
    for table, pk in TABLES.items():
        if table == "extraction_job":
            continue

        fields = MUTABLE.get(table, [])

        conflicts = q(f"""
            SELECT count(*)
            FROM enrichment.{table} t
            JOIN s_{table} s USING ({pk})
            WHERE (to_jsonb(t) - %s::text[])
                IS DISTINCT FROM
                  (to_jsonb(s) - %s::text[])
        """, (fields, fields)).fetchone()[0]

        require(conflicts == 0, f"{table}: {conflicts} conflicts")

    require(not q("""
        SELECT EXISTS (
            SELECT 1
            FROM enrichment.extraction_job t
            JOIN s_extraction_job s USING(job_id)
            WHERE t.input_id IS DISTINCT FROM s.input_id
               OR (
                   t.config_id IS DISTINCT FROM s.config_id
                   AND NOT (
                       t.status='PENDING'
                       AND s.attempt_count > 0
                       AND t.attempt_count=0
                       AND s.status='SUCCESS'
                       AND NOT EXISTS (
                           SELECT 1
                           FROM enrichment.extraction_run r
                           WHERE r.job_id=t.job_id
                       )
                   )
               )
               OR t.created_at IS DISTINCT FROM s.created_at
               OR t.attempt_count > s.attempt_count
               OR (
                   t.status='SUCCESS'
                   AND to_jsonb(t) IS DISTINCT FROM to_jsonb(s)
               )
        )
    """).fetchone()[0], "Extraction job conflict")

    inserted = {}
    updated = {}

    for table, pk in TABLES.items():
        if table == "content_release":
            updated[table] = q("""
                UPDATE enrichment.content_release t
                SET is_current=s.is_current,
                    retired_at=s.retired_at
                FROM s_content_release s
                WHERE t.release_id=s.release_id
                  AND (t.is_current,t.retired_at)
                      IS DISTINCT FROM
                      (s.is_current,s.retired_at)
            """).rowcount

        inserted[table] = q(f"""
            INSERT INTO enrichment.{table}
            OVERRIDING SYSTEM VALUE
            SELECT s.*
            FROM s_{table} s
            WHERE NOT EXISTS (
                SELECT 1
                FROM enrichment.{table} t
                WHERE t.{pk}=s.{pk}
            )
        """).rowcount

        if table == "extraction_job":
            updated[table] = q("""
                UPDATE enrichment.extraction_job t
                SET config_id=s.config_id,
                    status=s.status,
                    attempt_count=s.attempt_count,
                    max_attempts=s.max_attempts,
                    worker_id=s.worker_id,
                    lease_until=s.lease_until,
                    next_retry_at=s.next_retry_at,
                    last_error=s.last_error,
                    updated_at=s.updated_at
                FROM s_extraction_job s
                WHERE t.job_id=s.job_id
                  AND t.status <> 'SUCCESS'
            """).rowcount

    require(read_releases(conn) == remote,
            "Final release verification failed")

    # Advance local ID sequences without moving them backwards.
    # ALTER SEQUENCE RESTART is transactional.
    if commit:
        for table, pk in TABLES.items():
            seq = q("""
                SELECT n.nspname,c.relname
                FROM pg_class c
                JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE c.oid=to_regclass(
                    pg_get_serial_sequence(%s,%s)
                )
            """, (f"enrichment.{table}", pk)).fetchone()

            if seq is None:
                continue

            ident = sql.Identifier(*seq)

            max_id = q(f"""
                SELECT COALESCE(max({pk}),0)
                FROM enrichment.{table}
            """).fetchone()[0]

            last_value = q(
                sql.SQL("SELECT last_value FROM {}")
                .format(ident)
            ).fetchone()[0]

            if last_value <= max_id:
                q(sql.SQL(
                    "ALTER SEQUENCE {} RESTART WITH {}"
                ).format(ident, sql.Literal(max_id + 1)))

        conn.commit()
    else:
        conn.rollback()

    print("INSERT:", inserted)
    print("UPDATE:", updated)
    print("Releases:", len(remote))
    print("PASS |", "COMMITTED" if commit else "DRY RUN")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--commit", action="store_true")
    args = parser.parse_args()

    with connect_local() as conn:
        sync(conn, args.snapshot, args.commit)


if __name__ == "__main__":
    main()
