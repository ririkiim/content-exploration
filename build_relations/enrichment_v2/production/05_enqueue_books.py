import argparse
import os
import sys
import time

from pathlib import Path
from collections import Counter

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))


from build_relations.enrichment_v2.production.content_policy_guard import (
    require_eligible,
)

from build_relations.enrichment_v2.production.queue_write import bulk_enqueue

TARGETS = (
    "book",
    "book-original",
    "book-fiction",
    "book-nonfiction",
    "book-other",
)

PRIORITIES = {
    "ORIGINAL": (5, "P0"),
    "FICTION": (20, "P1_A"),
    "NONFICTION": (30, "P1_B"),
    "OTHER": (50, "P3"),
}

BASE_SQL = """
WITH base AS (
    SELECT
        c.content_id,
        c.title,
        CASE
            WHEN EXISTS (
                SELECT 1
                FROM public.book_service_scope_v1 b
                WHERE b.content_id = c.content_id
                  AND b.has_original IS TRUE
            ) THEN 'ORIGINAL'
            WHEN EXISTS (
                SELECT 1
                FROM public.book_service_scope_v1 b
                WHERE b.content_id = c.content_id
                  AND COALESCE(b.categories::text, '')
                    ~ '소설|고전문학|신화와 설화|동화/우화'
            ) THEN 'FICTION'
            WHEN EXISTS (
                SELECT 1
                FROM public.book_service_scope_v1 b
                WHERE b.content_id = c.content_id
                  AND COALESCE(b.categories::text, '')
                    ~ '시/희곡|비평/창작/이론|글쓰기'
            ) THEN 'OTHER'
            ELSE 'NONFICTION'
        END AS book_type
    FROM public.content c
    WHERE c.content_type = 'book'
      -- Exclude explicit multi-volume bundle products.
      AND COALESCE(c.title, '') !~*
          '(세트[[:space:][:punct:]]*(전[[:space:]]*)?[0-9]+[[:space:]]*권|[0-9]+[[:space:]]*권[[:space:]]*세트|[0-9]+[[:space:]]*[~～–-][[:space:]]*[0-9]+[[:space:]]*권?[[:space:]]*세트|전[[:space:]]*[2-9][0-9]*[[:space:]]*권|전[[:space:]]*1[0-9]+[[:space:]]*권)'
      AND content_policy_v1.is_eligible(
          c.content_id, 'enrichment'
      )
      AND ({target})
      AND NOT EXISTS (
          SELECT 1
          FROM enrichment.content_release r
          WHERE r.content_id = c.content_id
            AND r.is_current = TRUE
      )
      AND NOT EXISTS (
          SELECT 1
          FROM enrichment.content_input i
          JOIN enrichment.extraction_job j
            USING (input_id)
          WHERE i.content_id = c.content_id
            AND j.status IN ('SUCCESS', 'RUNNING', 'PENDING', 'RETRY')
      )
)
"""

ORDER_SQL = """
ORDER BY
    CASE book_type
        WHEN 'ORIGINAL' THEN 1
        WHEN 'FICTION' THEN 2
        WHEN 'NONFICTION' THEN 3
        ELSE 4
    END,
    content_id
LIMIT %s
"""


def get_config(cur, config_id):
    cur.execute(
        """
        SELECT config_id, provider, model_name, config_hash
        FROM enrichment.pipeline_config
        WHERE config_id = %s
        """,
        (config_id,),
    )

    row = cur.fetchone()

    if (
        not row
        or row["provider"] not in ("somsom", "chatgpt_oauth")
        or row["model_name"] != "gpt-6-sol"
    ):
        raise RuntimeError(
            "Expected somsom or chatgpt_oauth / gpt-6-sol"
        )

    return row


