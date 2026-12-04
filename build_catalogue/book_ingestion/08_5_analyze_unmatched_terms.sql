BEGIN;


-- =====================================================
-- 1. 미매핑 키워드 입력
-- =====================================================

CREATE TEMP TABLE stage_unmatched AS

SELECT
    keyword_id,
    content_id,
    keyword_normalized,
    source_weight,
    isbn_count,
    source_isbns

FROM dictionary_v2.book_unmatched_term_v1

WHERE status = 'UNMATCHED'

  AND rule_version = 'book-concept-selection-v1';


CREATE INDEX ON stage_unmatched(
    keyword_normalized
);

CREATE INDEX ON stage_unmatched(
    content_id
);

ANALYZE stage_unmatched;


-- =====================================================
-- 2. 키워드 단위 통계
-- =====================================================

CREATE TEMP TABLE stage_terms AS

SELECT

    keyword_normalized,

    COUNT(*) AS links,

    COUNT(DISTINCT content_id)
        AS document_frequency,

    MAX(source_weight)
        AS max_weight,

    AVG(source_weight)
        AS avg_weight,

    CHAR_LENGTH(keyword_normalized)
        AS term_length,

    REGEXP_REPLACE(

        LOWER(
            NORMALIZE(
                keyword_normalized,
                NFKC
            )
        ),

        '[[:space:]]+',
        '',
        'g'

    ) AS compact_key

FROM stage_unmatched

GROUP BY keyword_normalized;


ALTER TABLE stage_terms

ADD PRIMARY KEY (
    keyword_normalized
);

CREATE INDEX ON stage_terms(compact_key);

ANALYZE stage_terms;


-- =====================================================
-- 3. 입력 검증
-- =====================================================

DO $$
BEGIN

    IF (
        SELECT COUNT(*)
        FROM stage_unmatched
    ) <> 510684 THEN

        RAISE EXCEPTION
            '미매핑 키워드 관계 수 불일치';

    END IF;


    IF (
        SELECT COUNT(*)
        FROM stage_terms
    ) <> 128086 THEN

        RAISE EXCEPTION
            '고유 미매핑 키워드 수 불일치';

    END IF;


    RAISE NOTICE
        '미매핑 키워드 스냅샷: PASS';

END $$;


\echo '=== 1. 전체 분석 대상 ==='

SELECT

    COUNT(*) AS unique_terms,

    SUM(links) AS total_links,

    COUNT(*) FILTER (
        WHERE document_frequency = 1
    ) AS singleton_terms,

    COUNT(*) FILTER (
        WHERE document_frequency >= 2
    ) AS repeated_terms,

    COUNT(*) FILTER (
        WHERE document_frequency >= 963
    ) AS broad_terms,

    MAX(document_frequency) AS max_df,

    MAX(max_weight) AS highest_weight

FROM stage_terms;


-- =====================================================
-- 4. DF 분포
-- =====================================================

\echo '=== 2. DF 구간별 분포 ==='

WITH grouped AS (

    SELECT

        CASE

            WHEN document_frequency = 1
                THEN 1

            WHEN document_frequency = 2
                THEN 2

            WHEN document_frequency <= 5
                THEN 3

            WHEN document_frequency <= 10
                THEN 4

            WHEN document_frequency <= 20
                THEN 5

            WHEN document_frequency <= 50
                THEN 6

            WHEN document_frequency <= 100
                THEN 7

            WHEN document_frequency <= 500
                THEN 8

            WHEN document_frequency < 963
                THEN 9

            ELSE 10

        END AS bucket,

        links

    FROM stage_terms

)

SELECT

    CASE bucket

        WHEN 1 THEN '1'
        WHEN 2 THEN '2'
        WHEN 3 THEN '3-5'
        WHEN 4 THEN '6-10'
        WHEN 5 THEN '11-20'
        WHEN 6 THEN '21-50'
        WHEN 7 THEN '51-100'
        WHEN 8 THEN '101-500'
        WHEN 9 THEN '501-962'
        WHEN 10 THEN '963+'

    END AS df_range,

    COUNT(*) AS terms,

    SUM(links) AS links,

    ROUND(
        COUNT(*)::numeric
            / 128086 * 100,
        2
    ) AS term_percent

