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
        'dictionary_v2.book_term_expansion_candidate_v2'
    ) IS NULL THEN
        RAISE EXCEPTION '08_6_3 COMMIT 필요';
    END IF;

    IF to_regclass(
        'dictionary_v2.book_keyword_expansion_decision_v1'
    ) IS NULL THEN
        RAISE EXCEPTION '키워드 판정 테이블 누락';
    END IF;
END $$;


-- =====================================================
-- 2. 고정 초기 정책
-- =====================================================

CREATE TEMP TABLE stage_policy AS
SELECT
    100::integer AS max_initial_df,
    0.80::numeric AS min_kdc_coverage,
    5::integer AS min_specialized_works,
    0.60::numeric AS min_specialized_share,
    2.00::numeric AS min_specialized_lift,
    20::integer AS min_generic_works,
    0.75::numeric AS min_generic_entropy,
    0.25::numeric AS max_generic_kl,
    'book-expansion-role-v1'::text
        AS role_rule_version;


-- =====================================================
-- 3. 08_6_3 신규 후보 입력
-- =====================================================

CREATE TEMP TABLE stage_terms AS
SELECT *
FROM dictionary_v2.book_term_expansion_candidate_v2
WHERE rule_version = 'book-expansion-decision-v1';

ALTER TABLE stage_terms
ADD PRIMARY KEY (keyword_normalized);

ANALYZE stage_terms;


DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM stage_terms
    ) THEN
        RAISE EXCEPTION '신규 후보 입력 없음';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM stage_terms
        WHERE service_eligible
    ) THEN
        RAISE EXCEPTION '신규 후보 서비스 상태 오류';
    END IF;
END $$;


-- =====================================================
-- 4. 키워드 분석 대상 판본의 KDC 확보
--
-- 전체 도서가 아니라 08_1 PASS 키워드를
-- 보유한 판본을 기준으로 모집단 구성
-- =====================================================

CREATE TEMP TABLE stage_edition_kdc AS

WITH eligible_editions AS (

    SELECT DISTINCT
        d.book_edition_id,
        d.content_id

    FROM dictionary_v2.book_keyword_decision_v1 d

    JOIN public.content c
        USING (content_id)

    WHERE d.decision = 'PASS'
      AND d.rule_version = 'book-keyword-filter-v2'
      AND c.content_type = 'book'
      AND c.merge_status = 'ACTIVE'

),

raw_kdc AS (

    SELECT
        e.book_edition_id,
        e.content_id,
        BTRIM(s.metadata->>'kdc_code') AS kdc_code

    FROM eligible_editions e

    JOIN book_ingestion.edition_state s
        USING (book_edition_id)

)

SELECT
    book_edition_id,
    content_id,
    kdc_code,
    LEFT(kdc_code, 1) AS kdc_major

FROM raw_kdc

WHERE kdc_code ~
    '^[0-9]{1,3}([.][0-9]+)?$';


ALTER TABLE stage_edition_kdc
ADD PRIMARY KEY (book_edition_id);

ANALYZE stage_edition_kdc;


-- =====================================================
-- 5. 작품 단위 KDC 결정
--
-- 여러 판본이 동일 대분류이면 한 번만 집계
-- 대분류 충돌 작품은 KDC 통계에서 제외
-- =====================================================

CREATE TEMP TABLE stage_work_kdc_status AS

SELECT
    content_id,

    COUNT(DISTINCT kdc_major)
        AS major_count,

    MIN(kdc_major)
        AS kdc_major

FROM stage_edition_kdc

GROUP BY content_id;


CREATE TEMP TABLE stage_work_kdc AS

SELECT
    content_id,
    kdc_major

FROM stage_work_kdc_status

WHERE major_count = 1;


ALTER TABLE stage_work_kdc
ADD PRIMARY KEY (content_id);

CREATE INDEX ON stage_work_kdc(kdc_major);

ANALYZE stage_work_kdc;


-- =====================================================
-- 6. KDC 모집단 분포
-- =====================================================

CREATE TEMP TABLE stage_kdc_population AS

