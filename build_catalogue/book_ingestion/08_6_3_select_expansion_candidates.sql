\timing on

BEGIN ISOLATION LEVEL REPEATABLE READ;

SET LOCAL lock_timeout = '5s';


-- =====================================================
-- 1. 실행 환경 검증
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

    IF to_regclass(
        'dictionary_v2.book_keyword_catalogue_risk_v1'
    ) IS NULL THEN
        RAISE EXCEPTION '08_6_1 COMMIT 필요';
    END IF;

    IF to_regclass(
        'dictionary_v2.book_keyword_contributor_repeat_v1'
    ) IS NULL THEN
        RAISE EXCEPTION '08_6_2 COMMIT 필요';
    END IF;
END $$;


-- =====================================================
-- 2. 판정 정책
--
-- 향후 정책을 변경할 경우 이 부분과
-- rule_version을 함께 관리한다.
-- =====================================================

CREATE TEMP TABLE stage_policy AS
SELECT
    0.50::numeric AS author_threshold,
    0.20::numeric AS translator_threshold,
    2::integer AS min_repeat_titles,
    0.05::numeric AS broad_threshold,
    3::integer AS priority_min_df,
    'book-expansion-decision-v1'::text
        AS rule_version;


-- =====================================================
-- 3. 카탈로그 위험 특징 확보
-- =====================================================

CREATE TEMP TABLE stage_input AS

SELECT
    r.*,

    (
        u.keyword_id IS NOT NULL
    ) AS is_unmatched,

    REGEXP_REPLACE(
        r.match_key,
        '[[:space:]]+',
        '',
        'g'
    ) COLLATE "C" AS compact_key

FROM dictionary_v2.book_keyword_catalogue_risk_v1 r

LEFT JOIN dictionary_v2.book_unmatched_term_v1 u

    ON u.keyword_id = r.keyword_id

   AND u.status = 'UNMATCHED'

   AND u.rule_version =
       'book-concept-selection-v1'

WHERE r.rule_version =
      'book-catalogue-risk-v1';


ALTER TABLE stage_input
ADD PRIMARY KEY (keyword_id);

ANALYZE stage_input;


DO $$
BEGIN

    IF (
        SELECT COUNT(*)
        FROM stage_input
    ) <> (

        SELECT COUNT(DISTINCT keyword_id)

        FROM dictionary_v2.book_keyword_decision_v1

        WHERE decision = 'PASS'

          AND rule_version =
              'book-keyword-filter-v2'

    ) THEN
        RAISE EXCEPTION '전체 PASS 입력 불일치';
    END IF;


    IF (
        SELECT COUNT(*)
        FROM stage_input
        WHERE is_unmatched
    ) <> (

        SELECT COUNT(*)

        FROM dictionary_v2.book_unmatched_term_v1

        WHERE status = 'UNMATCHED'

          AND rule_version =
              'book-concept-selection-v1'

    ) THEN
        RAISE EXCEPTION '미매핑 입력 불일치';
    END IF;


    IF EXISTS (

        SELECT 1

        FROM
            dictionary_v2.book_keyword_contributor_repeat_v1 r

        LEFT JOIN stage_input i
            USING (keyword_id)

        WHERE i.keyword_id IS NULL

           OR i.content_id IS DISTINCT FROM
              r.content_id

           OR i.keyword_normalized IS DISTINCT FROM
              r.keyword_normalized

           OR i.match_key IS DISTINCT FROM
              r.match_key

           OR r.matched_isbn_count >
              i.isbn_count

           OR r.rule_version IS DISTINCT FROM
              'book-contributor-repeat-v1'

    ) THEN
        RAISE EXCEPTION '반복 특징 입력 불일치';
    END IF;

    RAISE NOTICE '입력 특징 정합성: PASS';

END $$;


-- =====================================================
-- 4. 기여자 반복 위험 집계
--
-- 기여자별 집중도 조건을 충족하는지 확인
-- 여러 기여자 근거가 있어도 keyword_id별로 집계
-- =====================================================

CREATE TEMP TABLE stage_repeat AS

WITH evaluated AS (

    SELECT

        r.*,

        (

            r.repeated_title_groups >=
                p.min_repeat_titles

            AND (

                (

                    r.contributor_role IN (
                        'author',
                        'original_author'
                    )

                    AND r.contributor_concentration
                        >= p.author_threshold

                )

                OR

                (

                    r.contributor_role =
                        'translator'

                    AND r.contributor_concentration
                        >= p.translator_threshold

                )

            )

        ) AS high_risk

    FROM
        dictionary_v2.book_keyword_contributor_repeat_v1 r

    CROSS JOIN stage_policy p

)

