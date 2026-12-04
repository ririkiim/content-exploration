import os
import json
import hashlib
import argparse

from pathlib import Path

import psycopg
from psycopg import sql
from dotenv import load_dotenv


BASE = Path(__file__).resolve().parent
ROOT = BASE.parents[1]

PLAN = BASE / "results/book_work_merge_plan_v3.jsonl"

EXPECTED_GROUPS = 199
EXPECTED_ISBNS = 529
EXPECTED_MERGES = 330
EXPECTED_EDITIONS = 43047
EXPECTED_ACTIVE_WORKS = 42717

EXPECTED_PLAN_HASH = (
    "90cc7f8c85a1fb932bc16da2741ca4ea10a62b641ee631abbe92bb42c7bcfbf3"
)


# =========================================================
# 1. 공통 함수
# =========================================================

def require(condition, message):

    if not condition:
        raise RuntimeError(message)


def scalar(conn, query, params=None):

    return conn.execute(
        query, params
    ).fetchone()[0]


def load_plan():

    payload = PLAN.read_bytes()

    plan_hash = hashlib.sha256(
        payload
    ).hexdigest()

    require(
        plan_hash == EXPECTED_PLAN_HASH,
        "검증 완료된 통합 계획과 파일 해시가 다릅니다."
    )

    groups = []
    seen = set()
    group_ids = set()

    for line in payload.decode("utf-8").splitlines():

        if not line.strip():
            continue

        group = json.loads(line)

        if group["decision"] not in {
            "PROPOSE_SAME_WORK",
            "PROPOSE_SAME_VOLUME",
        }:
            continue

        editions = group["editions"]
        group_id = group["candidate_group_id"]

        require(
            group_id not in group_ids,
            "그룹 ID 중복"
        )

        group_ids.add(group_id)

        require(
            len(editions) == group["edition_count"],
            "판본 수 불일치"
        )

        require(
            len(editions) >= 2,
            "단일 판본 그룹 발견"
        )

        isbns = {
            r["isbn13"] for r in editions
        }

        require(
            len(isbns) == len(editions),
            "그룹 내부 ISBN 중복"
        )

        require(
            not seen.intersection(isbns),
            "그룹 간 ISBN 중복"
        )

        require(
            group["representative_isbn"] in isbns,
            "대표 판본 누락"
        )

        seen.update(isbns)
        groups.append(group)

    require(
        len(groups) == EXPECTED_GROUPS,
        "그룹 수 변경"
    )

    require(
        len(seen) == EXPECTED_ISBNS,
        "ISBN 수 변경"
    )

    return groups, plan_hash


# =========================================================
# 2. 기존 FK 참조 확인
# =========================================================

def check_references(
    conn,
    table,
    column,
    temp_table,
    temp_column,
    excluded
):

    refs = conn.execute("""
        SELECT
            n.nspname,
            r.relname,
            a.attname

        FROM pg_constraint c

        JOIN pg_class r
          ON r.oid = c.conrelid

        JOIN pg_namespace n
          ON n.oid = r.relnamespace

        CROSS JOIN LATERAL
            unnest(c.conkey, c.confkey)
            AS k(local_num, remote_num)

        JOIN pg_attribute a
          ON a.attrelid = c.conrelid
         AND a.attnum = k.local_num

        JOIN pg_attribute b
          ON b.attrelid = c.confrelid
         AND b.attnum = k.remote_num

        WHERE c.contype = 'f'
          AND c.confrelid = %s::regclass
          AND b.attname = %s

    """, (table, column)).fetchall()

    for schema, name, col in refs:

        if (schema, name) in excluded:
            continue

        query = sql.SQL("""
            SELECT EXISTS (
                SELECT 1
                FROM {} r
                JOIN {} t
                  ON r.{} = t.{}
            )
        """).format(
            sql.Identifier(schema, name),
            sql.Identifier(temp_table),
            sql.Identifier(col),
            sql.Identifier(temp_column),
        )

        require(
            not scalar(conn, query),
            f"기존 참조 발견: {schema}.{name}.{col}"
        )


