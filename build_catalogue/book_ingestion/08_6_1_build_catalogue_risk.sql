\timing on

BEGIN ISOLATION LEVEL REPEATABLE READ;

SET LOCAL lock_timeout = '5s';


-- =====================================================
-- 1. 실행 환경 확인
-- =====================================================

DO $$
BEGIN
    IF current_database() <> 'content_exploration' THEN
        RAISE EXCEPTION '대상 DB 오류';
    END IF;

    IF NOT pg_try_advisory_xact_lock(
        hashtext('book_ingestion.v1')::bigint
    ) THEN
        RAISE EXCEPTION '다른 도서 작업 실행 중';
    END IF;
END $$;


-- =====================================================
-- 2. 공통 정규화 함수
--
-- NFKC, 소문자, 연속 공백 정리
-- 공백 전체 제거, 부분 문자열 비교는 하지 않는다.
-- =====================================================

CREATE FUNCTION pg_temp.risk_normalize(value text)
RETURNS text
LANGUAGE sql
IMMUTABLE
STRICT
AS $$
    SELECT NULLIF(
        BTRIM(
            REGEXP_REPLACE(
                LOWER(NORMALIZE(value, NFKC)),
                '[[:space:]]+',
                ' ',
                'g'
            )
        ),
        ''
    );
$$;


-- =====================================================
-- 3. 활성 도서 및 전체 판본 확보
-- =====================================================

CREATE TEMP TABLE stage_books AS
SELECT
    content_id,
    title
FROM public.content
WHERE content_type = 'book'
  AND merge_status = 'ACTIVE';

ALTER TABLE stage_books
ADD PRIMARY KEY (content_id);


CREATE TEMP TABLE stage_editions AS
SELECT
    b.book_edition_id,
    b.content_id,
    b.isbn13,
    b.contributors,
    b.publisher,
    s.metadata->>'title' AS edition_title
FROM public.book_edition b

JOIN stage_books c
    USING (content_id)

LEFT JOIN book_ingestion.edition_state s
    USING (book_edition_id);

ALTER TABLE stage_editions
ADD PRIMARY KEY (book_edition_id);


-- 기여자 JSON 구조 확인

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM stage_editions
        WHERE jsonb_typeof(contributors)
              IS DISTINCT FROM 'array'
    ) THEN
        RAISE EXCEPTION '기여자 JSON 구조 오류';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM stage_editions e

        CROSS JOIN LATERAL
            jsonb_array_elements(
                e.contributors
            ) AS p(item)

        WHERE jsonb_typeof(p.item) <> 'object'
           OR NULLIF(
               BTRIM(p.item->>'name'), ''
           ) IS NULL
    ) THEN
        RAISE EXCEPTION '기여자 이름 구조 오류';
    END IF;

    RAISE NOTICE '카탈로그 입력 검증: PASS';
END $$;


-- =====================================================
-- 4. 전체 카탈로그 비교 키 구축
--
-- 대표 작품 제목 + 판본 제목
-- 전체 기여자 이름
-- 전체 출판사명
--
-- 동일 작품에서 중복되는 표현은 한 번만 집계
-- =====================================================

CREATE TEMP TABLE stage_catalogue_keys AS

WITH raw_keys AS (

    SELECT
        content_id,
        'TITLE'::text AS kind,
        title AS raw_value
    FROM stage_books

    UNION ALL

    SELECT
        content_id,
        'TITLE'::text,
        edition_title
    FROM stage_editions

    UNION ALL

    SELECT
        e.content_id,
        'CONTRIBUTOR'::text,
        p.item->>'name'

    FROM stage_editions e

    CROSS JOIN LATERAL
        jsonb_array_elements(
            e.contributors
        ) AS p(item)

    UNION ALL

    SELECT
        content_id,
        'PUBLISHER'::text,
        publisher
    FROM stage_editions

),

normalized AS (

    SELECT
        content_id,
        kind,
        pg_temp.risk_normalize(
            raw_value
        ) AS match_key

    FROM raw_keys

)

SELECT DISTINCT
    content_id,
    kind,
    match_key

FROM normalized

WHERE match_key IS NOT NULL;


ALTER TABLE stage_catalogue_keys
ADD PRIMARY KEY (
    match_key,
    kind,
    content_id
);