def select_candidates_original(cur, args):
    sql = BASE_SQL.format(target="TRUE")

    target_groups = {
        "book-original": "ORIGINAL",
        "book-fiction": "FICTION",
        "book-nonfiction": "NONFICTION",
        "book-other": "OTHER",
    }

    group = target_groups.get(args.target)

    if group:
        sql += f"""
        , selected_base AS (
            SELECT * FROM base
            WHERE book_type = '{group}'
        )
        """
    else:
        sql += """
        , selected_base AS (
            SELECT * FROM base
        )
        """

    if args.stage == "extraction":
        sql += """
        , candidates AS (
            SELECT DISTINCT ON (b.content_id)
                b.*,
                i.input_id,
                i.wiki_chars
            FROM selected_base b
            JOIN enrichment.content_input i
                USING (content_id)
            WHERE NOT EXISTS (
                SELECT 1
                FROM enrichment.content_input ci
                JOIN enrichment.extraction_job j
                    USING (input_id)
                WHERE ci.content_id = b.content_id
                  AND j.config_id = %s
            )
            AND NOT EXISTS (
                SELECT 1
                FROM enrichment.preparation_job p
                WHERE p.content_id = b.content_id
                  AND p.status IN (
                      'PENDING', 'RUNNING', 'RETRY'
                  )
            )
            ORDER BY
                b.content_id,
                i.wiki_chars DESC NULLS LAST,
                i.input_id DESC
        )
        SELECT * FROM candidates
        """
        cur.execute(
            sql + ORDER_SQL,
            (args.config_id, args.limit),
        )

    else:
        sql += """
        SELECT b.*
        FROM selected_base b
        WHERE NOT EXISTS (
            SELECT 1
            FROM enrichment.preparation_job p
            WHERE p.content_id = b.content_id
        )
        AND NOT EXISTS (
            SELECT 1
            FROM enrichment.content_input i
            WHERE i.content_id = b.content_id
        )
        """
        cur.execute(
            sql + ORDER_SQL,
            (args.limit,),
        )

    return cur.fetchall()


def select_candidates_optimized(cur, args):
    sql = BASE_SQL.format(target="TRUE").replace(
        "      AND content_policy_v1.is_eligible(\n          c.content_id, 'enrichment'\n      )\n", ""
    )

    target_groups = {
        "book-original": "ORIGINAL",
        "book-fiction": "FICTION",
        "book-nonfiction": "NONFICTION",
        "book-other": "OTHER",
    }

    group = target_groups.get(args.target)

    if group:
        sql += f"""
        , selected_base AS (
            SELECT * FROM base
            WHERE book_type = '{group}'
        )
        """
    else:
        sql += """
        , selected_base AS (
            SELECT * FROM base
        )
        """

    if args.stage == "extraction":
        sql += """
        , candidates AS MATERIALIZED (
            SELECT DISTINCT ON (b.content_id)
                b.*,
                i.input_id,
                i.wiki_chars
            FROM selected_base b
            JOIN enrichment.content_input i
                USING (content_id)
            WHERE NOT EXISTS (
                SELECT 1
                FROM enrichment.content_input ci
                JOIN enrichment.extraction_job j
                    USING (input_id)
                WHERE ci.content_id = b.content_id
                  AND j.config_id = %s
            )
            AND NOT EXISTS (
                SELECT 1
                FROM enrichment.preparation_job p
                WHERE p.content_id = b.content_id
                  AND p.status IN (
                      'PENDING', 'RUNNING', 'RETRY'
                  )
            )
            ORDER BY
                b.content_id,
                i.wiki_chars DESC NULLS LAST,
                i.input_id DESC
        )
        SELECT * FROM candidates
        WHERE content_policy_v1.is_eligible(content_id, 'enrichment')
        """
        cur.execute(
            sql + ORDER_SQL,
            (args.config_id, args.limit),
        )

    else:
        sql += """
        , candidates AS MATERIALIZED (
        SELECT b.*
        FROM selected_base b
        WHERE NOT EXISTS (
            SELECT 1
            FROM enrichment.preparation_job p
            WHERE p.content_id = b.content_id
        )
        AND NOT EXISTS (
            SELECT 1
            FROM enrichment.content_input i
            WHERE i.content_id = b.content_id
        )
        )
        SELECT * FROM candidates
        WHERE content_policy_v1.is_eligible(content_id, 'enrichment')
        """
        cur.execute(
            sql + ORDER_SQL,
            (args.limit,),
        )

    return cur.fetchall()


def enqueue_extraction(cur, row, config_id):
    require_eligible(cur, row["content_id"])

    cur.execute(
        """
        INSERT INTO enrichment.extraction_job (
            input_id, config_id, status
        )
        VALUES (%s, %s, 'PENDING')
        ON CONFLICT (input_id, config_id)
        DO NOTHING
        RETURNING job_id
        """,
        (row["input_id"], config_id),
    )

    return cur.fetchone() is not None