# =========================================================
# 3. 통합 계획 임시 테이블
# =========================================================

def prepare_plan(conn, groups):

    conn.execute("""
        CREATE TEMP TABLE merge_input (
            group_id text NOT NULL,
            isbn13 text PRIMARY KEY,
            representative boolean NOT NULL
        ) ON COMMIT DROP
    """)

    values = [
        (
            g["candidate_group_id"],
            e["isbn13"],
            e["isbn13"] == g["representative_isbn"]
        )
        for g in groups
        for e in g["editions"]
    ]

    with conn.cursor() as cur:

        cur.executemany("""
            INSERT INTO merge_input
            VALUES (%s, %s, %s)
        """, values)

    conn.execute("""
        CREATE TEMP TABLE merge_member
        ON COMMIT DROP AS

        SELECT
            i.group_id,
            i.isbn13,
            i.representative,
            b.book_edition_id,
            b.content_id AS old_id,

            MIN(b.content_id) OVER (
                PARTITION BY i.group_id
            ) AS target_id

        FROM merge_input i

        JOIN public.book_edition b
          ON b.isbn13 = i.isbn13

        JOIN public.content c
          ON c.content_id = b.content_id

        WHERE c.content_type = 'book'
    """)

    require(
        scalar(
            conn,
            "SELECT COUNT(*) FROM merge_member"
        ) == EXPECTED_ISBNS,
        "통합 대상 판본 누락"
    )

    require(
        not scalar(conn, """
            SELECT EXISTS (
                SELECT old_id
                FROM merge_member
                GROUP BY old_id
                HAVING COUNT(DISTINCT group_id) > 1
            )
        """),
        "한 작품이 여러 통합 그룹에 존재"
    )

    remaining = scalar(conn, """
        SELECT COUNT(DISTINCT old_id)
        FROM merge_member
        WHERE old_id <> target_id
    """)

    # 이미 통합된 경우
    if remaining == 0:

        require(
            scalar(conn, """
                SELECT COUNT(DISTINCT target_id)
                FROM merge_member
            """) == EXPECTED_GROUPS,
            "통합 완료 그룹 수 불일치"
        )

        return False

    require(
        remaining == EXPECTED_MERGES,
        "예상 통합 수 불일치 또는 부분 통합 상태"
    )

    require(
        scalar(conn, """
            SELECT COUNT(DISTINCT old_id)
            FROM merge_member
        """) == EXPECTED_ISBNS,
        "초기 작품 구성 변경"
    )

    require(
        not scalar(conn, """
            SELECT EXISTS (
                SELECT 1
                FROM public.book_edition b

                JOIN merge_member m
                  ON m.old_id = b.content_id

                WHERE NOT EXISTS (
                    SELECT 1
                    FROM merge_member x
                    WHERE x.book_edition_id =
                          b.book_edition_id
                )
            )
        """),
        "계획에 없는 추가 판본 발견"
    )

    conn.execute("""
        CREATE TEMP TABLE merge_map
        ON COMMIT DROP AS

        SELECT DISTINCT
            group_id,
            old_id,
            target_id,
            isbn13

        FROM merge_member
    """)

    return True


# =========================================================
# 4. 통합 전 검증
# =========================================================