ANALYZE stage_catalogue_keys;


-- =====================================================
-- 5. 전체 카탈로그의 표현별 작품 수
--
-- 예: 칸트라는 기여자 이름이
-- 몇 개의 서로 다른 작품에 등장하는가?
-- =====================================================

CREATE TEMP TABLE stage_global_counts AS

SELECT
    match_key,

    COUNT(*) FILTER (
        WHERE kind = 'TITLE'
    ) AS title_works,

    COUNT(*) FILTER (
        WHERE kind = 'CONTRIBUTOR'
    ) AS contributor_works,

    COUNT(*) FILTER (
        WHERE kind = 'PUBLISHER'
    ) AS publisher_works

FROM stage_catalogue_keys

GROUP BY match_key;


ALTER TABLE stage_global_counts
ADD PRIMARY KEY (match_key);

ANALYZE stage_global_counts;


-- =====================================================
-- 6. 자기 작품 내 메타데이터 일치 정보
-- =====================================================

CREATE TEMP TABLE stage_own_keys AS

SELECT
    content_id,
    match_key,

    BOOL_OR(
        kind = 'TITLE'
    ) AS own_title_match,

    BOOL_OR(
        kind = 'CONTRIBUTOR'
    ) AS own_contributor_match,

    BOOL_OR(
        kind = 'PUBLISHER'
    ) AS own_publisher_match

FROM stage_catalogue_keys

GROUP BY
    content_id,
    match_key;


ALTER TABLE stage_own_keys
ADD PRIMARY KEY (
    content_id,
    match_key
);

ANALYZE stage_own_keys;


-- =====================================================
-- 7. 전체 PASS 키워드 입력
--
-- 기존 매핑 여부와 관계없이 모두 분석
-- 동일 keyword_id의 판본 근거는 하나로 집계
-- =====================================================

CREATE TEMP TABLE stage_keywords AS

SELECT
    d.keyword_id,
    d.content_id,
    d.keyword_normalized,

    MAX(d.source_weight)
        AS source_weight,

    COUNT(DISTINCT d.isbn13)
        AS isbn_count,

    pg_temp.risk_normalize(
        d.keyword_normalized
    ) AS match_key

FROM dictionary_v2.book_keyword_decision_v1 d

JOIN stage_books c
    USING (content_id)

WHERE d.decision = 'PASS'

  AND d.rule_version = 'book-keyword-filter-v2'

GROUP BY
    d.keyword_id,
    d.content_id,
    d.keyword_normalized;


ALTER TABLE stage_keywords
ADD PRIMARY KEY (keyword_id);

CREATE INDEX ON stage_keywords(match_key);

ANALYZE stage_keywords;


DO $$
BEGIN
    IF (
        SELECT COUNT(*)
        FROM stage_keywords
    ) <> (
        SELECT COUNT(DISTINCT keyword_id)
        FROM dictionary_v2.book_keyword_decision_v1
        WHERE decision = 'PASS'
          AND rule_version = 'book-keyword-filter-v2'
    ) THEN
        RAISE EXCEPTION 'PASS 키워드 입력 누락';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM stage_keywords
        WHERE match_key IS NULL
           OR isbn_count < 1
    ) THEN
        RAISE EXCEPTION '키워드 근거 오류';
    END IF;

    RAISE NOTICE '전체 키워드 입력 검증: PASS';
END $$;


-- =====================================================
-- 8. 작품-키워드별 위험 근거 계산
--
-- 키워드 × 전체 도서를 직접 비교하지 않고
-- 미리 집계한 키 테이블과 JOIN
-- =====================================================

CREATE TEMP TABLE stage_risk AS

WITH matched AS (

    SELECT
        k.keyword_id,
        k.content_id,
        k.keyword_normalized,
        k.match_key,
        k.source_weight,
        k.isbn_count,

        COALESCE(
            o.own_title_match, false
        ) AS own_title_match,

        COALESCE(
            o.own_contributor_match, false
        ) AS own_contributor_match,

        COALESCE(
            o.own_publisher_match, false
        ) AS own_publisher_match,

        COALESCE(
            g.title_works, 0
        ) AS title_works,

        COALESCE(
            g.contributor_works, 0
        ) AS contributor_works,

        COALESCE(
            g.publisher_works, 0
        ) AS publisher_works

    FROM stage_keywords k

    LEFT JOIN stage_global_counts g
        USING (match_key)

    LEFT JOIN stage_own_keys o

        ON o.content_id = k.content_id
       AND o.match_key = k.match_key

)