WITH counts AS (

    SELECT
        kdc_major,
        COUNT(*) AS works

    FROM stage_work_kdc

    GROUP BY kdc_major

)

SELECT
    kdc_major,
    works,

    works::numeric
        / SUM(works) OVER ()
        AS population_share

FROM counts;


ALTER TABLE stage_kdc_population
ADD PRIMARY KEY (kdc_major);


\echo '=== KDC 분석 모집단 ==='

SELECT *
FROM stage_kdc_population
ORDER BY kdc_major;


\echo '=== KDC 판본 충돌 및 결측 ==='

SELECT

    (
        SELECT COUNT(DISTINCT content_id)
        FROM dictionary_v2.book_keyword_expansion_decision_v1
    ) AS keyword_works,

    (
        SELECT COUNT(*)
        FROM stage_work_kdc
    ) AS valid_kdc_works,

    (
        SELECT COUNT(*)
        FROM stage_work_kdc_status
        WHERE major_count > 1
    ) AS conflicting_kdc_works;


-- =====================================================
-- 7. 신규 후보의 KDC별 출현 작품 수
--
-- 08_6_3에서 살아남은 관계만 사용
-- 이번 KDC 분석은 P0/P1 대상
-- =====================================================

CREATE TEMP TABLE stage_term_kdc_counts AS

SELECT

    l.keyword_normalized,
    k.kdc_major,

    COUNT(DISTINCT l.content_id)
        AS works

FROM dictionary_v2.book_keyword_expansion_decision_v1 l

JOIN stage_terms t
    USING (keyword_normalized)

JOIN stage_work_kdc k
    USING (content_id)

WHERE l.is_unmatched

  AND l.decision = 'KEEP_CANDIDATE'

  AND l.expansion_rule_version =
      'book-expansion-decision-v1'

  AND t.processing_priority IN (
      'P0_EXISTING',
      'P1_REPEATED'
  )

GROUP BY
    l.keyword_normalized,
    k.kdc_major;


ALTER TABLE stage_term_kdc_counts
ADD PRIMARY KEY (
    keyword_normalized,
    kdc_major
);

ANALYZE stage_term_kdc_counts;


-- =====================================================
-- 8. 분야별 비중 및 Lift
--
-- Lift = 키워드 분야 비중 / 전체 분야 비중
-- =====================================================

CREATE TEMP TABLE stage_term_kdc_distribution AS

WITH distribution AS (

    SELECT

        c.keyword_normalized,
        c.kdc_major,
        c.works,

        SUM(c.works) OVER (
            PARTITION BY c.keyword_normalized
        ) AS kdc_works,

        c.works::numeric

        / SUM(c.works) OVER (
            PARTITION BY c.keyword_normalized
        ) AS term_share,

        p.population_share

    FROM stage_term_kdc_counts c

    JOIN stage_kdc_population p
        USING (kdc_major)

)

SELECT

    *,

    term_share
        / NULLIF(population_share, 0)
        AS lift

FROM distribution;


-- =====================================================
-- 9. 키워드별 전문성 및 일반성 특징
--
-- Entropy: 0~1
-- KL: 전체 모집단과 분포가 다른 정도
-- =====================================================

CREATE TEMP TABLE stage_kdc_metrics AS

SELECT

    keyword_normalized,

    SUM(works)::bigint
        AS kdc_works,

    COUNT(*)
        AS kdc_major_count,

    (
        ARRAY_AGG(
            kdc_major
            ORDER BY term_share DESC, kdc_major
        )
    )[1] AS dominant_kdc,

    MAX(term_share)
        AS dominant_share,

    (
        ARRAY_AGG(
            lift
            ORDER BY term_share DESC, kdc_major
        )
    )[1] AS dominant_lift,

    MAX(lift)
        AS max_lift,

    SUM(
        -term_share * LN(term_share)
    ) / LN(10::numeric)
        AS normalized_entropy,

    SUM(
        term_share
        * LN(term_share / population_share)
    ) AS kl_divergence,

    JSONB_OBJECT_AGG(
        kdc_major,
        works
        ORDER BY kdc_major
    ) AS kdc_distribution

