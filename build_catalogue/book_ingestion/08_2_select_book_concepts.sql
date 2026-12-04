BEGIN ISOLATION LEVEL REPEATABLE READ;

SET LOCAL lock_timeout = '5s';


-- =====================================================
-- 1. 실행 환경 및 동시 실행 검사
-- =====================================================

DO $$
BEGIN

    IF current_database() <> 'content_exploration' THEN
        RAISE EXCEPTION '대상 DB 오류';
    END IF;

    IF NOT pg_try_advisory_xact_lock(
        hashtext('book_ingestion.v1')::bigint
    ) THEN
        RAISE EXCEPTION '다른 도서 적재 작업 실행 중';
    END IF;

END $$;


-- =====================================================
-- 2. 정제 통과 키워드 작품 단위 통합
-- =====================================================

CREATE TEMP TABLE stage_pass AS

SELECT
    d.keyword_id,
    d.content_id,
    d.keyword_normalized,

    MAX(d.source_weight) AS source_weight,

    COUNT(DISTINCT d.isbn13) AS isbn_count,

    ARRAY_AGG(
        DISTINCT d.isbn13
        ORDER BY d.isbn13
    ) AS source_isbns

FROM dictionary_v2.book_keyword_decision_v1 d

JOIN public.content c
    USING (content_id)

WHERE d.decision = 'PASS'
  AND d.rule_version = 'book-keyword-filter-v2'
  AND c.content_type = 'book'
  AND c.merge_status = 'ACTIVE'

GROUP BY
    d.keyword_id,
    d.content_id,
    d.keyword_normalized;


ALTER TABLE stage_pass
ADD PRIMARY KEY (keyword_id);

CREATE INDEX ON stage_pass(keyword_normalized);

ANALYZE stage_pass;


-- =====================================================
-- 3. DF 모집단 및 입력 스냅샷 검증
-- =====================================================

CREATE TEMP TABLE stage_config AS

SELECT
    COUNT(*) AS input_keywords,

    COUNT(DISTINCT content_id)
        AS df_population,

    0.05::numeric AS broad_threshold,

    10::integer AS max_topics,

    'book-keyword-filter-v2'::text
        AS keyword_rule_version,

    'book-concept-selection-v1'::text
        AS rule_version

FROM stage_pass;


DO $$
DECLARE
    cfg record;
BEGIN

    SELECT * INTO cfg
    FROM stage_config;

    IF cfg.input_keywords <> 889190
       OR cfg.df_population <> 19248 THEN

        RAISE EXCEPTION
            '입력 스냅샷 불일치: 키워드 %, 작품 %',
            cfg.input_keywords,
            cfg.df_population;

    END IF;

    RAISE NOTICE
        '정제 통과 키워드: % | PASS',
        cfg.input_keywords;

    RAISE NOTICE
        'DF 모집단: % | PASS',
        cfg.df_population;

    RAISE NOTICE
        'BROAD 기준: %개 작품 이상',
        CEIL(
            cfg.df_population
            * cfg.broad_threshold
        );

END $$;


-- =====================================================
-- 4. 기존 사전 정확 일치 후보
--
-- 상태를 먼저 보존하고 허용 여부를 판단한다.
-- =====================================================

CREATE TEMP TABLE stage_mapping_raw AS

SELECT DISTINCT
    p.keyword_id,
    p.content_id,
    p.keyword_normalized,

    t.term_id,

    tc.concept_id,
    tc.mapping_method,
    tc.mapping_status,

    c.concept_label,
    c.concept_status,

    COALESCE(

        tc.mapping_method = 'SEED_1TO1'

        AND tc.mapping_status = 'PROVISIONAL'

        AND c.concept_status = 'SEED',

        false

    ) AS mapping_eligible

FROM stage_pass p

JOIN dictionary_v2.term t
    ON t.normalized_term = p.keyword_normalized

JOIN dictionary_v2.term_concept tc
    USING (term_id)

LEFT JOIN dictionary_v2.concept c
    USING (concept_id);


CREATE INDEX ON stage_mapping_raw(keyword_id);

ANALYZE stage_mapping_raw;