SELECT
    *,

    title_works
        - own_title_match::integer
        AS other_title_works,

    contributor_works
        - own_contributor_match::integer
        AS other_contributor_works,

    publisher_works
        - own_publisher_match::integer
        AS other_publisher_works,

    (
        title_works > 0
        OR contributor_works > 0
        OR publisher_works > 0
    ) AS has_catalogue_risk,

    'data4library'::text AS source,

    'book-catalogue-risk-v1'::text
        AS rule_version

FROM matched;


ALTER TABLE stage_risk
ADD PRIMARY KEY (keyword_id);

ANALYZE stage_risk;


-- =====================================================
-- 9. 위험 근거 검증
-- =====================================================

DO $$
BEGIN
    IF (
        SELECT COUNT(*)
        FROM stage_risk
    ) <> (
        SELECT COUNT(*)
        FROM stage_keywords
    ) THEN
        RAISE EXCEPTION '위험 분석 결과 누락';
    END IF;

    IF EXISTS (

        SELECT 1
        FROM stage_risk

        WHERE other_title_works < 0

           OR other_contributor_works < 0

           OR other_publisher_works < 0

    ) THEN
        RAISE EXCEPTION '위험 근거 집계 오류';
    END IF;

    RAISE NOTICE '전체 위험 분석 검증: PASS';
    RAISE NOTICE '작품-키워드 중복: 0 | PASS';
END $$;


-- =====================================================
-- 10. 위험 근거 테이블 저장
--
-- 기존 개념 및 탐색 관계는 변경하지 않는다.
-- 동일 정책 재실행 시 결과를 교체한다.
-- =====================================================

CREATE TABLE IF NOT EXISTS
    dictionary_v2.book_keyword_catalogue_risk_v1 (
        LIKE stage_risk INCLUDING ALL
    );


DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM dictionary_v2.book_keyword_catalogue_risk_v1
        WHERE rule_version IS DISTINCT FROM
            'book-catalogue-risk-v1'
    ) THEN
        RAISE EXCEPTION '기존 위험 분석 정책 불일치';
    END IF;
END $$;


DELETE FROM
    dictionary_v2.book_keyword_catalogue_risk_v1

WHERE rule_version = 'book-catalogue-risk-v1';


INSERT INTO
    dictionary_v2.book_keyword_catalogue_risk_v1

SELECT *
FROM stage_risk;


CREATE INDEX IF NOT EXISTS
    idx_book_keyword_catalogue_risk_content_v1

ON dictionary_v2.book_keyword_catalogue_risk_v1 (
    content_id
);


CREATE INDEX IF NOT EXISTS
    idx_book_keyword_catalogue_risk_term_v1

ON dictionary_v2.book_keyword_catalogue_risk_v1 (
    keyword_normalized
);


ANALYZE
    dictionary_v2.book_keyword_catalogue_risk_v1;


DO $$
BEGIN
    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.book_keyword_catalogue_risk_v1
    ) <> (
        SELECT COUNT(*)
        FROM stage_keywords
    ) THEN
        RAISE EXCEPTION '위험 근거 적재 수 불일치';
    END IF;

    RAISE NOTICE '위험 근거 테이블 적재: PASS';
END $$;


-- =====================================================
-- 11. 전체 카탈로그 입력 규모
-- =====================================================

\echo '=== 전체 카탈로그 입력 규모 ==='

SELECT
    (SELECT COUNT(*) FROM stage_books)
        AS active_books,

    (SELECT COUNT(*) FROM stage_editions)
        AS editions,

    (SELECT COUNT(*) FROM stage_keywords)
        AS keyword_links,

    (
        SELECT COUNT(DISTINCT keyword_normalized)
        FROM stage_keywords
    ) AS unique_keywords;


\echo '=== 카탈로그 비교 키 규모 ==='

SELECT
    kind,

    COUNT(*) AS work_key_links,

    COUNT(DISTINCT match_key)
        AS unique_keys,

    COUNT(DISTINCT content_id)
        AS works