FROM grouped

GROUP BY bucket

ORDER BY bucket;


-- =====================================================
-- 5. 가중치 분포
-- =====================================================

\echo '=== 3. 키워드 출현 가중치 분포 ==='

SELECT

    MIN(source_weight) AS min_weight,

    PERCENTILE_CONT(0.25)
        WITHIN GROUP (
            ORDER BY source_weight
        ) AS p25,

    PERCENTILE_CONT(0.50)
        WITHIN GROUP (
            ORDER BY source_weight
        ) AS median,

    PERCENTILE_CONT(0.75)
        WITHIN GROUP (
            ORDER BY source_weight
        ) AS p75,

    PERCENTILE_CONT(0.90)
        WITHIN GROUP (
            ORDER BY source_weight
        ) AS p90,

    PERCENTILE_CONT(0.95)
        WITHIN GROUP (
            ORDER BY source_weight
        ) AS p95,

    PERCENTILE_CONT(0.99)
        WITHIN GROUP (
            ORDER BY source_weight
        ) AS p99,

    MAX(source_weight) AS max_weight

FROM stage_unmatched;


\echo '=== 4. DF별 최대 가중치 분포 ==='

WITH grouped AS (

    SELECT

        CASE

            WHEN document_frequency = 1
                THEN '01_SINGLETON'

            WHEN document_frequency <= 5
                THEN '02_DF_2_5'

            WHEN document_frequency <= 20
                THEN '03_DF_6_20'

            WHEN document_frequency <= 100
                THEN '04_DF_21_100'

            ELSE '05_DF_101_PLUS'

        END AS df_group,

        max_weight

    FROM stage_terms

)

SELECT

    df_group,

    COUNT(*) AS terms,

    ROUND(
        AVG(max_weight),
        2
    ) AS avg_max_weight,

    PERCENTILE_CONT(0.50)
        WITHIN GROUP (
            ORDER BY max_weight
        ) AS median,

    PERCENTILE_CONT(0.90)
        WITHIN GROUP (
            ORDER BY max_weight
        ) AS p90,

    MAX(max_weight)
        AS max_weight

FROM grouped

GROUP BY df_group

ORDER BY df_group;


-- =====================================================
-- 6. 표현 유형 분석
--
-- 아직 제외하지 않고 특징만 표시한다.
-- =====================================================

CREATE TEMP TABLE stage_term_profile AS

SELECT

    t.*,

    CASE

        WHEN keyword_normalized ~
            '^[0-9[:space:][:punct:]]+$'

            THEN 'NUMERIC_SYMBOL'

        WHEN keyword_normalized ~ '[가-힣]'

             AND keyword_normalized ~ '[a-zA-Z]'

            THEN 'KO_EN_MIXED'

        WHEN keyword_normalized ~ '[가-힣]'

            THEN 'KOREAN'

        WHEN keyword_normalized ~
            '^[a-zA-Z0-9[:space:][:punct:]]+$'

             AND keyword_normalized ~ '[a-zA-Z]'

            THEN 'LATIN'

        ELSE 'OTHER'

    END AS language_group,

    CASE

        WHEN term_length = 1
            THEN '01_ONE_CHAR'

        WHEN term_length = 2
            THEN '02_TWO_CHAR'

        WHEN term_length <= 4
            THEN '03_LEN_3_4'

        WHEN term_length <= 8
            THEN '04_LEN_5_8'

        WHEN term_length <= 15
            THEN '05_LEN_9_15'

        ELSE '06_LEN_16_PLUS'

    END AS length_group,

    (

        compact_key ~
            '^[0-9]+(장|절|부|편|권|쪽|페이지)$'

        OR compact_key ~
            '^(제)?[0-9]+(장|절|부|편|권)$'

        OR compact_key ~
            '^(part|chapter|section|volume|vol)[0-9]*$'

        OR compact_key ~
            '^p[.]?[0-9]+$'

    ) AS structural_pattern,

    (

        compact_key ~
            '^[0-9]{3,4}년(대)?$'

    ) AS year_pattern,

    (

        keyword_normalized IN (

            '출판사',
            '수상',
            '문학상',
            '노벨문학상',
            '번역가',
            '번역',
            '집필',
            '마감',
            '박사',
            '진학',
            '이름'

        )

    ) AS known_book_meta