-- =====================================================
-- 5. 키워드별 매핑 상태
--
-- 허용 상태의 고유 concept_id 개수로 판단
-- =====================================================

CREATE TEMP TABLE stage_mapping_status AS

SELECT
    keyword_id,

    COUNT(DISTINCT concept_id)
        AS raw_concept_count,

    COUNT(DISTINCT concept_id) FILTER (
        WHERE mapping_eligible
    ) AS eligible_concept_count,

    JSONB_AGG(

        jsonb_build_object(
            'term_id', term_id,
            'concept_id', concept_id,
            'concept_label', concept_label,
            'mapping_method', mapping_method,
            'mapping_status', mapping_status,
            'concept_status', concept_status,
            'mapping_eligible', mapping_eligible
        )

        ORDER BY
            concept_id,
            term_id,
            mapping_method,
            mapping_status

    ) AS mapping_evidence

FROM stage_mapping_raw

GROUP BY keyword_id;


ALTER TABLE stage_mapping_status
ADD PRIMARY KEY (keyword_id);


-- =====================================================
-- 6. 유효한 단일 개념 매핑만 채택
--
-- 같은 개념에 여러 근거가 있더라도
-- 복수 개념 매핑으로 간주하지 않는다.
-- =====================================================

CREATE TEMP TABLE stage_mapped AS

SELECT
    p.keyword_id,
    p.content_id,
    p.keyword_normalized,

    p.source_weight,
    p.source_isbns,

    m.concept_id,

    s.mapping_evidence

FROM stage_pass p

JOIN stage_mapping_status s
    USING (keyword_id)

JOIN (

    SELECT DISTINCT
        keyword_id,
        concept_id

    FROM stage_mapping_raw

    WHERE mapping_eligible

) m USING (keyword_id)

WHERE s.eligible_concept_count = 1;


ALTER TABLE stage_mapped
ADD PRIMARY KEY (keyword_id);

CREATE INDEX ON stage_mapped(
    content_id,
    concept_id
);

ANALYZE stage_mapped;


-- =====================================================
-- 7. 미매핑 및 보류 키워드
--
-- 원본 키워드와 후보 근거는 모두 보존
-- =====================================================

CREATE TEMP TABLE stage_unmatched AS

SELECT
    p.*,

    COALESCE(
        s.raw_concept_count,
        0
    ) AS raw_concept_count,

    COALESCE(
        s.eligible_concept_count,
        0
    ) AS eligible_concept_count,

    COALESCE(
        s.mapping_evidence,
        '[]'::jsonb
    ) AS mapping_evidence,

    CASE

        WHEN s.keyword_id IS NULL
            THEN 'UNMATCHED'

        WHEN s.eligible_concept_count = 0
            THEN 'HOLD_MAPPING_STATUS'

        WHEN s.eligible_concept_count > 1
            THEN 'HOLD_AMBIGUOUS'

    END AS status,

    'book-concept-selection-v1'::text
        AS rule_version

FROM stage_pass p

LEFT JOIN stage_mapping_status s
    USING (keyword_id)

WHERE COALESCE(
    s.eligible_concept_count,
    0
) <> 1;


ALTER TABLE stage_unmatched
ADD PRIMARY KEY (keyword_id);


-- =====================================================
-- 8. 매핑 및 보류 결과 검증
-- =====================================================

DO $$
DECLARE
    input_count bigint;
    mapped_count bigint;
    unmatched_count bigint;
    invalid_count bigint;