SELECT

    r.keyword_id,

    COUNT(*) AS repeat_evidence_count,

    COUNT(*) FILTER (
        WHERE r.high_risk
    ) AS high_risk_evidence_count,

    BOOL_OR(
        r.high_risk
    ) AS has_high_repeat_risk,

    BOOL_OR(

        r.high_risk

        AND r.matched_isbn_count =
            i.isbn_count

    ) AS full_isbn_risk,

    MAX(r.contributor_concentration)
        FILTER (
            WHERE r.contributor_role IN (
                'author',
                'original_author'
            )
        ) AS max_author_concentration,

    MAX(r.contributor_concentration)
        FILTER (
            WHERE r.contributor_role =
                'translator'
        ) AS max_translator_concentration,

    MAX(r.repeat_ratio)
        AS max_repeat_ratio

FROM evaluated r

JOIN stage_input i
    USING (keyword_id)

GROUP BY r.keyword_id;


ALTER TABLE stage_repeat
ADD PRIMARY KEY (keyword_id);

ANALYZE stage_repeat;


-- =====================================================
-- 5. 구조적 잡음 및 도서 메타데이터 규칙
--
-- 특정 작품이나 인물에 대한 예외 목록은 사용하지 않음
-- =====================================================

CREATE TEMP TABLE stage_meta_terms (
    match_key text COLLATE "C" PRIMARY KEY
);

INSERT INTO stage_meta_terms VALUES

    ('출판사'),
    ('수상'),
    ('문학상'),
    ('노벨문학상'),
    ('번역가'),
    ('번역'),
    ('집필'),
    ('마감'),
    ('박사'),
    ('진학'),
    ('이름'),
    ('지음'),
    ('지은이'),
    ('옮긴이'),
    ('공저'),
    ('완역판'),
    ('판본'),
    ('초판한정'),
    ('머리말'),
    ('표지');


CREATE TEMP TABLE stage_generic_terms (
    match_key text COLLATE "C" PRIMARY KEY
);

INSERT INTO stage_generic_terms VALUES

    ('방법'),
    ('다양'),
    ('가지'),
    ('누구'),
    ('필요'),
    ('설명'),
    ('내용'),
    ('이들'),
    ('것들'),
    ('이번'),
    ('당시'),
    ('얼마'),
    ('대략'),
    ('여전'),
    ('구석구석'),
    ('뭘까');


-- =====================================================
-- 6. 작품-키워드 단위 종합 특징
-- =====================================================

CREATE TEMP TABLE stage_features AS

SELECT

    i.*,

    COALESCE(
        r.repeat_evidence_count, 0
    ) AS repeat_evidence_count,

    COALESCE(
        r.high_risk_evidence_count, 0
    ) AS high_risk_evidence_count,

    COALESCE(
        r.has_high_repeat_risk, false
    ) AS has_high_repeat_risk,

    COALESCE(
        r.full_isbn_risk, false
    ) AS full_isbn_risk,

    r.max_author_concentration,
    r.max_translator_concentration,
    r.max_repeat_ratio,

    (

        i.other_title_works > 0

        AND i.match_key ~ '[[:space:]]'

    ) AS multiword_title_risk,

    (
        i.other_contributor_works > 0
    ) AS person_name_risk,

    (

        i.compact_key ~
            '^(제)?[0-9]+(장|절|부|편|권|쪽|페이지)$'

        OR i.compact_key ~
            '^(part|chapter|section|volume|vol|day|session|unit|lesson)[0-9]*$'

        OR i.compact_key ~
            '^p[.]?[0-9]+$'

        OR i.compact_key ~
            '^第[一二三四五六七八九十百0-9]+[章節部]$'

    ) AS structural_risk,

    (

        i.compact_key ~
            '^[0-9]{3,4}년(대)?$'

    ) AS year_risk,

    (

        i.compact_key ~
            '^[0-9[:space:][:punct:]]+$'

        OR i.compact_key ~
            '^[0-9]+(년|년간|개월|월|일|세|차)$'

    ) AS numeric_risk,

    (
        m.match_key IS NOT NULL
    ) AS book_meta_risk,

    (
        g.match_key IS NOT NULL
    ) AS generic_risk