FROM stage_term_kdc_distribution

GROUP BY keyword_normalized;


ALTER TABLE stage_kdc_metrics
ADD PRIMARY KEY (keyword_normalized);

ANALYZE stage_kdc_metrics;


-- =====================================================
-- 10. KDC 특징 정합성 검증
-- =====================================================

DO $$
BEGIN
    IF EXISTS (

        SELECT 1

        FROM stage_kdc_metrics m

        JOIN stage_terms t
            USING (keyword_normalized)

        WHERE m.kdc_works > t.retained_df

           OR m.kdc_works < 1

           OR m.kdc_major_count NOT BETWEEN 1 AND 10

           OR m.dominant_share NOT BETWEEN 0 AND 1

           OR m.normalized_entropy < -0.000001

           OR m.normalized_entropy > 1.000001

           OR m.kl_divergence < -0.000001

    ) THEN
        RAISE EXCEPTION 'KDC 통계 정합성 오류';
    END IF;

    RAISE NOTICE 'KDC 통계 검증: PASS';
END $$;


-- =====================================================
-- 11. 기존 역할 상속 후보
--
-- P0는 기존 개념 ID 및 role_v3를 사용
-- 새로운 역할을 임의로 부여하지 않음
-- =====================================================

CREATE TEMP TABLE stage_inherited_roles AS

SELECT

    t.keyword_normalized,

    r.concept_id AS inherited_concept_id,

    r.search_role AS inherited_role,

    r.role_basis AS inherited_role_basis,

    r.matched_rule AS inherited_matched_rule,

    r.short_term_risk AS inherited_short_risk

FROM stage_terms t

JOIN dictionary_v2.concept_role_v3 r

    ON r.concept_id =
       t.candidate_concept_ids[1]

WHERE t.processing_priority = 'P0_EXISTING'

  AND CARDINALITY(
      t.candidate_concept_ids
  ) = 1;


ALTER TABLE stage_inherited_roles
ADD PRIMARY KEY (keyword_normalized);


DO $$
BEGIN

    IF (
        SELECT COUNT(*)
        FROM stage_inherited_roles
    ) <> (
        SELECT COUNT(*)
        FROM stage_terms
        WHERE processing_priority = 'P0_EXISTING'
    ) THEN

        RAISE EXCEPTION 'P0 기존 역할 상속 누락';

    END IF;

    RAISE NOTICE '기존 역할 상속 후보 검증: PASS';

END $$;


-- =====================================================
-- 12. 기존 시대 사전 재사용
--
-- 검색 가능한 기존 시대 별칭의 정확 일치
-- 임베딩 기반 시대 동일성 추론 없음
-- =====================================================

CREATE TEMP TABLE stage_era_matches AS

SELECT

    t.keyword_normalized,

    ARRAY_AGG(
        DISTINCT a.era_code
        ORDER BY a.era_code
    ) AS candidate_era_codes

FROM stage_terms t

JOIN dictionary_v2.era_alias_v1 a

    ON public.normalize_keyword(
        t.keyword_normalized
    ) = public.normalize_keyword(
        a.normalized_alias
    )

WHERE t.processing_priority = 'P1_REPEATED'

  AND a.searchable IS TRUE

GROUP BY t.keyword_normalized;


ALTER TABLE stage_era_matches
ADD PRIMARY KEY (keyword_normalized);


-- =====================================================
-- 13. 명확한 도서 형식 표현
--
-- 기존 FORM 역할 체계를 도서에 확장하는
-- 보수적인 정확 일치 규칙
-- =====================================================

CREATE TEMP TABLE stage_book_forms (

    compact_key text COLLATE "C" PRIMARY KEY

);


INSERT INTO stage_book_forms VALUES
    ('장편소설'),
    ('중편소설'),
    ('단편소설'),
    ('단편소설집'),
    ('소설집'),
    ('시집'),
    ('수필집'),
    ('희곡집'),
    ('동화집'),
    ('그림책'),
    ('만화책'),
    ('전자책'),
    ('오디오북'),
    ('문고본');