BEGIN

    SELECT input_keywords
    INTO input_count
    FROM stage_config;

    SELECT COUNT(*)
    INTO mapped_count
    FROM stage_mapped;

    SELECT COUNT(*)
    INTO unmatched_count
    FROM stage_unmatched;

    IF mapped_count + unmatched_count
       <> input_count THEN

        RAISE EXCEPTION
            '매핑/보류 키워드 근거 손실';

    END IF;


    SELECT COUNT(*)
    INTO invalid_count

    FROM stage_mapped m

    JOIN stage_unmatched u
        USING (keyword_id);

    IF invalid_count <> 0 THEN

        RAISE EXCEPTION
            '매핑 및 보류 키워드 중복';

    END IF;


    SELECT COUNT(*)
    INTO invalid_count

    FROM stage_mapped m

    LEFT JOIN dictionary_v2.concept_role_v3 r
        USING (concept_id)

    WHERE r.concept_id IS NULL;

    IF invalid_count <> 0 THEN

        RAISE EXCEPTION
            '개념 역할 누락: %',
            invalid_count;

    END IF;


    RAISE NOTICE
        '유효한 단일 개념 매핑: %',
        mapped_count;

    RAISE NOTICE
        '미매핑 및 보류 키워드: %',
        unmatched_count;

    IF mapped_count <> 378506 THEN

        RAISE WARNING
            '이전 스냅샷 매핑 수와 차이: %',
            mapped_count - 378506;

    END IF;

    RAISE NOTICE
        '매핑 및 보류 근거 보존: PASS';

    RAISE NOTICE
        '개념 역할 누락: 0 | PASS';

END $$;


-- =====================================================
-- 9. 작품 - 개념 단위 통합
--
-- 동일 개념에 여러 키워드가 있으면 MAX 사용
-- =====================================================

CREATE TEMP TABLE stage_concept AS

SELECT
    m.content_id,
    m.concept_id,

    MAX(m.source_weight)
        AS source_weight,

    COUNT(DISTINCT m.keyword_id)
        AS keyword_count,

    JSONB_AGG(

        jsonb_build_object(
            'keyword_id', m.keyword_id,
            'keyword', m.keyword_normalized,
            'weight', m.source_weight,
            'source_isbns', m.source_isbns,
            'mapping_evidence', m.mapping_evidence
        )

        ORDER BY
            m.source_weight DESC NULLS LAST,
            m.keyword_id

    ) AS evidence

FROM stage_mapped m

GROUP BY
    m.content_id,
    m.concept_id;


ALTER TABLE stage_concept
ADD PRIMARY KEY (
    content_id,
    concept_id
);

CREATE INDEX ON stage_concept(concept_id);

ANALYZE stage_concept;


-- =====================================================
-- 10. 개념별 Document Frequency
--
-- 모집단은 stage_config에서 가져온다.
-- =====================================================

CREATE TEMP TABLE stage_df AS

SELECT
    s.concept_id,

    COUNT(*) AS document_frequency,

    COUNT(*)::numeric
        / cfg.df_population AS df_ratio,

    (
        COUNT(*)::numeric
            / cfg.df_population
            >= cfg.broad_threshold
    ) AS is_broad

FROM stage_concept s

CROSS JOIN stage_config cfg

GROUP BY
    s.concept_id,
    cfg.df_population,
    cfg.broad_threshold;


ALTER TABLE stage_df
ADD PRIMARY KEY (concept_id);


-- =====================================================
-- 11. 역할 및 탐색 후보 분류
-- =====================================================

CREATE TEMP TABLE stage_classified AS

SELECT
    s.content_id,
    s.concept_id,

    c.concept_label,
    c.concept_type,
    c.concept_status,

    r.search_role,
    r.short_term_risk,

    s.source_weight,
    s.keyword_count,
    s.evidence,

    df.document_frequency,
    df.df_ratio,
    df.is_broad,

    CASE

        WHEN r.search_role = 'GENERIC'
            THEN 'GENERIC'

        WHEN r.search_role = 'FORM'
            THEN 'FORMAT_ONLY'

        WHEN r.search_role = 'TONE'
            THEN 'TONE_ONLY'

        WHEN r.search_role = 'SETTING'
            THEN 'SETTING_ASSOCIATION'

        WHEN r.search_role = 'TOPIC'
             AND df.is_broad
            THEN 'BROAD'

        WHEN r.search_role = 'TOPIC'
            THEN 'TOPIC_CANDIDATE'

        ELSE 'UNKNOWN_ROLE'

    END AS concept_class

FROM stage_concept s

JOIN dictionary_v2.concept c
    USING (concept_id)

JOIN dictionary_v2.concept_role_v3 r
    USING (concept_id)

JOIN stage_df df
    USING (concept_id);


ANALYZE stage_classified;