def preflight(conn):

    require(
        scalar(conn, """
            SELECT COUNT(*)
            FROM public.content
            WHERE content_type = 'book'
        """) == EXPECTED_EDITIONS,
        "도서 작품 수 변경"
    )

    require(
        scalar(conn, """
            SELECT COUNT(*)
            FROM public.book_edition
        """) == EXPECTED_EDITIONS,
        "전체 판본 수 변경"
    )

    require(
        scalar(conn, """
            SELECT COUNT(*)
            FROM public.content
            WHERE content_type = 'book'
              AND (
                  title IS NULL
                  OR BTRIM(title) = ''
              )
        """) == 0,
        "제목 누락 작품 존재"
    )

    require(
        scalar(conn, """
            SELECT COUNT(*)

            FROM merge_member m

            JOIN book_ingestion.edition_state s
              ON s.book_edition_id = m.book_edition_id
             AND s.isbn13 = m.isbn13
        """) == EXPECTED_ISBNS,
        "edition_state 정합성 오류"
    )

    require(
        not scalar(conn, """
            SELECT EXISTS (
                SELECT 1

                FROM book_ingestion.edition_state s

                JOIN merge_member m
                  USING (book_edition_id)

                WHERE s.metadata ? 'content_id'
            )
        """),
        "edition_state metadata에 콘텐츠 ID 존재"
    )

    # 직접 FK가 있는 관계 테이블 검사
    check_references(
        conn,
        "public.content",
        "content_id",
        "merge_map",
        "old_id",
        {
            ("public", "book_edition"),
            ("public", "content_keyword"),
            ("public", "content_source_map"),
        }
    )

    # 직접 FK가 없는 파생 테이블 검사
    require(
        not scalar(conn, """
            SELECT EXISTS (
                SELECT 1

                FROM dictionary_v2.content_concept_v1 c

                JOIN merge_map m
                  ON m.old_id = c.content_id
            )
        """),
        "기존 도서-개념 연결 발견"
    )

    print("제목 및 판본 검증: PASS")
    print("기존 관계 참조 검증: PASS")
    print("edition_state 검증: PASS")


# =========================================================
# 5. 키워드 통합 계획
# =========================================================

def prepare_keywords(conn):

    conn.execute("""
        CREATE TEMP TABLE merge_keyword
        ON COMMIT DROP AS

        SELECT
            k.keyword_id,
            m.old_id,
            m.target_id,
            m.isbn13,

            FIRST_VALUE(k.keyword_id) OVER (
                PARTITION BY
                    m.target_id,
                    k.source_name,
                    COALESCE(k.source_keyword_id, ''),
                    k.keyword_normalized

                ORDER BY
                    (m.old_id = m.target_id) DESC,
                    k.keyword_id
            ) AS keep_keyword_id

        FROM public.content_keyword k

        JOIN merge_map m
          ON m.old_id = k.content_id
    """)

    check_references(
        conn,
        "public.content_keyword",
        "keyword_id",
        "merge_keyword",
        "keyword_id",
        set()
    )

    # 현재 통합 대상은 ISBN 하나당
    # 하나의 by_isbn 근거를 가져야 한다.
    invalid = scalar(conn, """
        SELECT COUNT(*)

        FROM merge_keyword m

        JOIN public.content_keyword k
          USING (keyword_id)

        WHERE k.source_name <> 'data4library'

           OR jsonb_typeof(
               k.source_location->'by_isbn'
           ) IS DISTINCT FROM 'object'

           OR jsonb_typeof(
               k.source_location->'by_isbn'->m.isbn13
           ) IS DISTINCT FROM 'object'

           OR k.source_location->'by_isbn'
              IS DISTINCT FROM jsonb_build_object(
                  m.isbn13,
                  k.source_location->'by_isbn'->m.isbn13
              )
    """)

    require(
        invalid == 0,
        f"예상하지 못한 키워드 출처 구조: {invalid}"
    )

    print("키워드 출처 구조 검증: PASS")


# =========================================================
# 6. 통합 관리 스키마
# =========================================================

def create_merge_schema(conn):

    conn.execute("""
        ALTER TABLE public.content

        ADD COLUMN merge_status text
            NOT NULL DEFAULT 'ACTIVE',

        ADD COLUMN merged_into_content_id bigint
            REFERENCES public.content(content_id),

        ADD CONSTRAINT content_merge_state_check
        CHECK (
            (
                merge_status = 'ACTIVE'
                AND merged_into_content_id IS NULL
            )
            OR
            (
                merge_status = 'MERGED'
                AND content_type = 'book'
                AND merged_into_content_id IS NOT NULL
                AND merged_into_content_id < content_id
            )
        )
    """)

    conn.execute("""
        CREATE TABLE
            book_ingestion.work_merge_history_v1 (

            old_content_id bigint PRIMARY KEY,

            merged_into_content_id bigint NOT NULL,

            candidate_group_id text NOT NULL,
            plan_hash text NOT NULL,

            original_content jsonb NOT NULL,

            merged_at timestamptz
                NOT NULL DEFAULT now()
        )
    """)

    conn.execute("""
        CREATE TABLE
            book_ingestion.keyword_merge_origin_v1 (

            original_keyword_id bigint PRIMARY KEY,

            surviving_keyword_id bigint NOT NULL,

            original_content_id bigint NOT NULL,

            merged_content_id bigint NOT NULL,

            isbn13 text NOT NULL,

            original_keyword jsonb NOT NULL,

            plan_hash text NOT NULL,

            created_at timestamptz
                NOT NULL DEFAULT now()
        )
    """)

    conn.execute("""
        CREATE INDEX idx_keyword_merge_origin_survivor

        ON book_ingestion.keyword_merge_origin_v1
        (surviving_keyword_id)
    """)

    conn.execute("""
        CREATE VIEW book_ingestion.v_active_content AS

        SELECT *
        FROM public.content
        WHERE merge_status = 'ACTIVE'
    """)


