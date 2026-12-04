BEGIN ISOLATION LEVEL REPEATABLE READ;

SET LOCAL lock_timeout = '5s';


-- =====================================================
-- 1. 실행 환경 및 최종 판정 검증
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

    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.book_concept_decision_v1
    ) <> 378506 THEN
        RAISE EXCEPTION '기존 개념 판정 수 불일치';
    END IF;

    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.book_concept_selection_v2
    ) <> 378506 THEN
        RAISE EXCEPTION '최종 선별 판정 수 불일치';
    END IF;

    IF EXISTS (

        SELECT 1

        FROM dictionary_v2.book_concept_decision_v1 d

        FULL JOIN
            dictionary_v2.book_concept_selection_v2 s

            USING (content_id, concept_id)

        WHERE d.content_id IS NULL
           OR s.content_id IS NULL

           OR d.rule_version IS DISTINCT FROM
                'book-concept-selection-v1'

           OR s.rule_version IS DISTINCT FROM
                'book-concept-selection-v2'

           OR s.previous_decision IS DISTINCT FROM
                d.decision

    ) THEN

        RAISE EXCEPTION '기존 매핑과 최종 선별 불일치';

    END IF;

    RAISE NOTICE '최종 판정 스냅샷: PASS';

END $$;


-- =====================================================
-- 2. 도서 일반 탐색 관계 VIEW
--
-- 반드시 v2 최종 판정을 사용한다.
-- =====================================================

CREATE OR REPLACE VIEW
    dictionary_v2.book_concept_service_v1 AS

SELECT

    s.content_id,
    s.concept_id,

    c.content_type,

    k.concept_label,
    k.concept_type,

    r.search_role,
    r.short_term_risk,

    d.source,

    s.relation_status,

    d.source_weight,
    s.isbn_count,
    d.keyword_count,

    d.document_frequency,
    d.df_ratio,

    s.topic_rank,

    s.general_traversal_eligible,
    s.setting_filter_eligible,

    d.keyword_rule_version,

    s.rule_version

FROM dictionary_v2.book_concept_selection_v2 s

JOIN dictionary_v2.book_concept_decision_v1 d
    USING (content_id, concept_id)

JOIN public.content c
    USING (content_id)

JOIN dictionary_v2.concept k
    USING (concept_id)

JOIN dictionary_v2.concept_role_v3 r
    USING (concept_id)

WHERE c.content_type = 'book'
  AND c.merge_status = 'ACTIVE'

  AND k.concept_status = 'SEED'

  AND r.search_role = 'TOPIC'

  AND s.rule_version = 'book-concept-selection-v2'

  AND s.decision = 'SELECTED'

  AND s.general_traversal_eligible

  AND NOT s.setting_filter_eligible

  AND NOT d.is_broad

  AND s.topic_rank BETWEEN 1 AND 10;


-- =====================================================
-- 3. 도서 시대 관련 정보 VIEW
--
-- 실제 작품 배경 관계가 아니다.
-- SET_IN이나 시대 배경 필터에 사용하지 않는다.
-- =====================================================

CREATE OR REPLACE VIEW
    dictionary_v2.book_concept_setting_association_v1 AS

SELECT

    s.content_id,
    s.concept_id,

    c.content_type,

    k.concept_label,

    r.search_role,

    d.source,

    d.source_weight,
    s.isbn_count,

    'SETTING_ASSOCIATION'::text
        AS relation_type,

    'UNSPECIFIED'::text
        AS content_role,

    s.relation_status,

    false AS general_traversal_eligible,

    false AS setting_filter_eligible,

    false AS graph_export_eligible,

    s.rule_version

FROM dictionary_v2.book_concept_selection_v2 s

JOIN dictionary_v2.book_concept_decision_v1 d
    USING (content_id, concept_id)

JOIN public.content c
    USING (content_id)

JOIN dictionary_v2.concept k
    USING (concept_id)

JOIN dictionary_v2.concept_role_v3 r
    USING (concept_id)

WHERE c.content_type = 'book'
  AND c.merge_status = 'ACTIVE'

  AND k.concept_status = 'SEED'

  AND r.search_role = 'SETTING'

  AND s.rule_version = 'book-concept-selection-v2'

  AND s.decision = 'SETTING_ASSOCIATION';