-- =====================================================
-- 12. 작품별 일반 탐색 개념 순위
--
-- 원본 weight 내림차순
-- 동점이면 DF가 낮은 개념 우선
-- =====================================================

CREATE TEMP TABLE stage_rank AS

SELECT
    content_id,
    concept_id,

    ROW_NUMBER() OVER (

        PARTITION BY content_id

        ORDER BY
            source_weight DESC NULLS LAST,
            document_frequency ASC,
            concept_id ASC

    ) AS topic_rank

FROM stage_classified

WHERE concept_class = 'TOPIC_CANDIDATE';


ALTER TABLE stage_rank
ADD PRIMARY KEY (
    content_id,
    concept_id
);


-- =====================================================
-- 13. 최종 개념 선별
-- =====================================================

CREATE TEMP TABLE stage_decision AS

SELECT
    c.*,

    r.topic_rank,

    CASE

        WHEN c.concept_class = 'TOPIC_CANDIDATE'
             AND r.topic_rank <= cfg.max_topics
            THEN 'SELECTED'

        WHEN c.concept_class = 'TOPIC_CANDIDATE'
            THEN 'HOLD_RANK'

        ELSE c.concept_class

    END AS decision,

    COALESCE(

        c.concept_class = 'TOPIC_CANDIDATE'

        AND r.topic_rank <= cfg.max_topics,

        false

    ) AS general_traversal_eligible,

    -- 도서 키워드로 실제 시대 배경을 확정하지 않음
    false AS setting_filter_eligible,

    'PROVISIONAL'::text AS relation_status,

    'data4library'::text AS source,

    cfg.df_population,
    cfg.broad_threshold,
    cfg.max_topics,

    cfg.keyword_rule_version,
    cfg.rule_version

FROM stage_classified c

CROSS JOIN stage_config cfg

LEFT JOIN stage_rank r
    ON r.content_id = c.content_id
   AND r.concept_id = c.concept_id;


ALTER TABLE stage_decision
ADD PRIMARY KEY (
    content_id,
    concept_id
);


-- =====================================================
-- 14. 최종 선별 정책 검증
-- =====================================================

DO $$
DECLARE
    matched_count bigint;
    evidence_count bigint;
    invalid_count bigint;
    candidate_count bigint;
BEGIN

    SELECT COUNT(*)
    INTO matched_count
    FROM stage_mapped;

    SELECT COALESCE(SUM(keyword_count), 0)
    INTO evidence_count
    FROM stage_decision;

    IF matched_count <> evidence_count THEN

        RAISE EXCEPTION
            '개념 통합 과정에서 키워드 근거 손실';

    END IF;


    SELECT COUNT(*)
    INTO candidate_count
    FROM stage_concept;

    IF candidate_count <> (
        SELECT COUNT(*)
        FROM stage_decision
    ) THEN

        RAISE EXCEPTION
            '개념 판정 누락';

    END IF;


    SELECT COUNT(*)
    INTO invalid_count

    FROM stage_decision

    WHERE concept_class = 'UNKNOWN_ROLE'

       OR setting_filter_eligible

       OR general_traversal_eligible
          IS DISTINCT FROM
          (decision = 'SELECTED')

       OR (

           general_traversal_eligible

           AND (

               search_role <> 'TOPIC'

               OR is_broad

               OR topic_rank IS NULL

               OR topic_rank > max_topics

           )

       );

    IF invalid_count <> 0 THEN

        RAISE EXCEPTION
            '선별 정책 위반: %',
            invalid_count;

    END IF;


    SELECT COUNT(*)
    INTO invalid_count

    FROM (

        SELECT content_id

        FROM stage_decision

        WHERE general_traversal_eligible

        GROUP BY content_id

        HAVING COUNT(*) > 10

    ) q;

    IF invalid_count <> 0 THEN

        RAISE EXCEPTION
            '작품별 최대 개념 수 위반';

    END IF;


    SELECT COUNT(*)
    INTO invalid_count

    FROM stage_decision d

    LEFT JOIN public.content c
        USING (content_id)

    LEFT JOIN dictionary_v2.concept k
        USING (concept_id)

    WHERE c.content_id IS NULL

       OR c.content_type
            IS DISTINCT FROM 'book'

       OR c.merge_status
            IS DISTINCT FROM 'ACTIVE'

       OR k.concept_id IS NULL

       OR k.concept_status
            IS DISTINCT FROM 'SEED';

    IF invalid_count <> 0 THEN

        RAISE EXCEPTION
            '작품 또는 개념 참조 오류: %',
            invalid_count;

    END IF;


    RAISE NOTICE
        '고유 작품-개념: %',
        candidate_count;

    RAISE NOTICE
        '키워드 근거 보존: PASS';

    RAISE NOTICE
        '작품 및 개념 참조: PASS';

    RAISE NOTICE
        '선별 정책 검증: PASS';

    RAISE NOTICE
        '작품당 최대 개념 수: PASS';

    RAISE NOTICE
        '시대 배경 필터 노출: 0 | PASS';

