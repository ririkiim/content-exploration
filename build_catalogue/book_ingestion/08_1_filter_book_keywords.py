import os
import re
import runpy
import argparse

from pathlib import Path
from collections import defaultdict

import psycopg
from dotenv import load_dotenv


BASE = Path(__file__).resolve().parent
ROOT = BASE.parents[1]

RULE_VERSION = "book-keyword-filter-v2"

TABLE = "dictionary_v2.book_keyword_decision_v1"


# =====================================================
# 1. 기존 제목 정규화 함수 재사용
# =====================================================

module = runpy.run_path(
    str(BASE / "06_2_resolve_book_works.py")
)

normalize = module["normalize"]
work_title = module["work_title"]


STOPWORDS = {
    "발간",
    "출간",
    "재출간",
    "출판",
    "개정판",
    "개정증보판",
    "증보판",
    "초판본",
    "특별판",
    "기념판",
    "한정판",
    "양장본",
    "보급판",
    "에디션",
    "표지디자인",
    "추천사",
    "책소개",
    "출판사서평",
    "선정",
    "독자",
    "베스트셀러",
    "스테디셀러",
    "수록",
    "누적조회수",
    "연보",
    "서문",
    "해설",
    "일러스트",
    "top",
}


def scalar(conn, sql, params=None):
    return conn.execute(sql, params).fetchone()[0]


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def compact(text):
    return re.sub(r"\s+", "", normalize(text))


def title_keys(title, authors):

    text = normalize(title)

    # 기존 작품 식별용 정규화
    strict_key = work_title(text, authors)

    # 키워드 정제에서만 부제 분리
    # 일반적인 하이픈 및 괄호는 함부로 제거하지 않는다.
    base = re.split(
        r"\s*[:=]\s*|\s+[-–—]\s+",
        text,
        maxsplit=1
    )[0]

    base_key = work_title(base, authors)

    return {
        compact(text),
        strict_key,
        base_key,
    } - {""}


# =====================================================
# 2. 작품별 전체 판본 메타데이터 통합
# =====================================================

def build_metadata(conn):

    rows = conn.execute("""
        SELECT
            b.content_id,
            b.book_edition_id,
            b.isbn13,
            COALESCE(
                s.metadata->>'title',
                c.title
            ),
            b.publisher,
            b.contributors

        FROM public.book_edition b

        JOIN public.content c
            USING (content_id)

        JOIN book_ingestion.edition_state s
            USING (book_edition_id)

        WHERE c.content_type = 'book'
          AND c.merge_status = 'ACTIVE'
    """).fetchall()

    works = defaultdict(
        lambda: {
            "titles": set(),
            "contributors": set(),
            "parts": set(),
            "publishers": set(),
            "explicit_people": set(),
        }
    )

    editions = []

    for (
        content_id,
        edition_id,
        isbn,
        title,
        publisher,
        contributors
    ) in rows:

        item = works[content_id]

        authors = tuple(sorted({
            normalize(c["name"])

            for c in contributors

            if c.get("role") == "author"
            and c.get("name")
        }))

        item["titles"].update(
            title_keys(title, authors)
        )

        if publisher:
            item["publishers"].add(
                normalize(publisher)
            )

        for contributor in contributors:

            name = normalize(
                contributor.get("name")
            )

            if not name:
                continue

            item["contributors"].add(name)

            if (
                contributor.get("role_basis")
                != "EXPLICIT"
            ):
                continue

            # 헤르만 헤세 -> 헤르만, 헤세
            # 조지 오웰 -> 조지, 오웰
            if " " in name:

                item["parts"].update(
                    token

                    for token in name.split()

                    if len(token) >= 2
                    and token.isalpha()
                )

            if contributor.get("role") in {
                "author",
                "original_author",
                "translator",
            }:
                item["explicit_people"].add(name)

        editions.append((
            isbn,
            edition_id,
            content_id,
        ))

    print("활성 도서 판본:", len(editions))
    print("활성 도서 작품:", len(works))

    require(
        len(editions) == scalar(conn, """
            SELECT COUNT(*)
            FROM public.book_edition
        """),
        "판본 메타데이터 누락"
    )

    require(
        len(works) == scalar(conn, """
            SELECT COUNT(*)
            FROM public.content
            WHERE content_type = 'book'
              AND merge_status = 'ACTIVE'
        """),
        "활성 도서 메타데이터 누락"
    )

    return works, editions