-- =====================================================
-- 4. 영화·드라마·도서 통합 개념 VIEW
--
-- 물리적 원본 테이블은 변경하지 않는다.
-- 작품 유형별 출처와 정책을 구분한다.
-- =====================================================

CREATE OR REPLACE VIEW
    dictionary_v2.v_content_concept_catalogue_v1 AS

-- 영화 및 드라마

SELECT

    cc.content_id,
    cc.concept_id,

    c.content_type,

    k.concept_label,
    k.concept_type,

    r.search_role,
    r.short_term_risk,

    'keyword_dictionary'::text
        AS source,

    'PROVISIONAL'::text
        AS relation_status,

    'content_concept_v1'::text
        AS source_layer,

    NULL::numeric
        AS source_weight,

    NULL::bigint
        AS isbn_count,

    NULL::bigint
        AS document_frequency,

    NULL::numeric
        AS df_ratio,

    NULL::bigint
        AS topic_rank,

    (r.search_role = 'TOPIC')
        AS general_traversal_eligible,

    false AS setting_filter_eligible

FROM dictionary_v2.content_concept_v1 cc

JOIN public.content c
    USING (content_id)

JOIN dictionary_v2.concept k
    USING (concept_id)

JOIN dictionary_v2.concept_role_v3 r
    USING (concept_id)

WHERE c.content_type IN ('movie', 'tv')
  AND c.merge_status = 'ACTIVE'


UNION ALL


-- 도서

SELECT

    b.content_id,
    b.concept_id,

    b.content_type,

    b.concept_label,
    b.concept_type,

    b.search_role,
    b.short_term_risk,

    b.source,

    b.relation_status,

    'book_concept_selection_v2'::text
        AS source_layer,

    b.source_weight,
    b.isbn_count,

    b.document_frequency,
    b.df_ratio,

    b.topic_rank,

    b.general_traversal_eligible,
    b.setting_filter_eligible

FROM dictionary_v2.book_concept_service_v1 b;


-- =====================================================
-- 5. 서비스 VIEW 검증
-- =====================================================

DO $$
DECLARE
    bad bigint;
BEGIN

    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.book_concept_service_v1
    ) <> 181904 THEN
        RAISE EXCEPTION '도서 서비스 관계 수 불일치';
    END IF;


    IF (
        SELECT COUNT(DISTINCT content_id)
        FROM dictionary_v2.book_concept_service_v1
    ) <> 19231 THEN
        RAISE EXCEPTION '도서 서비스 작품 수 불일치';
    END IF;


    IF (
        SELECT COUNT(DISTINCT concept_id)
        FROM dictionary_v2.book_concept_service_v1
    ) <> 7304 THEN
        RAISE EXCEPTION '도서 서비스 개념 수 불일치';
    END IF;


    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.book_concept_setting_association_v1
    ) <> 2575 THEN
        RAISE EXCEPTION '도서 시대 관련 정보 수 불일치';
    END IF;


    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.v_content_concept_catalogue_v1
    ) <> 306814 THEN
        RAISE EXCEPTION '통합 개념 관계 수 불일치';
    END IF;


    SELECT COUNT(*)
    INTO bad

    FROM (

        SELECT
            content_id,
            concept_id

        FROM dictionary_v2.v_content_concept_catalogue_v1

        GROUP BY
            content_id,
            concept_id

        HAVING COUNT(*) > 1

    ) q;

    IF bad <> 0 THEN
        RAISE EXCEPTION '통합 관계 중복: %', bad;
    END IF;


    IF EXISTS (

        SELECT 1

        FROM dictionary_v2.book_concept_service_v1

        WHERE search_role IS DISTINCT FROM 'TOPIC'

           OR source IS DISTINCT FROM 'data4library'

           OR relation_status IS DISTINCT FROM
                'PROVISIONAL'

           OR general_traversal_eligible
                IS DISTINCT FROM true

           OR setting_filter_eligible
                IS DISTINCT FROM false

           OR df_ratio >= 0.05

           OR topic_rank IS NULL

           OR topic_rank > 10

    ) THEN

        RAISE EXCEPTION '도서 탐색 정책 위반';

    END IF;


    IF EXISTS (

        SELECT 1

        FROM dictionary_v2.book_concept_setting_association_v1

        WHERE general_traversal_eligible
           OR setting_filter_eligible
           OR graph_export_eligible

    ) THEN

        RAISE EXCEPTION '시대 관련 정보의 잘못된 노출';

    END IF;


    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.v_content_concept_catalogue_v1
        WHERE content_type = 'movie'
    ) <> 112826

    OR (
        SELECT COUNT(*)
        FROM dictionary_v2.v_content_concept_catalogue_v1
        WHERE content_type = 'tv'
    ) <> 12084 THEN

        RAISE EXCEPTION '기존 영화·드라마 관계 수 불일치';

    END IF;


    RAISE NOTICE '도서 서비스 관계: PASS';
    RAISE NOTICE '도서 시대 관련 정보: PASS';
    RAISE NOTICE '통합 관계 중복: 0 | PASS';
    RAISE NOTICE '도서 일반 탐색 정책: PASS';
    RAISE NOTICE '시대 배경 필터 노출: 0 | PASS';
    RAISE NOTICE '기존 영화·드라마 관계: PASS';

