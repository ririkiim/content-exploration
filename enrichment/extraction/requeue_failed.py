# Find failed extraction jobs, classify why, and requeue the ones that are safe to retry.

import argparse
import os

import psycopg
from psycopg.rows import dict_row


CHECKS = """
CASE
    WHEN j.attempt_count >= j.max_attempts
        THEN 'ATTEMPT_LIMIT'

    WHEN content_policy_v1.is_eligible(
        i.content_id, 'enrichment'
    ) IS NOT TRUE
        THEN 'POLICY_DENIED'

    WHEN EXISTS (
        SELECT 1
        FROM enrichment.content_release r
        WHERE r.content_id = i.content_id
          AND (r.is_current OR r.job_id = j.job_id)
    )
        THEN 'RELEASE_EXISTS'

    WHEN EXISTS (
        SELECT 1
        FROM enrichment.extraction_job other
        JOIN enrichment.content_input ci USING (input_id)
        WHERE ci.content_id = i.content_id
          AND other.job_id <> j.job_id
          AND other.status IN (
              'PENDING', 'RUNNING', 'RETRY', 'SUCCESS'
          )
    )
        THEN 'OTHER_JOB_EXISTS'

    WHEN NOT EXISTS (
        SELECT 1
        FROM enrichment.extraction_run r
        WHERE r.job_id = j.job_id
          AND r.attempt_no = j.attempt_count
          AND r.error_type IS NOT NULL
    )
        THEN 'RUN_HISTORY_MISSING'

    ELSE 'READY'
END
"""


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--config-id", type=int, required=True
    )
    parser.add_argument(
        "--job-id", type=int, nargs="+"
    )

    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--run", action="store_true")
    mode.add_argument("--rollback", action="store_true")

    args = parser.parse_args()

    writing = args.run or args.rollback
    ids = sorted(set(args.job_id or []))

    if writing and not ids:
        parser.error("Explicit --job-id required")

    with psycopg.connect(
        os.environ["ENRICHMENT_DB_DSN"],
        row_factory=dict_row,
    ) as conn:
        with conn.cursor() as cur:

            if not writing:
                cur.execute("SET TRANSACTION READ ONLY")

            sql = f"""
                SELECT
                    j.job_id,
                    i.content_id,
                    j.attempt_count,
                    j.max_attempts,
                    j.last_error,
                    {CHECKS} AS decision
                FROM enrichment.extraction_job j
                JOIN enrichment.content_input i USING (input_id)
                WHERE j.config_id = %s
                  AND j.status = 'FAILED'
            """

            params = [args.config_id]

            if ids:
                sql += " AND j.job_id = ANY(%s)"
                params.append(ids)

            sql += " ORDER BY j.job_id"

            if writing:
                sql += " FOR UPDATE OF j"

            cur.execute(sql, params)
            rows = cur.fetchall()

            for row in rows:
                print(
                    row["job_id"],
                    row["content_id"],
                    f'{row["attempt_count"]}/{row["max_attempts"]}',
                    row["decision"],
                    str(row["last_error"])[:120],
                )

            ready = [
                r for r in rows
                if r["decision"] == "READY"
            ]

            print("Selected:", len(rows))
            print("Ready:", len(ready))

            if not writing:
                print("DRY RUN")
                return

            if {r["job_id"] for r in ready} != set(ids):
                raise RuntimeError(
                    "Requested jobs missing or blocked"
                )

            if len({r["content_id"] for r in ready}) != len(ready):
                raise RuntimeError("Duplicate content")

            cur.execute(
                f"""
                UPDATE enrichment.extraction_job j
                SET status = 'RETRY',
                    next_retry_at = NOW(),
                    updated_at = NOW()
                FROM enrichment.content_input i
                WHERE i.input_id = j.input_id
                  AND j.config_id = %s
                  AND j.job_id = ANY(%s)
                  AND j.status = 'FAILED'
                  AND ({CHECKS}) = 'READY'
                RETURNING j.job_id
                """,
                (args.config_id, ids),
            )

            updated = {
                r["job_id"] for r in cur.fetchall()
            }

            if updated != set(ids):
                raise RuntimeError("Retry validation failed")

            print("Requeued:", len(updated))

        if args.rollback:
            conn.rollback()
            print("ROLLBACK")
        else:
            conn.commit()
            print("COMMIT")


if __name__ == "__main__":
    main()