# =====================================================
# 3. SQL 처리를 위한 임시 테이블
# =====================================================

def stage_metadata(conn, works, editions):

    conn.execute("""
        CREATE TEMP TABLE work_meta (
            content_id bigint PRIMARY KEY,
            title_keys text[],
            contributor_keys text[],
            contributor_parts text[],
            publisher_keys text[],
            explicit_people text[]
        ) ON COMMIT DROP;

        CREATE TEMP TABLE edition_meta (
            isbn13 text PRIMARY KEY,
            book_edition_id bigint,
            content_id bigint
        ) ON COMMIT DROP;

        CREATE TEMP TABLE book_stopword (
            keyword text PRIMARY KEY
        ) ON COMMIT DROP;
    """)

    with conn.cursor() as cur:

        with cur.copy("""
            COPY work_meta FROM STDIN
        """) as copy:

            for content_id, w in works.items():

                copy.write_row((
                    content_id,
                    sorted(w["titles"]),
                    sorted(w["contributors"]),
                    sorted(w["parts"]),
                    sorted(w["publishers"]),
                    sorted(w["explicit_people"]),
                ))

        with cur.copy("""
            COPY edition_meta FROM STDIN
        """) as copy:

            for row in editions:
                copy.write_row(row)

        with cur.copy("""
            COPY book_stopword FROM STDIN
        """) as copy:

            for word in sorted(STOPWORDS):
                copy.write_row((word,))

    conn.execute("""
        CREATE TEMP TABLE book_title_person AS

        SELECT DISTINCT
            w.content_id,
            title_key,
            person_key

        FROM work_meta w

        CROSS JOIN LATERAL
            unnest(w.title_keys) title_key

        CROSS JOIN LATERAL
            unnest(w.explicit_people) person_key;

        CREATE INDEX ON book_title_person (
            title_key,
            person_key,
            content_id
        );

        ANALYZE work_meta;
        ANALYZE edition_meta;
        ANALYZE book_title_person;
    """)

    print("작품별 메타데이터 통합: PASS")


# =====================================================
# 4. 원본 키워드의 ISBN 근거 검사
# =====================================================

def stage_keywords(conn):

    bad = scalar(conn, """
        SELECT COUNT(*)

        FROM public.content_keyword k

        JOIN public.content c
            USING (content_id)

        WHERE c.content_type = 'book'
          AND c.merge_status = 'ACTIVE'
          AND k.source_name = 'data4library'

          AND (
              jsonb_typeof(
                  k.source_location->'by_isbn'
              ) IS DISTINCT FROM 'object'

              OR k.source_location->'by_isbn'
                  = '{}'::jsonb
          )
    """)

    require(
        bad == 0,
        f"ISBN 근거 누락 키워드: {bad}"
    )

    conn.execute("""
        CREATE TEMP TABLE keyword_input AS

        SELECT
            k.keyword_id,
            k.content_id,
            k.keyword_name,
            k.keyword_normalized,

            lower(
                normalize(
                    k.keyword_normalized,
                    NFKC
                )
            ) AS match_key,

            regexp_replace(
                lower(
                    normalize(
                        k.keyword_normalized,
                        NFKC
                    )
                ),
                '[[:space:]]+',
                '',
                'g'
            ) AS compact_key,

            src.key AS isbn13,

            CASE

                WHEN jsonb_typeof(
                    src.value->'weight'
                ) = 'number'

                THEN (
                    src.value->>'weight'
                )::numeric

                ELSE NULL

            END AS source_weight

        FROM public.content_keyword k

        JOIN public.content c
            USING (content_id)

        CROSS JOIN LATERAL
            jsonb_each(
                k.source_location->'by_isbn'
            ) src

        WHERE c.content_type = 'book'
          AND c.merge_status = 'ACTIVE'
          AND k.source_name = 'data4library';

        CREATE INDEX ON keyword_input(isbn13);

        ANALYZE keyword_input;
    """)

    bad = scalar(conn, """
        SELECT COUNT(*)

        FROM keyword_input k

        LEFT JOIN edition_meta e
            ON e.isbn13 = k.isbn13

        WHERE e.book_edition_id IS NULL
           OR e.content_id
                IS DISTINCT FROM k.content_id
    """)

    require(
        bad == 0,
        f"잘못된 ISBN 참조: {bad}"
    )

    print(
        "ISBN별 키워드 근거:",
        scalar(conn, """
            SELECT COUNT(*)
            FROM keyword_input
        """)
    )

    print(
        "가중치 누락:",
        scalar(conn, """
            SELECT COUNT(*)
            FROM keyword_input
            WHERE source_weight IS NULL
        """)
    )

    print("원본 키워드 근거 검사: PASS")