-- =====================================================
-- 14. 기여자 이름 비교 키 재사용
--
-- 전체 활성 도서의 모든 기여자
-- 이름 일치는 동일 인물 확정이 아님
-- =====================================================

CREATE TEMP TABLE stage_contributor_names AS

SELECT DISTINCT

    NULLIF(

        BTRIM(

            REGEXP_REPLACE(

                LOWER(
                    NORMALIZE(
                        p.item->>'name',
                        NFKC
                    )
                ),

                '[[:space:]]+',
                ' ',
                'g'

            )

        ),

        ''

    ) COLLATE "C" AS name_key

FROM public.book_edition b

JOIN public.content c
    USING (content_id)

CROSS JOIN LATERAL

    jsonb_array_elements(
        b.contributors
    ) AS p(item)

WHERE c.content_type = 'book'
  AND c.merge_status = 'ACTIVE';


DELETE FROM stage_contributor_names
WHERE name_key IS NULL;


ALTER TABLE stage_contributor_names
ADD PRIMARY KEY (name_key);

ANALYZE stage_contributor_names;


-- =====================================================
-- 15. 기여자 역할 꼬리표 검사
--
-- 예: 이름 + 공 / 지음 / 옮긴이 / 해설
-- 접미어 제거만으로 판단하지 않고
-- 실제 DB 기여자 이름과 정확 일치해야 함
-- =====================================================

CREATE TEMP TABLE stage_term_strings AS

SELECT

    t.keyword_normalized,

    BTRIM(

        REGEXP_REPLACE(

            LOWER(
                NORMALIZE(
                    t.keyword_normalized,
                    NFKC
                )
            ),

            '[[:space:]]+',
            ' ',
            'g'

        )

    ) COLLATE "C" AS match_key

FROM stage_terms t;


ALTER TABLE stage_term_strings
ADD PRIMARY KEY (keyword_normalized);


CREATE TEMP TABLE stage_suffix_matches AS

WITH stripped AS (

    SELECT

        keyword_normalized,
        match_key,

        BTRIM(

            REGEXP_REPLACE(

                match_key,

                '[[:space:]]+(공|지음|저|지은이|옮김|옮긴이|역|해설|감수|편저|편역|그림)$',

                ''

            )

        ) COLLATE "C" AS stripped_name

    FROM stage_term_strings

)

SELECT

    s.keyword_normalized,
    s.stripped_name

FROM stripped s

JOIN stage_contributor_names n

    ON n.name_key =
       s.stripped_name

WHERE s.stripped_name <> s.match_key;


ALTER TABLE stage_suffix_matches
ADD PRIMARY KEY (keyword_normalized);


-- =====================================================
-- 16. 전체 후보 특징 결합
-- =====================================================

CREATE TEMP TABLE stage_features AS

SELECT

    t.*,

    COALESCE(m.kdc_works, 0)
        AS kdc_works,

    CASE

        WHEN t.processing_priority IN (
            'P0_EXISTING',
            'P1_REPEATED'
        )

        THEN COALESCE(m.kdc_works, 0)::numeric
            / NULLIF(t.retained_df, 0)

        ELSE NULL

    END AS kdc_coverage,

    COALESCE(m.kdc_major_count, 0)
        AS kdc_major_count,

    m.dominant_kdc,
    m.dominant_share,
    m.dominant_lift,
    m.max_lift,

    m.normalized_entropy,
    m.kl_divergence,

    COALESCE(
        m.kdc_distribution,
        '{}'::jsonb
    ) AS kdc_distribution,

    i.inherited_concept_id,
    i.inherited_role,
    i.inherited_role_basis,
    i.inherited_matched_rule,
    i.inherited_short_risk,

    COALESCE(
        e.candidate_era_codes,
        ARRAY[]::text[]
    ) AS candidate_era_codes,

    (
        f.compact_key IS NOT NULL
    ) AS book_form_match,

    (
        s.keyword_normalized IS NOT NULL
    ) AS contributor_suffix_risk,

    s.stripped_name AS contributor_name_candidate,

    (
        t.person_risk_links > 0
    ) AS person_candidate,

    (
        t.title_risk_links > 0
    ) AS work_candidate,

    CARDINALITY(

        REGEXP_SPLIT_TO_ARRAY(
            BTRIM(t.keyword_normalized),
            '[[:space:]]+'
        )

    ) AS token_count,

    (
        CHAR_LENGTH(
            BTRIM(t.keyword_normalized)
        ) = 1
    ) AS jina_short_term_risk,

    CASE

        WHEN t.compact_key ~ '^[가-힣]+$'

        THEN CHAR_LENGTH(
            t.compact_key
        ) <= 2

        ELSE CHAR_LENGTH(
            t.compact_key
        ) <= 3

    END AS lexical_short_term_risk