END $$;


-- =====================================================
-- 15. 판정 테이블 생성
--
-- 원본 테이블에는 변경 없음
-- =====================================================

CREATE TABLE IF NOT EXISTS
    dictionary_v2.book_concept_decision_v1 (

    LIKE stage_decision INCLUDING ALL

);


CREATE TABLE IF NOT EXISTS
    dictionary_v2.book_unmatched_term_v1 (

    LIKE stage_unmatched INCLUDING ALL

);


-- 다른 정책의 기존 결과는 삭제하지 않음

DO $$
BEGIN

    IF EXISTS (

        SELECT 1

        FROM dictionary_v2.book_concept_decision_v1

        WHERE rule_version IS DISTINCT FROM
            'book-concept-selection-v1'

    ) OR EXISTS (

        SELECT 1

        FROM dictionary_v2.book_unmatched_term_v1

        WHERE rule_version IS DISTINCT FROM
            'book-concept-selection-v1'

    ) THEN

        RAISE EXCEPTION
            '기존 정책 버전 불일치';

    END IF;

END $$;


DELETE FROM dictionary_v2.book_concept_decision_v1

WHERE rule_version = 'book-concept-selection-v1';


INSERT INTO dictionary_v2.book_concept_decision_v1

SELECT * FROM stage_decision;


DELETE FROM dictionary_v2.book_unmatched_term_v1

WHERE rule_version = 'book-concept-selection-v1';


INSERT INTO dictionary_v2.book_unmatched_term_v1

SELECT * FROM stage_unmatched;


CREATE INDEX IF NOT EXISTS
    idx_book_concept_decision_concept_v1

ON dictionary_v2.book_concept_decision_v1 (
    concept_id
);


CREATE INDEX IF NOT EXISTS
    idx_book_concept_decision_selected_v1

ON dictionary_v2.book_concept_decision_v1 (
    concept_id,
    content_id
)

WHERE general_traversal_eligible;


CREATE INDEX IF NOT EXISTS
    idx_book_unmatched_term_keyword_v1

ON dictionary_v2.book_unmatched_term_v1 (
    keyword_normalized
);


ANALYZE dictionary_v2.book_concept_decision_v1;

ANALYZE dictionary_v2.book_unmatched_term_v1;


-- =====================================================
-- 16. 실제 적재 결과 검증
-- =====================================================

DO $$
BEGIN

    IF (

        SELECT COUNT(*)

        FROM dictionary_v2.book_concept_decision_v1

    ) <> (

        SELECT COUNT(*)

        FROM stage_decision

    ) THEN

        RAISE EXCEPTION
            '개념 판정 적재 건수 불일치';

    END IF;


    IF (

        SELECT COUNT(*)

        FROM dictionary_v2.book_unmatched_term_v1

    ) <> (

        SELECT COUNT(*)

        FROM stage_unmatched

    ) THEN

        RAISE EXCEPTION
            '미매핑 키워드 적재 건수 불일치';

    END IF;

    RAISE NOTICE
        '최종 판정 테이블 적재: PASS';

END $$;


-- =====================================================
-- 17. 매핑 상태 요약
-- =====================================================

\echo '=== 키워드 매핑 상태 ==='