FROM stage_input i

LEFT JOIN stage_repeat r
    USING (keyword_id)

LEFT JOIN stage_meta_terms m
    ON m.match_key = i.compact_key

LEFT JOIN stage_generic_terms g
    ON g.match_key = i.compact_key;


-- =====================================================
-- 7. 작품-키워드별 최종 후보 판정
--
-- KEEP_CANDIDATE는 채택 완료가 아니다.
-- 다음 개념 구축 단계에 전달할 수 있다는 의미.
-- =====================================================

CREATE TEMP TABLE stage_link_decision AS

SELECT

    f.*,

    CASE

        WHEN structural_risk
            THEN 'HOLD_STRUCTURAL'

        WHEN year_risk
            THEN 'HOLD_YEAR'

        WHEN numeric_risk
            THEN 'HOLD_NUMERIC'

        WHEN book_meta_risk
            THEN 'HOLD_BOOK_META'

        WHEN generic_risk
            THEN 'HOLD_GENERIC'

        WHEN full_isbn_risk
         AND multiword_title_risk

            THEN 'HOLD_REPEATED_TITLE'

        WHEN full_isbn_risk

            THEN 'HOLD_CONTRIBUTOR_REPEAT'

        ELSE 'KEEP_CANDIDATE'

    END AS decision,

    'book-expansion-decision-v1'::text
        AS expansion_rule_version

FROM stage_features f;


ALTER TABLE stage_link_decision
ADD PRIMARY KEY (keyword_id);

ANALYZE stage_link_decision;


-- =====================================================
-- 8. 전체 후보 판정 결과
-- =====================================================

\echo '=== 작품-키워드 종합 판정 ==='

SELECT

    decision,

    COUNT(*) AS links,

    COUNT(*) FILTER (
        WHERE is_unmatched
    ) AS unmatched_links,

    COUNT(*) FILTER (
        WHERE NOT is_unmatched
    ) AS existing_links,

    COUNT(DISTINCT content_id)
        AS works,

    COUNT(DISTINCT keyword_normalized)
        AS terms

FROM stage_link_decision

GROUP BY decision

ORDER BY links DESC;


\echo '=== 기여자 위험 신호 적용 범위 ==='

SELECT

    COUNT(*) FILTER (
        WHERE has_high_repeat_risk
    ) AS high_risk_links,

    COUNT(*) FILTER (
        WHERE full_isbn_risk
    ) AS full_isbn_risk_links,

    COUNT(*) FILTER (

        WHERE has_high_repeat_risk

          AND NOT full_isbn_risk

    ) AS partial_isbn_risk_links

FROM stage_link_decision;


-- =====================================================
-- 9. 기존 SELECTED 영향 측정
--
-- 하나의 개념이 여러 키워드에 의해 매핑될 수 있다.
-- 모든 키워드 근거가 보류될 때만
-- 해당 개념 관계의 보류 가능성을 집계한다.
-- =====================================================

CREATE TEMP TABLE stage_existing_impact AS

SELECT

    b.content_id,
    b.concept_id,
    b.concept_label,

    COUNT(*) AS evidence_count,

    COUNT(*) FILTER (

        WHERE l.decision =
            'KEEP_CANDIDATE'

    ) AS retained_evidence_count,

    COUNT(*) FILTER (

        WHERE l.decision <>
            'KEEP_CANDIDATE'

    ) AS held_evidence_count,

    COUNT(*) FILTER (

        WHERE l.keyword_id IS NULL

    ) AS missing_evidence_count

FROM dictionary_v2.book_concept_service_v1 b

JOIN dictionary_v2.book_concept_decision_v1 d
    USING (content_id, concept_id)

CROSS JOIN LATERAL

    jsonb_array_elements(
        d.evidence
    ) AS e(item)

LEFT JOIN stage_link_decision l

    ON l.keyword_id =
        (e.item->>'keyword_id')::bigint

   AND l.content_id = b.content_id

GROUP BY

    b.content_id,
    b.concept_id,
    b.concept_label;


ALTER TABLE stage_existing_impact
ADD PRIMARY KEY (
    content_id,
    concept_id
);