FROM stage_terms t

LEFT JOIN stage_kdc_metrics m
    USING (keyword_normalized)

LEFT JOIN stage_inherited_roles i
    USING (keyword_normalized)

LEFT JOIN stage_era_matches e
    USING (keyword_normalized)

LEFT JOIN stage_suffix_matches s
    USING (keyword_normalized)

LEFT JOIN stage_book_forms f
    ON f.compact_key = t.compact_key;


-- =====================================================
-- 17. KDC 위험 및 전문성 신호
--
-- 이번 정책은 결과에 따라 자동 변경되지 않음
-- =====================================================

CREATE TEMP TABLE stage_signals AS

SELECT

    f.*,

    p.*,

    COALESCE(

        f.kdc_coverage >= p.min_kdc_coverage

        AND f.kdc_works >=
            p.min_generic_works

        AND f.normalized_entropy >=
            p.min_generic_entropy

        AND GREATEST(
            0::numeric,
            f.kl_divergence
            - (f.kdc_major_count - 1)::numeric
            / (2 * NULLIF(f.kdc_works, 0))
        ) <= p.max_generic_kl,

        false

    ) AS kdc_generic_risk,

    COALESCE(

        f.kdc_coverage >= p.min_kdc_coverage

        AND f.kdc_works >=
            p.min_specialized_works

        AND f.dominant_share >=
            p.min_specialized_share

        AND f.dominant_lift >=
            p.min_specialized_lift,

        false

    ) AS kdc_specialized_signal,

    (
        f.token_count >= 3
    ) AS long_phrase_risk,

    (
        f.processing_priority = 'P1_REPEATED'

        AND f.retained_df >
            p.max_initial_df

    ) AS high_df_new_risk

FROM stage_features f

CROSS JOIN stage_policy p;


-- =====================================================
-- 18. 역할 후보 분류
--
-- role_hint는 확정된 search_role이 아니다.
-- 기존 concept_role_v3는 변경하지 않는다.
-- =====================================================

CREATE TEMP TABLE stage_role_hints AS

SELECT

    s.*,

    CASE

        WHEN inherited_role IS NOT NULL

            THEN inherited_role

        WHEN processing_priority <>
            'P1_REPEATED'

            THEN 'UNKNOWN'

        WHEN contributor_suffix_risk

            THEN 'UNKNOWN'

        WHEN CARDINALITY(candidate_era_codes) = 1

            THEN 'SETTING'

        WHEN CARDINALITY(candidate_era_codes) > 1

            THEN 'UNKNOWN'

        WHEN book_form_match

            THEN 'FORM'

        WHEN kdc_generic_risk

            THEN 'GENERIC'

        WHEN kdc_specialized_signal

            THEN 'TOPIC'

        ELSE 'UNKNOWN'

    END AS role_hint,

    CASE

        WHEN inherited_role IS NOT NULL

            THEN 'INHERITED_ROLE_V3'

        WHEN processing_priority <>
            'P1_REPEATED'

            THEN 'NOT_EVALUATED'

        WHEN contributor_suffix_risk

            THEN 'CONTRIBUTOR_SUFFIX'

        WHEN CARDINALITY(candidate_era_codes) = 1

            THEN 'ERA_ALIAS_EXACT'

        WHEN CARDINALITY(candidate_era_codes) > 1

            THEN 'ERA_ALIAS_AMBIGUOUS'

        WHEN book_form_match

            THEN 'BOOK_FORM_EXACT'

        WHEN kdc_generic_risk

            THEN 'KDC_GENERIC_SIGNAL'

        WHEN kdc_specialized_signal

            THEN 'KDC_SPECIALIZED_SIGNAL'

        ELSE 'INSUFFICIENT_ROLE_EVIDENCE'

    END AS role_hint_basis,

    CASE

        WHEN person_candidate
         AND work_candidate

            THEN 'PERSON_OR_WORK'

        WHEN person_candidate

            THEN 'PERSON'

        WHEN work_candidate

            THEN 'WORK'

        ELSE 'NONE'

    END AS entity_type_candidate