SELECT
    'MAPPED' AS status,

    COUNT(*) AS links,

    COUNT(DISTINCT content_id) AS works,

    COUNT(DISTINCT keyword_normalized)
        AS unique_terms

FROM stage_mapped

UNION ALL

SELECT
    status,

    COUNT(*) AS links,

    COUNT(DISTINCT content_id) AS works,

    COUNT(DISTINCT keyword_normalized)
        AS unique_terms

FROM dictionary_v2.book_unmatched_term_v1

GROUP BY status

ORDER BY links DESC;


-- =====================================================
-- 18. 개념 선별 현황
-- =====================================================

\echo '=== 개념 선별 결과 ==='

SELECT
    decision,

    COUNT(*) AS links,

    COUNT(DISTINCT content_id) AS works,

    COUNT(DISTINCT concept_id) AS concepts

FROM dictionary_v2.book_concept_decision_v1

GROUP BY decision

ORDER BY links DESC;


-- =====================================================
-- 19. 작품별 개념 수
-- =====================================================

CREATE TEMP TABLE stage_work_counts AS

SELECT
    p.content_id,

    COUNT(d.concept_id)
        AS selected_count

FROM (

    SELECT DISTINCT content_id

    FROM stage_pass

) p

LEFT JOIN dictionary_v2.book_concept_decision_v1 d

    ON d.content_id = p.content_id

   AND d.general_traversal_eligible

GROUP BY p.content_id;


\echo '=== 작품별 SELECTED 개념 수 ==='

SELECT
    COUNT(*) AS keyword_works,

    COUNT(*) FILTER (
        WHERE selected_count > 0
    ) AS selected_works,

    COUNT(*) FILTER (
        WHERE selected_count = 0
    ) AS no_selected_works,

    SUM(selected_count) AS total_links,

    ROUND(
        AVG(selected_count), 2
    ) AS avg_all_keyword_works,

    ROUND(

        AVG(selected_count) FILTER (
            WHERE selected_count > 0
        ),

        2

    ) AS avg_selected_works,

    MIN(selected_count) AS min_count,

    MAX(selected_count) AS max_count

FROM stage_work_counts;


\echo '=== 개념 개수별 작품 분포 ==='

SELECT
    selected_count,
    COUNT(*) AS works

FROM stage_work_counts

GROUP BY selected_count

ORDER BY selected_count;


-- =====================================================
-- 20. BROAD 개념
-- =====================================================

\echo '=== BROAD 개념 상위 30개 ==='

SELECT
    concept_id,
    concept_label,

    MAX(document_frequency) AS df,

    ROUND(
        MAX(df_ratio) * 100,
        2
    ) AS df_percent

FROM dictionary_v2.book_concept_decision_v1

WHERE decision = 'BROAD'

GROUP BY
    concept_id,
    concept_label

ORDER BY df DESC, concept_id

LIMIT 30;


-- =====================================================
-- 21. 최종 탐색 개념의 허브 현황
-- =====================================================

\echo '=== SELECTED 개념 상위 20개 ==='

SELECT
    concept_id,
    concept_label,

    COUNT(*) AS selected_works,

    MAX(document_frequency) AS original_df,

    ROUND(
        MAX(df_ratio) * 100,
        2
    ) AS original_df_percent,

    ROUND(

        COUNT(*)::numeric
            / MAX(df_population) * 100,

        2

    ) AS selected_df_percent

FROM dictionary_v2.book_concept_decision_v1

WHERE general_traversal_eligible

GROUP BY
    concept_id,
    concept_label

ORDER BY selected_works DESC, concept_id

LIMIT 20;


-- =====================================================
-- 22. 대표 도서별 최종 선택 개념
--
-- 선택된 개념이 없는 작품도 출력
-- =====================================================

\echo '=== 대표 도서 최종 개념 ==='

SELECT
    c.content_id,
    c.title,

    COUNT(d.concept_id) AS selected_count,

    COALESCE(

        STRING_AGG(

            d.concept_label

            || ' ('

            || COALESCE(
                d.source_weight::text,
                'NULL'
            )

            || ')',

            ', '

            ORDER BY d.topic_rank

        ),

        '[선택 개념 없음]'

    ) AS selected_concepts

