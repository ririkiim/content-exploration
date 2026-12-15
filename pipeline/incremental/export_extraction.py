# Export finished extraction releases from production (read only) to files for the local pipeline.

import argparse
import csv
import hashlib
import json
import os
import tempfile
from pathlib import Path

import psycopg
from psycopg import sql

from .sync_extraction import TABLES, connect_local, read_releases


FILTERS = {
    "pipeline_config": """
        t.config_id IN (
            SELECT j.config_id
            FROM enrichment.extraction_job j
            JOIN selected s USING (job_id)
        )
    """,
    "content_input":
        "t.input_id IN (SELECT input_id FROM selected)",
    "extraction_job":
        "t.job_id IN (SELECT job_id FROM selected)",
    "extraction_run":
        "t.run_id IN (SELECT run_id FROM selected)",
    "topic_candidate":
        "t.run_id IN (SELECT run_id FROM selected)",
    "setting_candidate":
        "t.run_id IN (SELECT run_id FROM selected)",
    "candidate_evidence": """
        t.topic_id IN (
            SELECT t.topic_id
            FROM enrichment.topic_candidate t
            JOIN selected s USING (run_id)
        )
    """,
}


def readonly(conn):
    conn.execute(
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
    )
    conn.execute("SET LOCAL TIME ZONE 'UTC'")
    conn.execute("SET LOCAL jit=off")
    conn.execute("SET LOCAL statement_timeout='300s'")


def write_table(conn, writer, table, release_ids):
    query = sql.SQL("""
        SELECT to_jsonb(t)::text
        FROM enrichment.{} t
    """).format(sql.Identifier(table))

    params = ()

    if table != "content_release":
        if not release_ids:
            return 0

        query = sql.SQL("""
            WITH selected AS (
                SELECT release_id, input_id, job_id, run_id
                FROM enrichment.content_release
                WHERE release_id = ANY(%s)
            )
        """) + query + sql.SQL(
            " WHERE " + FILTERS[table]
        )

        params = (release_ids,)

    query += sql.SQL(" ORDER BY t.{}").format(
        sql.Identifier(TABLES[table])
    )

    count = 0

    with conn.cursor(name=f"export_{table}") as cur:
        cur.itersize = 500
        cur.execute(query, params)

        for (payload,) in cur:
            writer.writerow((table, payload))
            count += 1

    return count


def export_extraction(local, remote, output_dir):
    output_dir = Path(output_dir).resolve()

    if output_dir.exists():
        raise FileExistsError(output_dir)

    output_dir.parent.mkdir(parents=True, exist_ok=True)

    with local.transaction():
        readonly(local)
        baseline = read_releases(local)

    with tempfile.TemporaryDirectory(
        dir=output_dir.parent
    ) as tmp:
        stage = Path(tmp) / "snapshot"
        stage.mkdir()

        with remote.transaction():
            readonly(remote)
            releases = read_releases(remote)

            if baseline.keys() - releases.keys():
                raise RuntimeError(
                    "Unexpected local-only release"
                )

            new_ids = sorted(
                releases.keys() - baseline.keys()
            )

            changed = sum(
                baseline[k] != releases[k]
                for k in baseline
            )

            counts = {}

            with (stage / "snapshot.csv").open(
                "w", newline="", encoding="utf-8"
            ) as f:
                writer = csv.writer(f)

                for table in TABLES:
                    if table != "candidate_evidence":
                        counts[table] = write_table(
                            remote, writer, table, new_ids
                        )

            with (stage / "evidence.csv").open(
                "w", newline="", encoding="utf-8"
            ) as f:
                counts["candidate_evidence"] = write_table(
                    remote, csv.writer(f),
                    "candidate_evidence", new_ids
                )

        with (stage / "local_releases.jsonl").open(
            "w", encoding="utf-8"
        ) as f:
            for k in sorted(baseline):
                f.write(
                    json.dumps(baseline[k], ensure_ascii=False)
                    + "\n"
                )

        hashes = {}

        for p in sorted(stage.iterdir()):
            with p.open("rb") as f:
                hashes[p.name] = hashlib.file_digest(
                    f, "sha256"
                ).hexdigest()

        manifest = {
            "contract_version": "extraction-export-v1",
            "local_release_count": len(baseline),
            "remote_release_count": len(releases),
            "new_release_count": len(new_ids),
            "changed_existing_releases": changed,
            "table_counts": counts,
            "sha256": hashes,
            "no_changes": not new_ids and changed == 0,
            "status": "SUCCESS",
        }

        (stage / "manifest.json").write_text(
            json.dumps(manifest, indent=2)
        )

        stage.rename(output_dir)

    return manifest


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--output-dir", required=True, type=Path
    )
    parser.add_argument(
        "--remote-dsn-env", default="GCP_EXTRACTION_DSN"
    )
    parser.add_argument("--remote-db", required=True)
    args = parser.parse_args()

    with connect_local() as local:
        with psycopg.connect(
            os.environ[args.remote_dsn_env]
        ) as remote:
            if remote.info.dbname != args.remote_db:
                raise RuntimeError("Unexpected remote DB")

            result = export_extraction(
                local, remote, args.output_dir
            )

    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