# =========================================================
# 7. 판본별 키워드 출처 병합
# =========================================================

def merge_keyword_locations(conn):

    updated = conn.execute("""
        WITH combined AS (

            SELECT
                m.keep_keyword_id,

                jsonb_object_agg(
                    src.key,
                    src.value
                ) AS by_isbn

            FROM merge_keyword m

            JOIN public.content_keyword k
              USING (keyword_id)

            CROSS JOIN LATERAL jsonb_each(
                k.source_location->'by_isbn'
            ) src

            GROUP BY m.keep_keyword_id
        )

        UPDATE public.content_keyword k

        SET source_location =
            COALESCE(
                k.source_location,
                '{}'::jsonb
            )
            || jsonb_build_object(
                'by_isbn',
                c.by_isbn
            )

        FROM combined c

        WHERE k.keyword_id = c.keep_keyword_id

          AND k.source_location->'by_isbn'
              IS DISTINCT FROM c.by_isbn
    """).rowcount

    print("판본별 키워드 출처 병합:", updated)


# =========================================================
# 8. 실제 작품 통합
# =========================================================

def apply_merge(conn, plan_hash):

    # 1. 기존 작품 정보 및 통합 이력 보존
    conn.execute("""
        INSERT INTO
            book_ingestion.work_merge_history_v1 (
                old_content_id,
                merged_into_content_id,
                candidate_group_id,
                plan_hash,
                original_content
            )

        SELECT
            m.old_id,
            m.target_id,
            m.group_id,
            %s,
            to_jsonb(c)

        FROM merge_map m

        JOIN public.content c
          ON c.content_id = m.old_id

        WHERE m.old_id <> m.target_id

    """, (plan_hash,))

    # 2. 키워드 원본 근거 보존
    archived = conn.execute("""
        INSERT INTO
            book_ingestion.keyword_merge_origin_v1 (
                original_keyword_id,
                surviving_keyword_id,
                original_content_id,
                merged_content_id,
                isbn13,
                original_keyword,
                plan_hash
            )

        SELECT
            m.keyword_id,
            m.keep_keyword_id,
            m.old_id,
            m.target_id,
            m.isbn13,
            to_jsonb(k),
            %s

        FROM merge_keyword m

        JOIN public.content_keyword k
          USING (keyword_id)

    """, (plan_hash,)).rowcount

    # 3. 기존 대표 판본 해제
    conn.execute("""
        UPDATE public.book_edition b

        SET is_representative = false,
            updated_at = now()

        FROM merge_member m

        WHERE b.book_edition_id = m.book_edition_id
          AND b.is_representative
    """)

    # 4. 판본 ID 유지, 작품 ID만 이동
    moved_editions = conn.execute("""
        UPDATE public.book_edition b

        SET content_id = m.target_id,
            updated_at = now()

        FROM merge_member m

        WHERE b.book_edition_id = m.book_edition_id
          AND b.content_id <> m.target_id
    """).rowcount

    # 5. 대표 판본 재선정
    conn.execute("""
        UPDATE public.book_edition b

        SET is_representative = true,
            updated_at = now()

        FROM merge_member m

        WHERE b.book_edition_id = m.book_edition_id
          AND m.representative
    """)

    # 6. 출처 매핑 이동
    moved_sources = conn.execute("""
        UPDATE public.content_source_map s

        SET content_id = m.target_id

        FROM merge_map m

        WHERE s.content_id = m.old_id
          AND m.old_id <> m.target_id
    """).rowcount

    # 7. 중복 제거 전에 판본별 출처 병합
    merge_keyword_locations(conn)

    # 8. 중복 키워드 제거
    removed_keywords = conn.execute("""
        DELETE FROM public.content_keyword k

        USING merge_keyword m

        WHERE k.keyword_id = m.keyword_id
          AND m.keyword_id <> m.keep_keyword_id
    """).rowcount

    # 9. 보존 키워드 이동
    moved_keywords = conn.execute("""
        UPDATE public.content_keyword k

        SET content_id = m.target_id

        FROM merge_keyword m

        WHERE k.keyword_id = m.keyword_id
          AND k.keyword_id = m.keep_keyword_id
          AND m.old_id <> m.target_id
    """).rowcount

    # 10. 기존 콘텐츠 ID 보존 및 리다이렉트
    merged = conn.execute("""
        UPDATE public.content c

        SET merge_status = 'MERGED',
            merged_into_content_id = m.target_id,
            updated_at = now()

        FROM merge_map m

        WHERE c.content_id = m.old_id
          AND m.old_id <> m.target_id
    """).rowcount

    print("\n=== 실제 통합 처리 ===")

    print("이동 판본:", moved_editions)
    print("이동 출처 매핑:", moved_sources)
    print("키워드 원본 보존:", archived)
    print("중복 키워드 제거:", removed_keywords)
    print("키워드 이동:", moved_keywords)
    print("MERGED 작품:", merged)

    require(
        moved_editions == EXPECTED_MERGES,
        "판본 이동 수 오류"
    )

    require(
        merged == EXPECTED_MERGES,
        "작품 통합 수 오류"
    )

    return removed_keywords, archived