FROM stage_signals s;


-- =====================================================
-- 19. 실제 이번 처리 범위 결정
--
-- UNKNOWN도 임베딩 후보로 사용할 수 있음
-- 임베딩 대상 = 최종 개념 채택 아님
-- =====================================================

CREATE TEMP TABLE stage_queues AS

SELECT

    r.*,

    CASE

        WHEN processing_priority = 'HOLD'

            THEN 'HOLD_PREVIOUS'

        WHEN processing_priority = 'P0_EXISTING'

            THEN 'EXISTING_MAPPING_CANDIDATE'

        WHEN processing_priority = 'P2_LOW_DF'

            THEN 'DEFER_LOW_DF'

        WHEN contributor_suffix_risk

            THEN 'HOLD_CONTRIBUTOR_SUFFIX'

        WHEN high_df_new_risk

            THEN 'DEFER_HIGH_DF_NEW'

        WHEN CARDINALITY(candidate_era_codes) > 1

            THEN 'HOLD_AMBIGUOUS_ERA'

        WHEN role_hint = 'SETTING'

            THEN 'SETTING_CANDIDATE'

        WHEN role_hint = 'FORM'

            THEN 'FORMAT_CANDIDATE'

        WHEN role_hint = 'GENERIC'

            THEN 'HOLD_KDC_GENERIC_RISK'

        WHEN entity_type_candidate <> 'NONE'

            THEN 'ENTITY_CANDIDATE'

        ELSE 'EMBED_GENERAL'

    END AS processing_queue

FROM stage_role_hints r;


CREATE TEMP TABLE stage_result AS

SELECT

    q.*,

    (
        processing_queue = 'EMBED_GENERAL'
    ) AS embedding_eligible,

    CASE

        WHEN processing_queue = 'EMBED_GENERAL'
         AND role_hint = 'TOPIC'

            THEN 1

        WHEN processing_queue = 'EMBED_GENERAL'
         AND NOT long_phrase_risk

            THEN 2

        WHEN processing_queue = 'EMBED_GENERAL'

            THEN 3

        ELSE NULL

    END AS embedding_priority,

    'PROVISIONAL'::text AS role_status,

    false AS role_confirmed,

    false AS new_concept_accepted,

    false AS graph_export_eligible

FROM stage_queues q;


ALTER TABLE stage_result
ADD PRIMARY KEY (keyword_normalized);

ANALYZE stage_result;


-- =====================================================
-- 20. 최종 검증
-- =====================================================