DO $$
BEGIN

    IF EXISTS (

        SELECT 1
        FROM stage_existing_impact
        WHERE missing_evidence_count > 0

    ) THEN
        RAISE EXCEPTION '기존 개념 근거 누락';
    END IF;

    IF (
        SELECT COUNT(*)
        FROM stage_existing_impact
    ) <> (
        SELECT COUNT(*)
        FROM dictionary_v2.book_concept_service_v1
    ) THEN
        RAISE EXCEPTION '기존 SELECTED 집계 누락';
    END IF;

    RAISE NOTICE '기존 SELECTED 영향 집계: PASS';

END $$;


\echo '=== 기존 SELECTED 영향 분석 ==='

SELECT

    COUNT(*) AS current_selected,

    COUNT(*) FILTER (

        WHERE held_evidence_count = 0

    ) AS unchanged,

    COUNT(*) FILTER (

        WHERE held_evidence_count > 0

          AND retained_evidence_count > 0

    ) AS partial_evidence_held,

    COUNT(*) FILTER (

        WHERE retained_evidence_count = 0

    ) AS potential_held_concepts

FROM stage_existing_impact;


-- =====================================================
-- 10. 미매핑 키워드별 후보 통계
--
-- 작품별 판정 이후 살아남은 관계를 집계한다.
-- 원본 출현 통계와 정제 후 통계를 모두 보존.
-- =====================================================

CREATE TEMP TABLE stage_term_stats AS

SELECT

    keyword_normalized COLLATE "C"
        AS keyword_normalized,

    compact_key,

    COUNT(*) AS original_links,

    COUNT(DISTINCT content_id)
        AS original_df,

    COUNT(*) FILTER (

        WHERE decision = 'KEEP_CANDIDATE'

    ) AS retained_links,

    COUNT(DISTINCT content_id) FILTER (

        WHERE decision = 'KEEP_CANDIDATE'

    ) AS retained_df,

    COUNT(*) FILTER (

        WHERE decision <> 'KEEP_CANDIDATE'

    ) AS held_links,

    MAX(source_weight) FILTER (

        WHERE decision = 'KEEP_CANDIDATE'

    ) AS retained_max_weight,

    COUNT(*) FILTER (

        WHERE person_name_risk

          AND decision = 'KEEP_CANDIDATE'

    ) AS person_risk_links,

    COUNT(*) FILTER (

        WHERE multiword_title_risk

          AND decision = 'KEEP_CANDIDATE'

    ) AS title_risk_links

FROM stage_link_decision

WHERE is_unmatched

GROUP BY

    keyword_normalized COLLATE "C",
    compact_key;


ALTER TABLE stage_term_stats
ADD PRIMARY KEY (keyword_normalized);

CREATE INDEX ON stage_term_stats(compact_key);

ANALYZE stage_term_stats;


-- =====================================================
-- 11. 기존 사전 정규화 비교 키
--
-- 기존 개념 ID와 매핑 상태는 변경하지 않음.
-- =====================================================

CREATE TEMP TABLE stage_existing_terms AS

SELECT DISTINCT

    t.normalized_term,

    tc.concept_id,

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

    ) COLLATE "C" AS compact_key

FROM dictionary_v2.term t

JOIN dictionary_v2.term_concept tc
    USING (term_id)

JOIN dictionary_v2.concept c
    USING (concept_id)

WHERE tc.mapping_method = 'SEED_1TO1'

  AND tc.mapping_status = 'PROVISIONAL'

  AND c.concept_status = 'SEED';


CREATE INDEX ON stage_existing_terms(compact_key);

ANALYZE stage_existing_terms;


-- =====================================================
-- 12. 기존 개념 정규화 매핑 후보
-- =====================================================

CREATE TEMP TABLE stage_normalized_matches AS

SELECT

    t.keyword_normalized,

    ARRAY_AGG(
        DISTINCT e.concept_id
        ORDER BY e.concept_id
    ) AS candidate_concept_ids,

    ARRAY_AGG(
        DISTINCT e.normalized_term
        ORDER BY e.normalized_term
    ) AS candidate_existing_terms,

    BOOL_AND(

        e.normalized_term ~
            '^[가-힣[:space:]]+$'

    ) AS existing_terms_hangul_only

FROM stage_term_stats t

JOIN stage_existing_terms e
    USING (compact_key)

WHERE t.compact_key <> ''

  AND t.retained_links > 0

  AND t.keyword_normalized <>
      e.normalized_term

GROUP BY t.keyword_normalized;