# =========================================================
# 9. 대표 작품 메타데이터 동기화
# =========================================================

def sync_representative_metadata(conn):

    updated = conn.execute("""
        UPDATE public.content c

        SET
            title = s.metadata->>'title',

            original_title = s.metadata->>'title',

            normalized_title =
                s.metadata->>'normalized_title',

            release_year = COALESCE(
                (s.metadata->>'pub_year')::integer,
                c.release_year
            ),

            updated_at = now()

        FROM merge_member m

        JOIN book_ingestion.edition_state s
          ON s.book_edition_id = m.book_edition_id

        WHERE c.content_id = m.target_id

          AND m.representative

          AND (
              c.title,
              c.original_title,
              c.normalized_title,
              c.release_year
          ) IS DISTINCT FROM (
              s.metadata->>'title',
              s.metadata->>'title',
              s.metadata->>'normalized_title',
              COALESCE(
                  (s.metadata->>'pub_year')::integer,
                  c.release_year
              )
          )
    """).rowcount

    print("대표 작품 메타데이터 동기화:", updated)


# =========================================================
# 10. 최종 정합성 검증
# =========================================================

def validate(conn, plan_hash):

    checks = {

        "전체 도서 행": (
            """
            SELECT COUNT(*)
            FROM public.content
            WHERE content_type = 'book'
            """,
            EXPECTED_EDITIONS
        ),

        "활성 도서 작품": (
            """
            SELECT COUNT(*)
            FROM public.content
            WHERE content_type = 'book'
              AND merge_status = 'ACTIVE'
            """,
            EXPECTED_ACTIVE_WORKS
        ),

        "통합된 작품": (
            """
            SELECT COUNT(*)
            FROM public.content
            WHERE merge_status = 'MERGED'
            """,
            EXPECTED_MERGES
        ),

        "전체 판본": (
            """
            SELECT COUNT(*)
            FROM public.book_edition
            """,
            EXPECTED_EDITIONS
        ),

        "고유 ISBN": (
            """
            SELECT COUNT(DISTINCT isbn13)
            FROM public.book_edition
            """,
            EXPECTED_EDITIONS
        ),

        "대표 판본": (
            """
            SELECT COUNT(*)
            FROM public.book_edition
            WHERE is_representative
            """,
            EXPECTED_ACTIVE_WORKS
        ),

        "통합 이력": (
            """
            SELECT COUNT(*)
            FROM book_ingestion.work_merge_history_v1
            """,
            EXPECTED_MERGES
        ),

        "제목 누락 작품": (
            """
            SELECT COUNT(*)
            FROM public.content
            WHERE content_type = 'book'
              AND (
                  title IS NULL
                  OR BTRIM(title) = ''
              )
            """,
            0
        ),

        "대표 판본이 없거나 여러 개인 활성 도서": (
            """
            SELECT COUNT(*)
            FROM (
                SELECT c.content_id

                FROM public.content c

                LEFT JOIN public.book_edition b
                  USING (content_id)

                WHERE c.content_type = 'book'
                  AND c.merge_status = 'ACTIVE'

                GROUP BY c.content_id

                HAVING COUNT(*) FILTER (
                    WHERE b.is_representative
                ) <> 1
            ) x
            """,
            0
        ),

        "계획과 다른 대표 판본": (
            """
            SELECT COUNT(*)

            FROM merge_member m

            JOIN public.book_edition b
              USING (book_edition_id)

            WHERE b.is_representative
                  IS DISTINCT FROM m.representative

               OR b.content_id <> m.target_id
            """,
            0
        ),

        "MERGED 작품에 남은 판본": (
            """
            SELECT COUNT(*)

            FROM public.book_edition b

            JOIN public.content c
              USING (content_id)

            WHERE c.merge_status = 'MERGED'
            """,
            0
        ),

        "MERGED 작품에 남은 키워드": (
            """
            SELECT COUNT(*)

            FROM public.content_keyword k

            JOIN public.content c
              USING (content_id)

            WHERE c.merge_status = 'MERGED'
            """,
            0
        ),

        "MERGED 작품에 남은 출처": (
            """
            SELECT COUNT(*)

            FROM public.content_source_map s

            JOIN public.content c
              USING (content_id)

            WHERE c.merge_status = 'MERGED'
            """,
            0
        ),

        "잘못된 리다이렉트": (
            """
            SELECT COUNT(*)

            FROM public.content c

            LEFT JOIN public.content t
              ON t.content_id =
                 c.merged_into_content_id

            WHERE c.merge_status = 'MERGED'

              AND (
                  t.content_id IS NULL
                  OR t.merge_status <> 'ACTIVE'
                  OR t.content_type <> 'book'
              )
            """,
            0
        ),

        "ISBN 출처 매핑 불일치": (
            """
            SELECT COUNT(*)

            FROM public.book_edition b

            LEFT JOIN public.content_source_map s
              ON s.source_name = 'data4library_book'
             AND s.source_id = b.isbn13

            WHERE s.content_id
                  IS DISTINCT FROM b.content_id
            """,
            0
        ),

        "edition_state 연결 불일치": (
            """
            SELECT COUNT(*)

            FROM public.book_edition b

            LEFT JOIN book_ingestion.edition_state s
              ON s.book_edition_id =
                 b.book_edition_id

            WHERE s.isbn13
                  IS DISTINCT FROM b.isbn13
            """,
            0
        ),

        "키워드 판본 근거 손실": (
            """
            SELECT COUNT(*)

            FROM
                book_ingestion.keyword_merge_origin_v1 o

            LEFT JOIN public.content_keyword k
              ON k.keyword_id =
                 o.surviving_keyword_id

            WHERE k.keyword_id IS NULL

               OR k.content_id <> o.merged_content_id

               OR (
                   k.source_location
                       ->'by_isbn'
                       ->o.isbn13
               ) IS DISTINCT FROM (
                   o.original_keyword
                       ->'source_location'
                       ->'by_isbn'
                       ->o.isbn13
               )
            """,
            0
        ),
    }

    print("\n=== 최종 검증 ===")

    for name, (query, expected) in checks.items():

        actual = scalar(conn, query)

        require(
            actual == expected,
            f"{name}: {actual} != {expected}"
        )

        print(f"{name}: {actual:,} | PASS")

    require(
        scalar(conn, """
            SELECT COUNT(*)

            FROM book_ingestion.work_merge_history_v1

            WHERE plan_hash = %s

        """, (plan_hash,)) == EXPECTED_MERGES,
        "통합 계획 해시 불일치"
    )

    print("통합 계획 해시: PASS")