FROM stage_terms t;


ANALYZE stage_term_profile;


\echo '=== 5. 언어별 키워드 분포 ==='

SELECT

    language_group,

    COUNT(*) AS terms,

    SUM(links) AS links

FROM stage_term_profile

GROUP BY language_group

ORDER BY terms DESC;


\echo '=== 6. 단어 길이별 분포 ==='

SELECT

    length_group,

    COUNT(*) AS terms,

    SUM(links) AS links

FROM stage_term_profile

GROUP BY length_group

ORDER BY length_group;


\echo '=== 7. 정제 위험 패턴 ==='

SELECT

    COUNT(*) FILTER (
        WHERE structural_pattern
    ) AS structural_terms,

    SUM(links) FILTER (
        WHERE structural_pattern
    ) AS structural_links,

    COUNT(*) FILTER (
        WHERE year_pattern
    ) AS year_terms,

    SUM(links) FILTER (
        WHERE year_pattern
    ) AS year_links,

    COUNT(*) FILTER (
        WHERE known_book_meta
    ) AS known_meta_terms

FROM stage_term_profile;


\echo '=== 구조적 잡음 후보 상위 30개 ==='

SELECT

    keyword_normalized,

    document_frequency AS df,

    max_weight

FROM stage_term_profile

WHERE structural_pattern

ORDER BY

    document_frequency DESC,

    keyword_normalized

LIMIT 30;


-- =====================================================
-- 7. 기존 사전의 표기 차이 확인
--
-- NFKC + 소문자 + 공백 제거 비교
-- 동일 개념 확정이 아닌 후보 검색이다.
-- =====================================================

CREATE TEMP TABLE stage_existing_compact AS

SELECT DISTINCT

    t.term_id,

    t.normalized_term,

    tc.concept_id,

    c.concept_label,

    r.search_role,

    REGEXP_REPLACE(

        LOWER(
            NORMALIZE(
                t.normalized_term,
                NFKC
            )
        ),

        '[[:space:]]+',
        '',
        'g'

    ) AS compact_key

FROM dictionary_v2.term t

JOIN dictionary_v2.term_concept tc
    USING (term_id)

JOIN dictionary_v2.concept c
    USING (concept_id)

JOIN dictionary_v2.concept_role_v3 r
    USING (concept_id)

WHERE tc.mapping_method = 'SEED_1TO1'

  AND tc.mapping_status = 'PROVISIONAL'

  AND c.concept_status = 'SEED';


CREATE INDEX ON stage_existing_compact(
    compact_key
);

ANALYZE stage_existing_compact;


CREATE TEMP TABLE stage_normalized_match AS

SELECT DISTINCT

    u.keyword_normalized,

    u.document_frequency,

    e.normalized_term,

    e.term_id,

    e.concept_id,

    e.concept_label,

    e.search_role

FROM stage_term_profile u

JOIN stage_existing_compact e

    ON e.compact_key = u.compact_key

WHERE u.compact_key <> ''

  AND u.keyword_normalized <>
      e.normalized_term;


\echo '=== 8. 기존 사전 정규화 매핑 후보 ==='

WITH counts AS (

    SELECT

        keyword_normalized,

        COUNT(DISTINCT concept_id)
            AS concepts,

        MAX(document_frequency) AS df

    FROM stage_normalized_match

    GROUP BY keyword_normalized

)