def enqueue_preparation(cur, row):
    require_eligible(cur, row["content_id"])

    priority, group = PRIORITIES[row["book_type"]]

    wiki_policy = (
        "AUTO"
        if row["book_type"] == "ORIGINAL"
        else "DB_ONLY"
    )

    cur.execute(
        """
        INSERT INTO enrichment.preparation_job (
            content_id,
            priority,
            priority_group,
            trigger_source,
            wiki_policy,
            audit_payload
        )
        VALUES (
            %s, %s, %s,
            'INITIAL_BATCH', %s, %s
        )
        ON CONFLICT (content_id)
        WHERE status IN (
            'PENDING', 'RUNNING', 'RETRY'
        )
        DO NOTHING
        RETURNING preparation_id
        """,
        (
            row["content_id"],
            priority,
            group,
            wiki_policy,
            Jsonb({
                "classification_version": "book-queue-v1",
                "book_type": row["book_type"],
            }),
        ),
    )

    return cur.fetchone() is not None


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--stage",
        choices=["preparation", "extraction"],
        required=True,
    )

    parser.add_argument(
        "--target",
        choices=TARGETS,
        default="book",
    )

    parser.add_argument(
        "--limit",
        type=int,
        default=500,
    )

    parser.add_argument(
        "--config-id",
        type=int,
    )

    parser.add_argument(
        "--run",
        action="store_true",
    )

    parser.add_argument("--optimized", action="store_true")
    parser.add_argument("--compare", action="store_true")


    parser.add_argument("--bulk", action="store_true")

    args = parser.parse_args()

    if args.bulk and not args.run:
        parser.error("--bulk requires --run")
    if args.compare and (args.run or args.optimized):
        parser.error("--compare is read-only and cannot be combined with --run or --optimized")

    if args.limit <= 0:
        parser.error("--limit must be positive")

    if args.stage == "extraction" and args.config_id is None:
        parser.error("extraction requires --config-id")

    dsn = os.environ.get("ENRICHMENT_DB_DSN")

    if not dsn:
        raise RuntimeError("ENRICHMENT_DB_DSN required")

    with psycopg.connect(
        dsn, row_factory=dict_row
    ) as conn:
        with conn.cursor() as cur:

            if args.compare:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            elif not args.run:
                cur.execute("SET TRANSACTION READ ONLY")
            else:
                cur.execute(
                    "SELECT pg_advisory_xact_lock(18472032)"
                )

            if args.stage == "extraction":
                config = get_config(cur, args.config_id)
                print("Config:", config)

            if args.compare:
                timings = {}
                results = {}
                for name, selector in (("original", select_candidates_original),
                                       ("optimized", select_candidates_optimized)):
                    started = time.perf_counter()
                    results[name] = selector(cur, args)
                    timings[name] = time.perf_counter() - started
                    print(f"{name}: {len(results[name])} rows, {timings[name]:.3f}s", flush=True)
                if results["original"] != results["optimized"]:
                    raise RuntimeError("Candidate comparison FAILED")
                print("Candidate comparison: PASS")
                print("No DB changes / No LLM calls")
                return
            selector = select_candidates_optimized if args.optimized else select_candidates_original
            rows = selector(cur, args)

            print("Stage:", args.stage)
            print("Target:", args.target)
            print("Selected:", len(rows))
            print("Groups:", dict(Counter(
                row["book_type"] for row in rows
            )))

            print("\nTop 10:")

            for row in rows[:10]:
                print(
                    row["content_id"],
                    row["book_type"],
                    row["title"],
                )

            if not args.run:
                print("\n[DRY RUN] No DB changes")
                print("No LLM calls")
                return

            if args.bulk:
                payload = []

                for row in rows:
                    if args.stage == "extraction":
                        payload.append({
                            "content_id": row["content_id"],
                            "input_id": row["input_id"],
                            "config_id": args.config_id,
                        })
                    else:
                        priority, group = PRIORITIES[row["book_type"]]

                        payload.append({
                            "content_id": row["content_id"],
                            "priority": priority,
                            "priority_group": group,
                            "trigger_source": "INITIAL_BATCH",
                            "wiki_policy": (
                                "AUTO"
                                if row["book_type"] == "ORIGINAL"
                                else "DB_ONLY"
                            ),
                            "audit_payload": {
                                "classification_version": "book-queue-v1",
                                "book_type": row["book_type"],
                            },
                        })

                stats = bulk_enqueue(
                    cur, payload, args.stage
                )

                inserted = stats["INSERTED"]

            else:
                inserted = 0

                for row in rows:
                    if args.stage == "extraction":
                        inserted += enqueue_extraction(
                            cur, row, args.config_id
                        )
                    else:
                        inserted += enqueue_preparation(
                            cur, row
                        )

            print("Inserted:", inserted)
            print("Skipped:", len(rows) - inserted)

    print("DB COMMIT complete")
    print("No LLM calls")


if __name__ == "__main__":
    main()
