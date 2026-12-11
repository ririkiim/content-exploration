import argparse
import os

from collections import Counter

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from build_relations.enrichment_v2.production.content_policy_guard import require_eligible
from build_relations.enrichment_v2.production.queue_write import bulk_enqueue


# ============================================================
# 01. 설정
# ============================================================

PRIORITIES = {
    "P0": 5,
    "P1_A": 20,
    "WIKI_FIRST": 25,
    "P1_B": 30,
    "P2": 40,
    "P3": 50,
    "HOLD": 99,
}


# ============================================================
# 02. 전체 콘텐츠 분류
# ============================================================

CLASSIFY_SQL = """
WITH concept_stats AS (
    SELECT
        cc.content_id,

        COUNT(DISTINCT cc.concept_id)
        FILTER (
            WHERE r.search_role = 'TOPIC'
        ) AS topic_count

    FROM dictionary_v2.content_concept_v1 cc

    LEFT JOIN dictionary_v2.concept_role_v2 r
        ON cc.concept_id = r.concept_id

    GROUP BY cc.content_id
),

source_stats AS (
    SELECT
        content_id,

        BOOL_OR(
            source_name = 'tmdb_movie'
        ) AS has_tmdb_movie,

        BOOL_OR(
            source_name = 'tmdb_tv'
        ) AS has_tmdb_tv,

        BOOL_OR(
            source_name = 'wikidata'
        ) AS has_wikidata

    FROM public.content_source_map

    WHERE NULLIF(
        TRIM(source_id::text), ''
    ) IS NOT NULL

    GROUP BY content_id
),

base AS (
    SELECT
        c.content_id,
        c.content_type,
        c.title,

        LENGTH(
            COALESCE(
                BTRIM(
                    CASE
                        WHEN c.content_type = 'movie'
                            THEN m.overview
                        WHEN c.content_type = 'tv'
                            THEN t.overview
                    END,
                    E' \\\\t\\\\r\\\\n'
                ),
                ''
            )
        ) AS description_chars,

        COALESCE(
            s.topic_count, 0
        ) AS topic_count,

        (
            (
                c.content_type = 'movie'
                AND COALESCE(
                    src.has_tmdb_movie, FALSE
                )
            )
            OR
            (
                c.content_type = 'tv'
                AND COALESCE(
                    src.has_tmdb_tv, FALSE
                )
            )
            OR COALESCE(
                src.has_wikidata, FALSE
            )
        ) AS has_lookup_id

    FROM public.content c

    LEFT JOIN public.movie_detail m
        ON c.content_id = m.content_id

    LEFT JOIN public.tv_detail t
        ON c.content_id = t.content_id

    LEFT JOIN concept_stats s
        ON c.content_id = s.content_id

    LEFT JOIN source_stats src
        ON c.content_id = src.content_id

    WHERE c.content_type IN ('movie', 'tv')
      AND content_policy_v1.is_eligible(
          c.content_id, 'enrichment'
      )
)

SELECT
    b.*,

    CASE
        WHEN description_chars = 0
             AND NOT has_lookup_id
            THEN 'HOLD'

        WHEN description_chars = 0
             AND has_lookup_id
            THEN 'WIKI_FIRST'

        WHEN topic_count = 0
             AND description_chars >= 100
            THEN 'P1_A'

        WHEN topic_count = 0
            THEN 'P1_B'

        WHEN topic_count <= 2
            THEN 'P2'

        ELSE 'P3'
    END AS priority_group,

    EXISTS (
        SELECT 1
        FROM enrichment.content_release cr
        WHERE cr.content_id = b.content_id
          AND cr.is_current = TRUE
    ) AS already_released,

    EXISTS (
        SELECT 1
        FROM enrichment.preparation_job pj
        WHERE pj.content_id = b.content_id
          AND pj.status IN (
              'PENDING', 'RUNNING', 'RETRY'
          )
    ) AS already_queued,

    EXISTS (
        SELECT 1
        FROM enrichment.preparation_job pj
        WHERE pj.content_id = b.content_id
    ) AS has_preparation_history,

    EXISTS (
        SELECT 1
        FROM enrichment.content_input ci

        JOIN enrichment.extraction_job ej
            ON ci.input_id = ej.input_id

        WHERE ci.content_id = b.content_id

          AND ej.status IN (
              'PENDING', 'RUNNING',
              'RETRY', 'SUCCESS'
          )
    ) AS already_extracted_or_pending

FROM base b
"""