SELECT

    COUNT(*) AS candidate_terms,

    COUNT(*) FILTER (
        WHERE concepts = 1
    ) AS unique_match_terms,

    COUNT(*) FILTER (
        WHERE concepts > 1
    ) AS ambiguous_terms,

    SUM(df) FILTER (
        WHERE concepts = 1
    ) AS unique_match_links

FROM counts;


\echo '=== 정규화 매핑 사례 상위 40개 ==='

SELECT

    keyword_normalized,

    normalized_term,

    concept_label,

    search_role,

    document_frequency AS df

FROM stage_normalized_match

ORDER BY

    document_frequency DESC,

    keyword_normalized,

    concept_id

LIMIT 40;


-- =====================================================
-- 8. 빈도별 미매핑 키워드 확인
-- =====================================================

\echo '=== 9. 미매핑 DF 상위 50개 ==='

SELECT

    keyword_normalized,

    document_frequency AS df,

    max_weight,

    ROUND(avg_weight, 2)
        AS avg_weight

FROM stage_terms

ORDER BY

    document_frequency DESC,

    keyword_normalized

LIMIT 50;


\echo '=== 10. DF 1 키워드 중 고가중치 상위 40개 ==='

SELECT

    keyword_normalized,

    document_frequency AS df,

    max_weight

FROM stage_term_profile

WHERE document_frequency = 1

  AND NOT structural_pattern

ORDER BY

    max_weight DESC NULLS LAST,

    keyword_normalized

LIMIT 40;


\echo '=== 11. DF 2-10 키워드 중 고가중치 상위 40개 ==='

SELECT

    keyword_normalized,

    document_frequency AS df,

    max_weight,

    ROUND(avg_weight, 2)
        AS avg_weight

FROM stage_term_profile

WHERE document_frequency BETWEEN 2 AND 10

  AND NOT structural_pattern

ORDER BY

    max_weight DESC NULLS LAST,

    keyword_normalized

LIMIT 40;


-- =====================================================
-- 9. 빈도별 고정 표본
--
-- 상위 가중치만 보면 분포가 편향되므로
-- 재현 가능한 표본도 함께 확인한다.
-- =====================================================

\echo '=== 12. DF 그룹별 고정 표본 ==='

WITH grouped AS (

    SELECT

        keyword_normalized,

        document_frequency,

        max_weight,

        CASE

            WHEN document_frequency = 1
                THEN '01_SINGLETON'

            WHEN document_frequency <= 5
                THEN '02_DF_2_5'

            WHEN document_frequency <= 20
                THEN '03_DF_6_20'

            WHEN document_frequency <= 100
                THEN '04_DF_21_100'

            ELSE '05_DF_101_PLUS'

        END AS df_group

    FROM stage_terms

),

ranked AS (

    SELECT

        *,

        ROW_NUMBER() OVER (

            PARTITION BY df_group

            ORDER BY MD5(
                keyword_normalized
                || ':20261128'
            ),

            keyword_normalized

        ) AS sample_rank

    FROM grouped

)

SELECT

    df_group,

    keyword_normalized,

    document_frequency AS df,

    max_weight

FROM ranked

WHERE sample_rank <= 15

ORDER BY

    df_group,

    sample_rank;


-- =====================================================
-- 10. KDC 분야별 분포
--
-- 대표 판본의 KDC 대분류를 이용한다.
-- =====================================================

CREATE TEMP TABLE stage_book_kdc AS

SELECT

    b.content_id,

    CASE

        WHEN (
            s.metadata->>'kdc_code'
        ) ~ '^[0-9]{3}'

        THEN LEFT(
            s.metadata->>'kdc_code',
            1
        )

        ELSE 'UNKNOWN'

    END AS kdc_group

FROM public.book_edition b

JOIN public.content c
    USING (content_id)

LEFT JOIN book_ingestion.edition_state s
    USING (book_edition_id)

WHERE b.is_representative

  AND c.content_type = 'book'

  AND c.merge_status = 'ACTIVE';


ALTER TABLE stage_book_kdc

ADD PRIMARY KEY (
    content_id
);


\echo '=== 13. KDC 대분류별 미매핑 현황 ==='