FROM public.content c

LEFT JOIN dictionary_v2.book_concept_decision_v1 d

    ON d.content_id = c.content_id

   AND d.general_traversal_eligible

WHERE c.content_type = 'book'

  AND c.merge_status = 'ACTIVE'

  AND (

      c.content_id IN (
          85992,
          87648,
          86451,
          87457,
          86705,
          91359,
          112181,
          112619,
          95588
      )

      OR c.title ~
          '^(1984|동물 *농장)([[:space:]:=\\(\\[]|$)'

  )

GROUP BY
    c.content_id,
    c.title

ORDER BY c.title, c.content_id;


-- =====================================================
-- 23. 대표 도서의 보류 개념 확인
-- =====================================================

\echo '=== 대표 도서 보류 개념 ==='

SELECT
    d.content_id,
    c.title,
    d.decision,

    STRING_AGG(

        d.concept_label,

        ', '

        ORDER BY
            d.source_weight DESC NULLS LAST,
            d.concept_id

    ) AS concepts

FROM dictionary_v2.book_concept_decision_v1 d

JOIN public.content c
    USING (content_id)

WHERE NOT d.general_traversal_eligible

  AND d.content_id IN (
      85992,
      86451,
      86705,
      112181,
      112619,
      95588
  )

GROUP BY
    d.content_id,
    c.title,
    d.decision

ORDER BY
    d.content_id,
    d.decision;


-- =====================================================
-- 24. 미매핑 사전 확장 후보 현황
-- =====================================================

\echo '=== 미매핑 키워드 상위 30개 ==='

SELECT
    keyword_normalized,

    COUNT(DISTINCT content_id) AS works,

    MAX(source_weight) AS max_weight

FROM dictionary_v2.book_unmatched_term_v1

WHERE status = 'UNMATCHED'

GROUP BY keyword_normalized

ORDER BY works DESC, keyword_normalized

LIMIT 30;


-- =====================================================
-- 25. 상태 및 복수 매핑 보류 확인
-- =====================================================

\echo '=== 매핑 보류 사례 ==='

SELECT
    content_id,
    keyword_normalized,
    status,
    raw_concept_count,
    eligible_concept_count,
    mapping_evidence

FROM dictionary_v2.book_unmatched_term_v1

WHERE status IN (
    'HOLD_MAPPING_STATUS',
    'HOLD_AMBIGUOUS'
)

ORDER BY
    status,
    content_id,
    keyword_id

LIMIT 20;


-- =====================================================
-- 26. 기존 영화·드라마 관계 보존 확인
-- =====================================================

\echo '=== 기존 content_concept_v1 현황 ==='

SELECT
    content_type,
    COUNT(*) AS links

FROM dictionary_v2.content_concept_v1

GROUP BY content_type

ORDER BY content_type;


DO $$
BEGIN

    IF (

        SELECT COUNT(*)

        FROM dictionary_v2.content_concept_v1

        WHERE content_type = 'movie'

    ) <> 112826 THEN

        RAISE EXCEPTION
            '기존 영화 개념 관계 수 불일치';

    END IF;


    IF (

        SELECT COUNT(*)

        FROM dictionary_v2.content_concept_v1

        WHERE content_type = 'tv'

    ) <> 12084 THEN

        RAISE EXCEPTION
            '기존 드라마 개념 관계 수 불일치';

    END IF;


    IF EXISTS (

        SELECT 1

        FROM dictionary_v2.content_concept_v1 cc

        JOIN public.content c
            USING (content_id)

        WHERE c.content_type = 'book'

    ) THEN

        RAISE EXCEPTION
            '기존 관계 테이블에 도서 연결 존재';

    END IF;

    RAISE NOTICE
        '기존 영화·드라마 관계 보존: PASS';

END $$;


-- =====================================================
-- 27. COMMIT / DRY RUN
-- =====================================================

\if :apply

COMMIT;

\echo '[COMMIT 완료]'

\else

ROLLBACK;

\echo '[DRY RUN 완료 - 전체 ROLLBACK]'

\endif