# ============================================================
# 03. 작업 등록
# ============================================================

def enqueue_content(
    cur,
    content_id,
    priority,
    priority_group,
    trigger_source,
    wiki_policy,
    audit_payload,
):

    require_eligible(cur, content_id)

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
            %s, %s, %s
        )

        ON CONFLICT (content_id)

        WHERE status IN (
            'PENDING', 'RUNNING', 'RETRY'
        )

        DO NOTHING

        RETURNING preparation_id
        """,
        (
            content_id,
            priority,
            priority_group,
            trigger_source,
            wiki_policy,
            Jsonb(audit_payload),
        ),
    )

    row = cur.fetchone()

    if row:
        return "INSERTED"

    # 이미 대기 중이라면 우선순위만 상향
    # 실행 중 작업은 변경하지 않음

    cur.execute(
        """
        UPDATE enrichment.preparation_job

        SET priority = %s,
            priority_group = %s,
            trigger_source = %s,
            updated_at = NOW()

        WHERE content_id = %s
          AND status IN ('PENDING', 'RETRY')
          AND priority > %s

        RETURNING preparation_id
        """,
        (
            priority,
            priority_group,
            trigger_source,
            content_id,
            priority,
        ),
    )

    if cur.fetchone():
        return "PRIORITY_UPDATED"

    return "EXISTING"


# ============================================================
# 04. 대상 선택
# ============================================================

def select_candidates(rows, args):

    candidates = []
    skipped = Counter()

    requested_ids = set(
        args.content_id or []
    )

    demo_ids = set(
        args.demo_id or []
    )

    for row in rows:

        cid = row["content_id"]

        if requested_ids and cid not in requested_ids:
            continue

        if row["already_released"]:
            skipped["ALREADY_RELEASED"] += 1
            continue

        if row["already_extracted_or_pending"]:
            skipped["EXTRACTION_EXISTS"] += 1
            continue

        if getattr(args, "new_only", False) and row["has_preparation_history"]:
            skipped["PREPARATION_HISTORY_EXISTS"] += 1
            continue

        group = row["priority_group"]

        if group == "HOLD":
            skipped["INSUFFICIENT_SOURCE"] += 1
            continue

        if cid in demo_ids:
            group = "P0"

        if args.group and group not in args.group:
            continue

        if (
            args.wiki_mode == "db-only"
            and row["has_lookup_id"]
        ):
            continue

        if (
            args.wiki_mode == "wiki"
            and not row["has_lookup_id"]
        ):
            continue

        priority = PRIORITIES[group]

        if args.trigger == "USER_SEARCH":
            priority = 0

        elif args.trigger == "NEW_CONTENT":
            priority = 10

        candidates.append({
            **row,
            "priority": priority,
            "priority_group": group,
            "wiki_policy": (
                "AUTO"
                if row["has_lookup_id"]
                else "DB_ONLY"
            ),
        })

    candidates.sort(
        key=lambda r: (
            r["priority"],
            -r["description_chars"],
            r["content_id"],
        )
    )

    if args.limit is not None:
        candidates = candidates[:args.limit]

    return candidates, skipped


# ============================================================
# 05. 실행
# ============================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--group",
        nargs="+",
        choices=list(PRIORITIES),
    )

    parser.add_argument(
        "--content-id",
        nargs="+",
        type=int,
    )

    parser.add_argument(
        "--demo-id",
        nargs="+",
        type=int,
    )

    parser.add_argument(
        "--wiki-mode",
        choices=[
            "all",
            "db-only",
            "wiki",
        ],
        default="all",
    )

    parser.add_argument(
        "--trigger",
        choices=[
            "INITIAL_BATCH",
            "USER_SEARCH",
            "NEW_CONTENT",
        ],
        default="INITIAL_BATCH",
    )

    parser.add_argument(
        "--limit",
        type=int,
    )

    parser.add_argument(
        "--run",
        action="store_true",
    )


    parser.add_argument("--bulk", action="store_true")
    parser.add_argument("--new-only", action="store_true")

    args = parser.parse_args()

    if args.bulk and not args.run:
        parser.error("--bulk requires --run")

    if (
        args.limit is not None
        and args.limit <= 0
    ):
        parser.error(
            "--limit은 양수여야 합니다."
        )

    if (
        args.trigger != "INITIAL_BATCH"
        and not args.content_id
    ):
        parser.error(
            "검색 및 신규 등록은 "
            "--content-id가 필요합니다."
        )

    dsn = os.environ.get(
        "ENRICHMENT_DB_DSN"
    )

    if not dsn:
        raise RuntimeError(
            "ENRICHMENT_DB_DSN 환경변수 필요"
        )

    with psycopg.connect(
        dsn,
        row_factory=dict_row,
    ) as conn:

        with conn.cursor() as cur:

            cur.execute(CLASSIFY_SQL)

            rows = cur.fetchall()

            if len(rows) != len({
                r["content_id"]
                for r in rows
            }):
                raise ValueError(
                    "작품 분류 결과 중복"
                )

            candidates, skipped = select_candidates(
                rows, args
            )

            print("=== QUEUE 등록 대상 ===")

            print("전체 영화·드라마:", len(rows))

            print("선택 대상:", len(candidates))

            print("\n[전체 우선순위 분포]")

            print(dict(Counter(
                r["priority_group"]
                for r in rows
            )))

            print("\n[선택된 그룹]")

            print(dict(Counter(
                r["priority_group"]
                for r in candidates
            )))

            print("\n[Wiki 정책]")

            print(dict(Counter(
                r["wiki_policy"]
                for r in candidates
            )))

            print("\n[제외 사유]")
            print(dict(skipped))

            print("\n[등록 대상 중 기존 대기 작업]")

            print(sum(
                r["already_queued"]
                for r in candidates
            ))

            print("\n[상위 10편]")

            for row in candidates[:10]:

                print(
                    row["content_id"],
                    row["title"],
                    row["priority_group"],
                    row["description_chars"],
                    row["wiki_policy"],
                )

            if not args.run:

                print("\n[DRY RUN]")
                print("DB 변경 없음")
                print("LLM 호출 없음")

                return

            if args.bulk:
                payload = [
                    {
                        "content_id": row["content_id"],
                        "priority": row["priority"],
                        "priority_group": row["priority_group"],
                        "trigger_source": args.trigger,
                        "wiki_policy": row["wiki_policy"],
                        "audit_payload": {
                            "classification_version": "initial-priority-v1",
                            "description_chars": row["description_chars"],
                            "existing_topic_count": row["topic_count"],
                            "has_lookup_id": row["has_lookup_id"],
                        },
                    }
                    for row in candidates
                ]

                stats = bulk_enqueue(
                    cur,
                    payload,
                    "preparation",
                    promote_priority=True,
                )

            else:
                stats = Counter()

                for row in candidates:

                    status = enqueue_content(
                        cur,

                        content_id=row["content_id"],

                        priority=row["priority"],

                        priority_group=(
                            row["priority_group"]
                        ),

                        trigger_source=args.trigger,

                        wiki_policy=row["wiki_policy"],

                        audit_payload={
                            "classification_version": (
                                "initial-priority-v1"
                            ),
                            "description_chars": (
                                row["description_chars"]
                            ),
                            "existing_topic_count": (
                                row["topic_count"]
                            ),
                            "has_lookup_id": (
                                row["has_lookup_id"]
                            ),
                        },
                    )

                    stats[status] += 1

    print("\n=== QUEUE 등록 결과 ===")
    print(dict(stats))
    print("DB COMMIT 완료")
    print("LLM 호출 없음")


if __name__ == "__main__":
    main()