SELECT

    COALESCE(
        k.kdc_group,
        'UNKNOWN'
    ) AS kdc_group,

    COUNT(DISTINCT u.content_id)
        AS works,

    COUNT(*) AS links,

    COUNT(DISTINCT u.keyword_normalized)
        AS unique_terms

FROM stage_unmatched u

LEFT JOIN stage_book_kdc k
    USING (content_id)

GROUP BY 1

ORDER BY 1;


-- =====================================================
-- 11. 분야별 상위 미매핑 키워드
-- =====================================================

\echo '=== 14. KDC 분야별 고가중치 미매핑 키워드 ==='

WITH grouped AS (

    SELECT

        k.kdc_group,

        u.keyword_normalized,

        COUNT(DISTINCT u.content_id)
            AS works,

        MAX(u.source_weight)
            AS max_weight

    FROM stage_unmatched u

    JOIN stage_book_kdc k
        USING (content_id)

    JOIN stage_term_profile p

        ON p.keyword_normalized =
            u.keyword_normalized

    WHERE k.kdc_group <> 'UNKNOWN'

      AND NOT p.structural_pattern

      AND NOT p.known_book_meta

      AND p.document_frequency < 963

    GROUP BY

        k.kdc_group,

        u.keyword_normalized

),

ranked AS (

    SELECT

        *,

        ROW_NUMBER() OVER (

            PARTITION BY kdc_group

            ORDER BY

                max_weight DESC NULLS LAST,

                works DESC,

                keyword_normalized

        ) AS rank

    FROM grouped

)

SELECT

    kdc_group,

    keyword_normalized,

    works,

    max_weight

FROM ranked

WHERE rank <= 10

ORDER BY

    kdc_group,

    rank;


-- =====================================================
-- 12. 대표 도서별 미매핑 키워드
-- =====================================================

\echo '=== 15. 대표 도서 미매핑 키워드 상위 20개 ==='

WITH ranked AS (

    SELECT

        u.content_id,

        c.title,

        u.keyword_normalized,

        u.source_weight,

        t.document_frequency,

        u.isbn_count,

        ROW_NUMBER() OVER (

            PARTITION BY u.content_id

            ORDER BY

                u.source_weight DESC NULLS LAST,

                u.isbn_count DESC,

                u.keyword_normalized

        ) AS rank

    FROM stage_unmatched u

    JOIN public.content c
        USING (content_id)

    JOIN stage_terms t

        ON t.keyword_normalized =
            u.keyword_normalized

    WHERE u.content_id IN (

        85992,
        87648,
        86451,
        86705,
        112181,
        112619,
        95588,
        87797,
        91938,
        100552

    )

)

SELECT

    content_id,

    title,

    STRING_AGG(

        keyword_normalized

        || ' [w='

        || COALESCE(
            source_weight::text,
            'NULL'
        )

        || ',df='

        || document_frequency::text

        || ']',

        ', '

        ORDER BY rank

    ) AS unmatched_keywords

FROM ranked

WHERE rank <= 20

GROUP BY

    content_id,

    title

ORDER BY title, content_id;


-- =====================================================
-- 13. 주요 신규 개념 후보 확인
-- =====================================================

\echo '=== 16. 주요 도서 특화 개념 ==='

SELECT

    keyword_normalized,

    document_frequency AS df,

    max_weight,

    ROUND(avg_weight, 2)
        AS avg_weight,

    language_group,

    structural_pattern,

    year_pattern

FROM stage_term_profile

WHERE keyword_normalized IN (

    '스토아',
    '스토아철학',
    '스토아 철학',
    '과학혁명',
    '과학 혁명',
    '농업혁명',
    '농업 혁명',
    '인지혁명',
    '인지 혁명',
    '공진화',
    '싱클레어',
    '에픽테토스'

)

ORDER BY keyword_normalized;


-- =====================================================
-- 14. 분석 종료
-- =====================================================

ROLLBACK;

\echo '[분석 완료 - 영구 DB 변경 없음]'