ALTER TABLE stage_normalized_matches
ADD PRIMARY KEY (keyword_normalized);


-- =====================================================
-- 13. DF 모집단 동적 계산
-- =====================================================

CREATE TEMP TABLE stage_population AS

SELECT

    COUNT(DISTINCT content_id)
        AS population

FROM stage_link_decision;


-- =====================================================
-- 14. 신규 개념 후보 분류
--
-- 기존 사전과 분리된 후보 테이블에서 관리.
-- DF는 처리 우선순위로 활용하며
-- 저빈도 개념을 삭제하지 않는다.
-- =====================================================

CREATE TEMP TABLE stage_term_classified AS

SELECT

    t.*,

    pop.population,

    t.original_df::numeric
        / NULLIF(pop.population, 0)
        AS original_df_ratio,

    t.retained_df::numeric
        / NULLIF(pop.population, 0)
        AS retained_df_ratio,

    COALESCE(

        m.candidate_concept_ids,

        ARRAY[]::text[]

    ) AS candidate_concept_ids,

    COALESCE(

        m.candidate_existing_terms,

        ARRAY[]::text[]

    ) AS candidate_existing_terms,

    CASE

        WHEN t.retained_links = 0

            THEN 'HOLD_NO_ELIGIBLE_LINKS'

        WHEN t.original_df::numeric
             / NULLIF(pop.population, 0)
             >= p.broad_threshold

            THEN 'HOLD_BROAD'

        WHEN CARDINALITY(
            m.candidate_concept_ids
        ) = 1

          AND t.keyword_normalized ~
              '^[가-힣[:space:]]+$'

          AND CHAR_LENGTH(
              t.compact_key
          ) >= 3

          AND m.existing_terms_hangul_only

            THEN 'CANDIDATE_EXISTING'

        WHEN m.keyword_normalized IS NOT NULL

            THEN 'HOLD_NORMALIZATION_RISK'

        ELSE 'CANDIDATE_NEW'

    END AS decision,

    p.author_threshold,
    p.translator_threshold,
    p.min_repeat_titles,
    p.broad_threshold,
    p.priority_min_df,

    p.rule_version

FROM stage_term_stats t

LEFT JOIN stage_normalized_matches m
    USING (keyword_normalized)

CROSS JOIN stage_population pop

CROSS JOIN stage_policy p;


CREATE TEMP TABLE stage_candidates AS

SELECT

    t.*,

    CASE

        WHEN decision = 'CANDIDATE_EXISTING'

            THEN 'P0_EXISTING'

        WHEN decision = 'CANDIDATE_NEW'

          AND retained_df >= priority_min_df

            THEN 'P1_REPEATED'

        WHEN decision = 'CANDIDATE_NEW'

            THEN 'P2_LOW_DF'

        ELSE 'HOLD'

    END AS processing_priority,

    'data4library'::text AS source,

    'CANDIDATE'::text AS candidate_status,

    false AS service_eligible

FROM stage_term_classified t;


ALTER TABLE stage_candidates
ADD PRIMARY KEY (keyword_normalized);

ANALYZE stage_candidates;


-- =====================================================
-- 15. 종합 판정 및 후보 검증
-- =====================================================

DO $$
BEGIN

    IF (
        SELECT COUNT(*)
        FROM stage_link_decision
    ) <> (
        SELECT COUNT(*)
        FROM stage_input
    ) THEN
        RAISE EXCEPTION '작품-키워드 판정 누락';
    END IF;


    IF (
        SELECT SUM(original_links)
        FROM stage_candidates
    ) IS DISTINCT FROM (

        SELECT COUNT(*)::numeric
        FROM stage_input
        WHERE is_unmatched

    ) THEN
        RAISE EXCEPTION '미매핑 관계 집계 누락';
    END IF;


    IF (
        SELECT COUNT(*)
        FROM stage_candidates
    ) <> (

        SELECT COUNT(DISTINCT keyword_normalized)
        FROM stage_input
        WHERE is_unmatched

    ) THEN
        RAISE EXCEPTION '고유 후보 키워드 누락';
    END IF;


    IF EXISTS (

        SELECT 1
        FROM stage_candidates

        WHERE original_links <>
            retained_links + held_links

           OR retained_df > original_df

           OR retained_df > retained_links

           OR service_eligible

           OR (

               decision IN (
                   'CANDIDATE_EXISTING',
                   'CANDIDATE_NEW'
               )

               AND retained_links = 0

           )

           OR (

               decision = 'CANDIDATE_EXISTING'

               AND CARDINALITY(
                   candidate_concept_ids
               ) <> 1

           )

    ) THEN
        RAISE EXCEPTION '신규 후보 정합성 오류';
    END IF;


    RAISE NOTICE '전체 키워드 판정 보존: PASS';
    RAISE NOTICE '미매핑 후보 보존: PASS';
    RAISE NOTICE '후보 중복: 0 | PASS';
    RAISE NOTICE '신규 후보 서비스 노출: 0 | PASS';