DO $$
BEGIN

    IF (
        SELECT COUNT(*)
        FROM stage_result
    ) <> (
        SELECT COUNT(*)
        FROM stage_terms
    ) THEN

        RAISE EXCEPTION '전체 후보 보존 실패';

    END IF;


    IF EXISTS (

        SELECT 1
        FROM stage_result

        WHERE role_confirmed

           OR new_concept_accepted

           OR graph_export_eligible

           OR service_eligible

    ) THEN

        RAISE EXCEPTION '후보 서비스 노출 오류';

    END IF;


    IF EXISTS (

        SELECT 1

        FROM stage_result

        WHERE embedding_eligible

          AND (

              processing_priority <> 'P1_REPEATED'

              OR retained_df < priority_min_df

              OR retained_df > max_initial_df

              OR role_hint NOT IN (
                  'TOPIC',
                  'UNKNOWN'
              )

          )

    ) THEN

        RAISE EXCEPTION '임베딩 후보 범위 오류';

    END IF;


    IF EXISTS (

        SELECT 1

        FROM stage_result

        WHERE role_hint = 'TOPIC'

          AND processing_priority = 'P1_REPEATED'

          AND NOT kdc_specialized_signal

    ) THEN

        RAISE EXCEPTION '근거 없는 TOPIC 후보';

    END IF;


    RAISE NOTICE '전체 후보 보존: PASS';
    RAISE NOTICE '임베딩 범위 검증: PASS';
    RAISE NOTICE 'TOPIC 후보 근거 검증: PASS';
    RAISE NOTICE '신규 개념 자동 채택: 0 | PASS';
    RAISE NOTICE '신규 그래프 노출: 0 | PASS';

END $$;


-- =====================================================
-- 21. KDC 통계 적용 규모
-- =====================================================

\echo '=== P1 KDC 통계 적용 규모 ==='

SELECT

    COUNT(*) AS p1_terms,

    COUNT(*) FILTER (
        WHERE kdc_works > 0
    ) AS has_kdc,

    COUNT(*) FILTER (
        WHERE kdc_coverage >= min_kdc_coverage
    ) AS sufficient_coverage,

    COUNT(*) FILTER (
        WHERE kdc_specialized_signal
    ) AS specialized_signal,

    COUNT(*) FILTER (
        WHERE kdc_generic_risk
    ) AS generic_risk,

    COUNT(*) FILTER (
        WHERE high_df_new_risk
    ) AS high_df_risk

FROM stage_result

WHERE processing_priority = 'P1_REPEATED';


-- =====================================================
-- 22. 역할 후보 및 처리 범위
-- =====================================================

\echo '=== P0/P1 역할 후보 분포 ==='

SELECT

    processing_priority,

    role_hint,
    role_hint_basis,

    COUNT(*) AS terms,

    SUM(retained_links)
        AS retained_links

FROM stage_result

WHERE processing_priority IN (
    'P0_EXISTING',
    'P1_REPEATED'
)

GROUP BY 1, 2, 3

ORDER BY 1, terms DESC;


\echo '=== 전체 후보 처리 큐 ==='

SELECT

    processing_queue,

    COUNT(*) AS terms,

    SUM(retained_links)
        AS retained_links

FROM stage_result

GROUP BY processing_queue

ORDER BY terms DESC;


\echo '=== 실제 Jina 신규 입력 규모 ==='

SELECT

    COUNT(*) AS embedding_terms,

    COUNT(*) FILTER (
        WHERE role_hint = 'TOPIC'
    ) AS topic_candidates,

    COUNT(*) FILTER (
        WHERE role_hint = 'UNKNOWN'
    ) AS unknown_candidates,

    COUNT(*) FILTER (
        WHERE long_phrase_risk
    ) AS long_phrase_candidates,

    COUNT(*) FILTER (
        WHERE lexical_short_term_risk
    ) AS short_term_candidates,

    SUM(retained_links)
        AS represented_links

FROM stage_result

WHERE embedding_eligible;


-- =====================================================
-- 23. GENERIC 위험 상위 사례
-- =====================================================

\echo '=== KDC 일반 표현 위험 상위 30개 ==='

SELECT

    keyword_normalized,

    retained_df,
    kdc_works,

    ROUND(kdc_coverage, 3)
        AS coverage,

    ROUND(normalized_entropy, 3)
        AS entropy,

    ROUND(kl_divergence, 3)
        AS kl,

    kdc_distribution,

    processing_queue

FROM stage_result

WHERE kdc_generic_risk

  AND processing_priority = 'P1_REPEATED'

ORDER BY retained_df DESC, keyword_normalized

LIMIT 30;


-- =====================================================
-- 24. TOPIC 전문성 신호 사례
-- =====================================================