# =====================================================
# 5. 키워드 잡음 판정
# =====================================================

DECISION_SQL = """
CREATE TEMP TABLE stage_decision AS

WITH flags AS (

    SELECT
        k.keyword_id,
        k.content_id,
        e.book_edition_id,
        k.isbn13,

        k.keyword_name,
        k.keyword_normalized,
        k.source_weight,

        k.match_key
            = ANY(w.contributor_keys)
            AS contributor_match,

        k.match_key
            = ANY(w.contributor_parts)
            AS contributor_part_match,

        k.match_key
            = ANY(w.publisher_keys)
            AS publisher_match,

        (
            sw.keyword IS NOT NULL

            OR k.compact_key ~
                '^[0-9]+(장|가지)$'

            OR k.compact_key ~
                '^part[0-9]+$'

        ) AS stopword_match,

        k.compact_key
            = ANY(w.title_keys)
            AS self_title_match,

        EXISTS (

            SELECT 1

            FROM book_title_person p

            WHERE p.title_key
                = k.compact_key

              AND p.content_id
                <> k.content_id

              AND p.person_key
                = ANY(w.explicit_people)

        ) AS other_title_match

    FROM keyword_input k

    JOIN edition_meta e
        ON e.isbn13 = k.isbn13
       AND e.content_id = k.content_id

    JOIN work_meta w
        ON w.content_id = k.content_id

    LEFT JOIN book_stopword sw
        ON sw.keyword = k.match_key

)

SELECT
    f.*,

    CASE

        WHEN contributor_match
            THEN 'HOLD_CONTRIBUTOR'

        WHEN publisher_match
            THEN 'HOLD_PUBLISHER'

        WHEN stopword_match
            THEN 'HOLD_STOPWORD'

        WHEN self_title_match
            THEN 'HOLD_SELF_TITLE'

        WHEN other_title_match
            THEN 'HOLD_OTHER_TITLE'

        WHEN contributor_part_match
            THEN 'HOLD_CONTRIBUTOR_PART'

        ELSE 'PASS'

    END AS decision,

    %s::text AS rule_version

FROM flags f
"""


# =====================================================
# 6. 판정 결과 보존 및 재실행 지원
# =====================================================