END $$;


-- =====================================================
-- 16. 신규 후보 분류 결과
-- =====================================================

\echo '=== 신규 개념 후보 분류 ==='

SELECT

    decision,

    COUNT(*) AS terms,

    SUM(original_links)
        AS original_links,

    SUM(retained_links)
        AS retained_links,

    SUM(held_links)
        AS held_links

FROM stage_candidates

GROUP BY decision

ORDER BY terms DESC;


\echo '=== 신규 개념 처리 우선순위 ==='

SELECT

    processing_priority,

    COUNT(*) AS terms,

    SUM(retained_links)
        AS retained_links,

    COUNT(*) FILTER (
        WHERE person_risk_links > 0
    ) AS person_risk_terms,

    COUNT(*) FILTER (
        WHERE title_risk_links > 0
    ) AS title_risk_terms

FROM stage_candidates

GROUP BY processing_priority

ORDER BY processing_priority;


-- =====================================================
-- 17. 기존 사전 매핑 후보 확인
-- =====================================================

\echo '=== 기존 개념 정규화 매핑 후보 ==='

SELECT

    keyword_normalized,

    candidate_existing_terms,

    original_df,

    retained_df,

    retained_links,

    decision

FROM stage_candidates

WHERE CARDINALITY(candidate_concept_ids) > 0

ORDER BY

    retained_df DESC,

    keyword_normalized

LIMIT 30;


-- =====================================================
-- 18. 신규 후보 상위 사례
--
-- 가중치가 아니라 정제 후 DF를 기준으로 출력
-- =====================================================

\echo '=== P1 신규 개념 상위 50개 ==='

SELECT

    keyword_normalized,

    original_df,

    retained_df,

    held_links,

    retained_max_weight,

    person_risk_links,

    title_risk_links

FROM stage_candidates

WHERE processing_priority =
      'P1_REPEATED'

ORDER BY

    retained_df DESC,

    keyword_normalized

LIMIT 50;


-- =====================================================
-- 19. 대표 도서 특화 개념 확인
--
-- 확인용 출력이며 판정에 영향을 주지 않는다.
-- =====================================================

\echo '=== 주요 도서 특화 개념 ==='

SELECT

    keyword_normalized,

    original_df,

    retained_df,

    held_links,

    decision,

    processing_priority

FROM stage_candidates

WHERE keyword_normalized IN (

    '스토아',
    '스토아철학',
    '에픽테토스',
    '전체주의',
    '인지혁명',
    '농업혁명',
    '과학혁명',
    '수렵채집',
    '공진화',
    '성선택',
    '자연법',
    '자유무역',
    '양자컴퓨터',
    '혐오표현',
    '싱클레어'

)

ORDER BY keyword_normalized;


-- =====================================================
-- 20. 대표 도서별 기존 SELECTED 영향
-- =====================================================

\echo '=== 대표 도서 기존 SELECTED 영향 ==='

SELECT

    i.content_id,

    c.title,

    i.concept_label,

    i.evidence_count,

    i.retained_evidence_count,

    i.held_evidence_count,

    CASE

        WHEN i.retained_evidence_count = 0

            THEN 'POTENTIAL_HOLD'

        WHEN i.held_evidence_count > 0

            THEN 'PARTIAL_HOLD'

        ELSE 'KEEP'

    END AS impact

FROM stage_existing_impact i

JOIN public.content c
    USING (content_id)

WHERE i.content_id IN (

    85992,
    87648,
    86451,
    87457,
    86705,
    112181,
    112619,
    87797,
    91938,
    100552

)

ORDER BY

    i.content_id,

    i.concept_label;


-- =====================================================
-- 21. 대표 도서 미매핑 후보 확인
-- =====================================================

\echo '=== 대표 도서별 미매핑 후보 상위 15개 ==='