\echo '=== KDC 전문 개념 후보 상위 40개 ==='

SELECT

    keyword_normalized,

    retained_df,

    dominant_kdc,

    ROUND(dominant_share, 3)
        AS dominant_share,

    ROUND(dominant_lift, 3)
        AS dominant_lift,

    kdc_distribution,

    processing_queue

FROM stage_result

WHERE kdc_specialized_signal

  AND processing_priority = 'P1_REPEATED'

ORDER BY retained_df DESC, keyword_normalized

LIMIT 40;


-- =====================================================
-- 25. 기여자 이름 + 역할 꼬리표 사례
-- =====================================================

\echo '=== 기여자 꼬리표 위험 상위 30개 ==='

SELECT

    keyword_normalized,

    contributor_name_candidate,

    retained_df,

    processing_queue

FROM stage_result

WHERE contributor_suffix_risk

ORDER BY retained_df DESC, keyword_normalized

LIMIT 30;


-- =====================================================
-- 26. 대표 개념 확인
--
-- 출력 확인용이며 판정에는 사용되지 않음
-- =====================================================

\echo '=== 대표 신규 개념 분류 확인 ==='

SELECT

    keyword_normalized,

    retained_df,
    kdc_works,

    dominant_kdc,

    ROUND(dominant_lift, 3)
        AS dominant_lift,

    ROUND(normalized_entropy, 3)
        AS entropy,

    role_hint,
    entity_type_candidate,
    processing_queue,

    embedding_eligible

FROM stage_result

WHERE keyword_normalized IN (

    '전체주의',
    '스토아',
    '스토아철학',
    '에픽테토스',
    '과학혁명',
    '농업혁명',
    '인지혁명',
    '수렵채집',
    '공진화',
    '성선택',
    '양자컴퓨터',
    '자유무역',
    '자연법',
    '활동',
    '구성',
    '분석',
    '정보',
    '결과',
    '금리',
    '투자',
    '싱클레어',
    '혐오표현'

)

ORDER BY keyword_normalized;


-- =====================================================
-- 27. 신규 역할 후보 저장
--
-- 원본 개념 사전과 서비스 VIEW 변경 없음
-- =====================================================

CREATE TABLE IF NOT EXISTS

    dictionary_v2.book_term_expansion_role_v1 (

        LIKE stage_result INCLUDING ALL

    );


DO $$
BEGIN

    IF EXISTS (

        SELECT 1

        FROM dictionary_v2.book_term_expansion_role_v1

        WHERE role_rule_version IS DISTINCT FROM
              'book-expansion-role-v1'

    ) THEN

        RAISE EXCEPTION '기존 역할 후보 정책 불일치';

    END IF;

END $$;


DELETE FROM
    dictionary_v2.book_term_expansion_role_v1

WHERE role_rule_version =
      'book-expansion-role-v1';


INSERT INTO
    dictionary_v2.book_term_expansion_role_v1

SELECT *
FROM stage_result;


CREATE INDEX IF NOT EXISTS
    idx_book_expansion_role_queue_v1

ON dictionary_v2.book_term_expansion_role_v1 (

    processing_queue,

    embedding_priority,

    retained_df DESC

);


CREATE INDEX IF NOT EXISTS
    idx_book_expansion_role_embedding_v1

ON dictionary_v2.book_term_expansion_role_v1 (

    embedding_eligible

);


ANALYZE
    dictionary_v2.book_term_expansion_role_v1;


DO $$
BEGIN

    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.book_term_expansion_role_v1
    ) <> (
        SELECT COUNT(*)
        FROM stage_result
    ) THEN

        RAISE EXCEPTION '역할 후보 적재 누락';

    END IF;

    RAISE NOTICE '역할 후보 적재 검증: PASS';

END $$;


-- =====================================================
-- 28. 종료
-- =====================================================

\if :apply

COMMIT;

\echo '[COMMIT 완료]'

\else

ROLLBACK;

\echo '[DRY RUN 완료 - 전체 ROLLBACK]'

\endif