def save_decisions(conn):

    conn.execute(
        DECISION_SQL,
        (RULE_VERSION,)
    )

    conn.execute("""
        ALTER TABLE stage_decision
        ADD PRIMARY KEY (
            keyword_id,
            isbn13
        );

        ANALYZE stage_decision;
    """)

    original_count = scalar(conn, """
        SELECT COUNT(*)

        FROM public.content_keyword k

        JOIN public.content c
            USING (content_id)

        WHERE c.content_type = 'book'
          AND c.merge_status = 'ACTIVE'
          AND k.source_name = 'data4library'
    """)

    input_count = scalar(conn, """
        SELECT COUNT(*) FROM keyword_input
    """)

    output_count, unique_keywords = conn.execute("""
        SELECT
            COUNT(*),
            COUNT(DISTINCT keyword_id)
        FROM stage_decision
    """).fetchone()

    require(
        input_count == output_count,
        "ISBN 키워드 근거 손실"
    )

    require(
        original_count == unique_keywords,
        "작품 키워드 근거 손실"
    )

    print("원본 작품-키워드:", original_count)
    print("ISBN별 입력:", input_count)
    print("판정 결과:", output_count)
    print("원본 근거 보존: PASS")

    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
            LIKE stage_decision
            INCLUDING ALL
        )
    """)

    other_version = scalar(
        conn,
        f"""
        SELECT COUNT(*)
        FROM {TABLE}
        WHERE rule_version IS DISTINCT FROM %s
        """,
        (RULE_VERSION,)
    )

    require(
        other_version == 0,
        "기존 판정 정책이 다릅니다. "
        "기존 테이블을 확인하세요."
    )

    # 동일 버전의 판정 결과만 갱신한다.
    # 원본 키워드는 건드리지 않는다.

    conn.execute(
        f"""
        DELETE FROM {TABLE}
        WHERE rule_version = %s
        """,
        (RULE_VERSION,)
    )

    conn.execute(f"""
        INSERT INTO {TABLE}
        SELECT * FROM stage_decision
    """)

    conn.execute(f"""
        CREATE INDEX IF NOT EXISTS
            idx_book_keyword_decision_content_v1

        ON {TABLE}(content_id);


        CREATE INDEX IF NOT EXISTS
            idx_book_keyword_decision_pass_v1

        ON {TABLE}(
            keyword_normalized,
            content_id
        )

        WHERE decision = 'PASS';


        ANALYZE {TABLE};
    """)

    require(
        scalar(
            conn,
            f"SELECT COUNT(*) FROM {TABLE}"
        ) == output_count,
        "최종 판정 수 불일치"
    )

    print("판정 테이블 적재: PASS")


# =====================================================
# 7. 결과 출력
# =====================================================

def report(conn):

    print("\n=== 판정별 결과 ===")

    rows = conn.execute(f"""
        SELECT
            decision,
            COUNT(*),
            COUNT(DISTINCT keyword_id),
            COUNT(DISTINCT content_id),
            COUNT(DISTINCT keyword_normalized)

        FROM {TABLE}

        GROUP BY decision

        ORDER BY COUNT(*) DESC
    """).fetchall()

    for row in rows:

        decision, editions, keywords, works, terms = row

        print(
            f"{decision:28}"
            f" ISBN근거={editions:,}"
            f" 작품키워드={keywords:,}"
            f" 작품={works:,}"
            f" 고유단어={terms:,}"
        )

    print("\n=== 작품 단위 키워드 보존 ===")

    row = conn.execute(f"""
        WITH retained AS (

            SELECT
                keyword_id,
                content_id,
                bool_or(
                    decision = 'PASS'
                ) AS passed

            FROM {TABLE}

            GROUP BY
                keyword_id,
                content_id

        )

        SELECT
            COUNT(*),

            COUNT(*) FILTER (
                WHERE passed
            ),

            COUNT(*) FILTER (
                WHERE NOT passed
            ),

            COUNT(DISTINCT content_id) FILTER (
                WHERE passed
            )

        FROM retained
    """).fetchone()

    for label, count in zip(
        (
            "전체 원본 키워드",
            "정제 통과 키워드",
            "보류 키워드",
            "정제 통과 도서"
        ),
        row
    ):
        print(f"{label}: {count:,}")

    print("\n=== 기존 사전 매핑 가능 현황 ===")

    rows = conn.execute(f"""
        WITH retained AS (

            SELECT DISTINCT
                content_id,
                keyword_normalized

            FROM {TABLE}

            WHERE decision = 'PASS'

        ),

        mapped AS (

            SELECT DISTINCT
                k.content_id,
                k.keyword_normalized,
                tc.concept_id

            FROM retained k

            JOIN dictionary_v2.term t
                ON t.normalized_term
                    = k.keyword_normalized

            JOIN dictionary_v2.term_concept tc
                USING (term_id)

        )

        SELECT
            r.search_role,
            COUNT(*),
            COUNT(DISTINCT m.content_id),
            COUNT(DISTINCT m.concept_id)

        FROM mapped m

        JOIN dictionary_v2.concept_role_v3 r
            USING (concept_id)

        GROUP BY r.search_role

        ORDER BY COUNT(*) DESC
    """).fetchall()

    for role, count, works, concepts in rows:

        print(
            f"{role:10}"
            f" 매핑후보={count:,}"
            f" 작품={works:,}"
            f" 개념={concepts:,}"
        )

    print("\n=== 주요 도서 판정 사례 ===")

    rows = conn.execute(f"""
        WITH grouped AS (

            SELECT
                d.content_id,
                c.title,
                d.keyword_normalized,

                max(d.source_weight)
                    AS weight,

                max(d.source_weight) FILTER (
                    WHERE d.decision = 'PASS'
                ) AS retained_weight,

                string_agg(
                    DISTINCT d.decision,
                    ', '
                    ORDER BY d.decision
                ) AS decisions

            FROM {TABLE} d

            JOIN public.content c
                USING (content_id)

            WHERE d.content_id IN (
                85992,
                87648,
                86451,
                87457,
                112619,
                112181,
                95588,
                86705,
                91359
            )

            GROUP BY
                d.content_id,
                c.title,
                d.keyword_normalized

        ),

        ranked AS (

            SELECT
                *,

                row_number() OVER (

                    PARTITION BY content_id

                    ORDER BY
                        weight DESC NULLS LAST,
                        keyword_normalized

                ) AS rank

            FROM grouped

        )

        SELECT
            content_id,
            title,
            rank,
            keyword_normalized,
            weight,
            retained_weight,
            decisions

        FROM ranked

        WHERE rank <= 15

        ORDER BY content_id, rank
    """).fetchall()

    previous = None

    for (
        content_id,
        title,
        rank,
        word,
        weight,
        retained_weight,
        decision
    ) in rows:

        if previous != content_id:

            print(f"\n[{content_id}] {title}")
            previous = content_id

        print(
            f"{rank:2}. {word:20}"
            f" weight={str(weight):5}"
            f" {decision}"
        )

    print("\n=== 보류 후 상위 빈도 키워드 50개 ===")

    rows = conn.execute(f"""
        SELECT
            keyword_normalized,

            COUNT(DISTINCT content_id)
                AS works

        FROM {TABLE}

        WHERE decision = 'PASS'

        GROUP BY keyword_normalized

        ORDER BY works DESC, keyword_normalized

        LIMIT 50
    """).fetchall()

    for word, count in rows:
        print(f"{word:20} {count:,}")


# =====================================================
# 8. 실행
# =====================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--commit",
        action="store_true"
    )

    parser.add_argument(
        "--full",
        action="store_true",
        help="전체 기존 판정 재적재 명시적 허용"
    )

    args = parser.parse_args()

    if args.commit and not args.full:
        parser.error(
            "전체 재적재는 --full --commit 필요. "
            "일반 증분은 08_1_1 스크립트를 사용하세요."
        )

    load_dotenv(ROOT / ".env")

    dsn = os.getenv("DATABASE_URL")

    require(dsn, "DATABASE_URL 누락")

    with psycopg.connect(dsn) as conn:

        conn.execute("""
            SET TRANSACTION ISOLATION LEVEL
                REPEATABLE READ
        """)

        conn.execute("""
            SET LOCAL lock_timeout = '5s'
        """)

        require(
            scalar(
                conn,
                "SELECT current_database()"
            ) == "content_exploration",
            "대상 DB 오류"
        )

        require(
            scalar(conn, """
                SELECT pg_try_advisory_xact_lock(
                    hashtext(
                        'book_ingestion.v1'
                    )::bigint
                )
            """),
            "다른 도서 적재 작업 실행 중"
        )

        print("정제 정책:", RULE_VERSION)

        works, editions = build_metadata(conn)

        stage_metadata(conn, works, editions)

        stage_keywords(conn)

        save_decisions(conn)

        report(conn)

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