# =========================================================
# 11. MAIN
# =========================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--commit",
        action="store_true"
    )

    args = parser.parse_args()

    groups, plan_hash = load_plan()

    load_dotenv(ROOT / ".env")

    # 기존 07 적재기와 동일한 DB 연결 사용
    dsn = os.getenv("DATABASE_URL")

    require(bool(dsn), "DATABASE_URL 누락")

    print("통합 그룹:", len(groups))
    print("통합 ISBN:", EXPECTED_ISBNS)
    print("계획 SHA256:", plan_hash)

    with psycopg.connect(dsn) as conn:

        conn.execute("""
            SET LOCAL lock_timeout = '5s'
        """)

        require(
            scalar(conn, "SELECT current_database()")
            == "content_exploration",
            "잘못된 DB 연결"
        )

        # 기존 07 적재기와 동시 실행 방지
        require(
            scalar(conn, """
                SELECT pg_try_advisory_xact_lock(
                    hashtext('book_ingestion.v1')::bigint
                )
            """),
            "다른 도서 적재기가 실행 중입니다."
        )

        conn.execute("""
            LOCK TABLE
                public.content,
                public.book_edition,
                public.content_keyword,
                public.content_source_map,
                book_ingestion.edition_state

            IN SHARE ROW EXCLUSIVE MODE
        """)

        # 이미 통합된 경우 변경 없이 검증 종료
        if not prepare_plan(conn, groups):

            validate(conn, plan_hash)

            print("\n이미 통합된 계획")
            print("변경 작품: 0")

            conn.rollback()
            return

        preflight(conn)
        prepare_keywords(conn)

        sources_before = scalar(conn, """
            SELECT COUNT(*)
            FROM public.content_source_map
        """)

        keywords_before = scalar(conn, """
            SELECT COUNT(*)
            FROM public.content_keyword
        """)

        keyword_origins = scalar(conn, """
            SELECT COUNT(*)
            FROM merge_keyword
        """)

        expected_removed = scalar(conn, """
            SELECT COUNT(*)
            FROM merge_keyword
            WHERE keyword_id <> keep_keyword_id
        """)

        print("\n=== 적재 전 영향 범위 ===")

        print("키워드 근거 대상:", keyword_origins)
        print("중복 제거 예정:", expected_removed)

        # 스키마 생성도 같은 트랜잭션에서 수행
        create_merge_schema(conn)

        removed, archived = apply_merge(
            conn,
            plan_hash
        )

        sync_representative_metadata(conn)

        validate(conn, plan_hash)

        require(
            removed == expected_removed,
            "중복 키워드 제거 수 불일치"
        )

        require(
            archived == keyword_origins,
            "키워드 원본 보존 수 불일치"
        )

        require(
            scalar(conn, """
                SELECT COUNT(*)
                FROM book_ingestion.keyword_merge_origin_v1
            """) == keyword_origins,
            "키워드 원본 이력 수 불일치"
        )

        require(
            scalar(conn, """
                SELECT COUNT(*)
                FROM public.content_source_map
            """) == sources_before,
            "출처 매핑 손실"
        )

        require(
            scalar(conn, """
                SELECT COUNT(*)
                FROM public.content_keyword
            """) == keywords_before - removed,
            "키워드 집계 불일치"
        )

        print("키워드 원본 보존: PASS")
        print("출처 매핑 보존: PASS")
        print("키워드 정합성: PASS")

        if args.commit:

            conn.commit()

            print("\n[COMMIT 완료]")

        else:

            conn.rollback()

            print(
                "\n[DRY RUN 완료 — 전체 ROLLBACK]"
            )


if __name__ == "__main__":
    main()