FROM stage_catalogue_keys

GROUP BY kind

ORDER BY kind;


-- =====================================================
-- 12. 전체 위험 신호 통계
-- =====================================================

\echo '=== 전체 위험 신호 통계 ==='

SELECT
    COUNT(*) AS total_links,

    COUNT(*) FILTER (
        WHERE has_catalogue_risk
    ) AS risk_links,

    COUNT(*) FILTER (
        WHERE NOT has_catalogue_risk
    ) AS no_risk_links,

    COUNT(*) FILTER (
        WHERE own_title_match
    ) AS own_title_links,

    COUNT(*) FILTER (
        WHERE other_title_works > 0
    ) AS other_title_links,

    COUNT(*) FILTER (
        WHERE own_contributor_match
    ) AS own_contributor_links,

    COUNT(*) FILTER (
        WHERE other_contributor_works > 0
    ) AS other_contributor_links,

    COUNT(*) FILTER (
        WHERE own_publisher_match
    ) AS own_publisher_links,

    COUNT(*) FILTER (
        WHERE other_publisher_works > 0
    ) AS other_publisher_links

FROM stage_risk;


-- =====================================================
-- 13. 기존 매핑 / 미매핑 위험 비교
-- =====================================================

\echo '=== 기존 매핑 여부별 위험 신호 ==='

SELECT

    CASE
        WHEN u.keyword_id IS NOT NULL
            THEN 'UNMATCHED'
        ELSE 'OTHER_PASS'
    END AS mapping_group,

    COUNT(*) AS total_links,

    COUNT(*) FILTER (
        WHERE r.has_catalogue_risk
    ) AS risk_links,

    COUNT(*) FILTER (
        WHERE r.other_title_works > 0
    ) AS other_title_links,

    COUNT(*) FILTER (
        WHERE r.other_contributor_works > 0
    ) AS other_contributor_links,

    COUNT(*) FILTER (
        WHERE r.other_publisher_works > 0
    ) AS other_publisher_links

FROM stage_risk r

LEFT JOIN
    dictionary_v2.book_unmatched_term_v1 u

    ON u.keyword_id = r.keyword_id

   AND u.status = 'UNMATCHED'

   AND u.rule_version =
       'book-concept-selection-v1'

GROUP BY 1

ORDER BY 1;


-- =====================================================
-- 14. 위험 키워드 상위 사례
-- =====================================================

\echo '=== 다른 도서 제목 일치 상위 30개 ==='

SELECT
    keyword_normalized,

    COUNT(*) AS links,

    MAX(other_title_works)
        AS matching_title_works

FROM stage_risk

WHERE other_title_works > 0

GROUP BY keyword_normalized

ORDER BY links DESC, keyword_normalized

LIMIT 30;


\echo '=== 다른 기여자 이름 일치 상위 30개 ==='

SELECT
    keyword_normalized,

    COUNT(*) AS links,

    MAX(other_contributor_works)
        AS matching_contributor_works

FROM stage_risk

WHERE other_contributor_works > 0

GROUP BY keyword_normalized

ORDER BY links DESC, keyword_normalized

LIMIT 30;


-- =====================================================
-- 15. 대표 도서 확인
--
-- 아래 ID들은 출력 확인용일 뿐이며
-- 실제 처리 대상 제한에는 사용되지 않는다.
-- =====================================================

\echo '=== 대표 도서 위험 키워드 ==='

SELECT
    r.content_id,
    c.title,
    r.keyword_normalized,
    r.source_weight,

    r.own_title_match,
    r.other_title_works,

    r.own_contributor_match,
    r.other_contributor_works,

    r.own_publisher_match,
    r.other_publisher_works

FROM stage_risk r

JOIN stage_books c
    USING (content_id)

WHERE r.content_id IN (
    85992,
    112181,
    112619,
    86451,
    100552,
    87797,
    86705
)

AND r.has_catalogue_risk

ORDER BY
    r.content_id,
    r.source_weight DESC NULLS LAST,
    r.keyword_normalized;


-- =====================================================
-- 16. 종료
-- =====================================================

\if :apply

COMMIT;

\echo '[COMMIT 완료]'

\else

ROLLBACK;

\echo '[DRY RUN 완료 - 전체 ROLLBACK]'

\endif