WITH ranked AS (

    SELECT

        l.content_id,

        c.title,

        l.keyword_normalized,

        l.source_weight,

        l.max_author_concentration,

        l.max_translator_concentration,

        l.decision,

        t.decision AS term_decision,

        t.processing_priority,

        ROW_NUMBER() OVER (

            PARTITION BY l.content_id

            ORDER BY

                l.source_weight DESC NULLS LAST,

                l.isbn_count DESC,

                l.keyword_id

        ) AS sample_rank

    FROM stage_link_decision l

    JOIN stage_candidates t

        ON t.keyword_normalized =
           l.keyword_normalized

    JOIN public.content c
        USING (content_id)

    WHERE l.is_unmatched

      AND l.content_id IN (

          85992,
          87648,
          86451,
          86705,
          112181,
          112619,
          87797,
          91938,
          100552

      )

)

SELECT

    content_id,

    title,

    keyword_normalized,

    source_weight,

    max_author_concentration,

    max_translator_concentration,

    decision,

    term_decision,

    processing_priority

FROM ranked

WHERE sample_rank <= 15

ORDER BY content_id, sample_rank;


-- =====================================================
-- 22. 판정 및 신규 개념 후보 테이블 적재
--
-- 기존 개념 사전, 기존 관계 및 서비스 VIEW는
-- 변경하지 않는다.
-- =====================================================

CREATE TABLE IF NOT EXISTS

    dictionary_v2.book_keyword_expansion_decision_v1 (

        LIKE stage_link_decision INCLUDING ALL

    );


CREATE TABLE IF NOT EXISTS

    dictionary_v2.book_term_expansion_candidate_v2 (

        LIKE stage_candidates INCLUDING ALL

    );


DO $$
BEGIN

    IF EXISTS (

        SELECT 1

        FROM dictionary_v2.book_keyword_expansion_decision_v1

        WHERE expansion_rule_version IS DISTINCT FROM
            'book-expansion-decision-v1'

    ) THEN

        RAISE EXCEPTION '기존 키워드 확장 정책 불일치';

    END IF;


    IF EXISTS (

        SELECT 1

        FROM dictionary_v2.book_term_expansion_candidate_v2

        WHERE rule_version IS DISTINCT FROM
            'book-expansion-decision-v1'

    ) THEN

        RAISE EXCEPTION '기존 후보 정책 불일치';

    END IF;

END $$;


DELETE FROM

    dictionary_v2.book_keyword_expansion_decision_v1

WHERE expansion_rule_version =
    'book-expansion-decision-v1';


INSERT INTO

    dictionary_v2.book_keyword_expansion_decision_v1

SELECT *

FROM stage_link_decision;


DELETE FROM

    dictionary_v2.book_term_expansion_candidate_v2

WHERE rule_version =
    'book-expansion-decision-v1';


INSERT INTO

    dictionary_v2.book_term_expansion_candidate_v2

SELECT *

FROM stage_candidates;


CREATE INDEX IF NOT EXISTS

    idx_book_keyword_expansion_content_v1

ON dictionary_v2.book_keyword_expansion_decision_v1 (

    content_id

);


CREATE INDEX IF NOT EXISTS

    idx_book_term_expansion_priority_v2

ON dictionary_v2.book_term_expansion_candidate_v2 (

    processing_priority,

    retained_df DESC

);


ANALYZE

    dictionary_v2.book_keyword_expansion_decision_v1;


ANALYZE

    dictionary_v2.book_term_expansion_candidate_v2;


DO $$
BEGIN

    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.book_keyword_expansion_decision_v1
    ) <> (
        SELECT COUNT(*)
        FROM stage_link_decision
    ) THEN
        RAISE EXCEPTION '키워드 판정 적재 누락';
    END IF;


    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.book_term_expansion_candidate_v2
    ) <> (
        SELECT COUNT(*)
        FROM stage_candidates
    ) THEN
        RAISE EXCEPTION '신규 후보 적재 누락';
    END IF;


    RAISE NOTICE '종합 판정 적재: PASS';
    RAISE NOTICE '신규 개념 후보 적재: PASS';

END $$;


-- =====================================================
-- 23. 종료
-- =====================================================

\if :apply

COMMIT;

\echo '[COMMIT 완료]'

\else

ROLLBACK;

\echo '[DRY RUN 완료 - 전체 ROLLBACK]'

\endif