END $$;


-- =====================================================
-- 6. 통합 작품-개념 관계 현황
-- =====================================================

\echo '=== 통합 작품-개념 관계 ==='

SELECT

    content_type,

    COUNT(*) AS links,

    COUNT(DISTINCT content_id) AS works,

    COUNT(DISTINCT concept_id) AS concepts,

    COUNT(*) FILTER (
        WHERE general_traversal_eligible
    ) AS general_links

FROM dictionary_v2.v_content_concept_catalogue_v1

GROUP BY content_type

ORDER BY content_type;


-- =====================================================
-- 7. 콘텐츠 유형 간 공통 탐색 개념
-- =====================================================

\echo '=== 콘텐츠 유형 간 공통 TOPIC 개념 ==='

WITH shared AS (

    SELECT

        concept_id,

        bool_or(content_type = 'movie')
            AS has_movie,

        bool_or(content_type = 'tv')
            AS has_tv,

        bool_or(content_type = 'book')
            AS has_book

    FROM dictionary_v2.v_content_concept_catalogue_v1

    WHERE general_traversal_eligible

    GROUP BY concept_id

)

SELECT

    COUNT(*) FILTER (
        WHERE has_movie AND has_book
    ) AS movie_book,

    COUNT(*) FILTER (
        WHERE has_tv AND has_book
    ) AS tv_book,

    COUNT(*) FILTER (
        WHERE has_movie AND has_tv AND has_book
    ) AS all_three,

    COUNT(*) FILTER (
        WHERE has_book
          AND NOT has_movie
          AND NOT has_tv
    ) AS book_only

FROM shared;


-- =====================================================
-- 8. 공통 개념별 콘텐츠 연결 현황
-- =====================================================

\echo '=== 공통 개념 탐색 사례 ==='

SELECT

    concept_id,
    concept_label,

    COUNT(*) FILTER (
        WHERE content_type = 'movie'
    ) AS movies,

    COUNT(*) FILTER (
        WHERE content_type = 'tv'
    ) AS dramas,

    COUNT(*) FILTER (
        WHERE content_type = 'book'
    ) AS books

FROM dictionary_v2.v_content_concept_catalogue_v1

WHERE general_traversal_eligible

  AND concept_label IN (

      '독재',
      '권력',
      '감시',
      '통제',
      '디스토피아',
      '사회주의',
      '철학',
      '전쟁',
      '진화',
      '유전자',
      '청춘',
      '내면',
      '고뇌'

  )

GROUP BY
    concept_id,
    concept_label

ORDER BY concept_label, concept_id;


-- =====================================================
-- 9. 시대 관련 정보 분리 결과
-- =====================================================

\echo '=== 도서 시대 관련 정보 ==='

SELECT

    COUNT(*) AS association_links,

    COUNT(DISTINCT content_id) AS works,

    COUNT(DISTINCT concept_id) AS concepts,

    COUNT(*) FILTER (
        WHERE setting_filter_eligible
    ) AS setting_filter_links,

    COUNT(*) FILTER (
        WHERE graph_export_eligible
    ) AS graph_export_links

FROM dictionary_v2.book_concept_setting_association_v1;


-- =====================================================
-- 10. COMMIT / DRY RUN
-- =====================================================

\if :apply

COMMIT;

\echo '[COMMIT 완료]'

\else

ROLLBACK;

\echo '[DRY RUN 완료 - 전체 ROLLBACK]'

\endif
