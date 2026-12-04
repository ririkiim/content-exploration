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

    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.book_concept_decision_v1
    ) <> 378506 THEN
        RAISE EXCEPTION '기존 개념 판정 수 불일치';
    END IF;

    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.book_concept_decision_v1
        WHERE general_traversal_eligible
    ) <> 182756 THEN
        RAISE EXCEPTION '기존 SELECTED 수 불일치';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM dictionary_v2.book_concept_decision_v1
        WHERE rule_version IS DISTINCT FROM
            'book-concept-selection-v1'
    ) THEN
        RAISE EXCEPTION '기존 판정 정책 불일치';
    END IF;

    RAISE NOTICE '기존 판정 스냅샷: PASS';

END $$;


-- =====================================================
-- 2. 도서 전용 메타 개념
-- =====================================================

CREATE TEMP TABLE stage_book_meta (
    concept_label text PRIMARY KEY
);

INSERT INTO stage_book_meta VALUES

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
    ('이름');


-- =====================================================
-- 3. 작품-개념별 고유 ISBN 수
--
-- 하나의 ISBN에 여러 키워드가 있어도
-- ISBN은 한 번만 계산
-- =====================================================

CREATE TEMP TABLE stage_isbn_support AS

SELECT

    d.content_id,
    d.concept_id,

    COUNT(DISTINCT isbn.value)
        AS isbn_count

FROM dictionary_v2.book_concept_decision_v1 d

CROSS JOIN LATERAL
    jsonb_array_elements(
        d.evidence
    ) AS ev(item)

CROSS JOIN LATERAL
    jsonb_array_elements_text(
        ev.item->'source_isbns'
    ) AS isbn(value)

GROUP BY
    d.content_id,
    d.concept_id;


ALTER TABLE stage_isbn_support
ADD PRIMARY KEY (
    content_id,
    concept_id
);

ANALYZE stage_isbn_support;


-- =====================================================
-- 4. ISBN 근거 검증
-- =====================================================

DO $$
DECLARE
    bad bigint;
BEGIN

    SELECT COUNT(*)
    INTO bad

    FROM dictionary_v2.book_concept_decision_v1 d

    LEFT JOIN stage_isbn_support s
        USING (content_id, concept_id)

    WHERE s.isbn_count IS NULL
       OR s.isbn_count < 1;

    IF bad <> 0 THEN

        RAISE EXCEPTION
            'ISBN 근거 누락: %', bad;

    END IF;


    WITH edition_counts AS (

        SELECT
            content_id,
            COUNT(DISTINCT isbn13) AS editions

        FROM public.book_edition

        GROUP BY content_id

    )

    SELECT COUNT(*)
    INTO bad

    FROM stage_isbn_support s

    LEFT JOIN edition_counts e
        USING (content_id)

    WHERE e.editions IS NULL
       OR s.isbn_count > e.editions;

    IF bad <> 0 THEN

        RAISE EXCEPTION
            'ISBN 근거 수 오류: %', bad;

    END IF;

    RAISE NOTICE 'ISBN 근거 검증: PASS';

END $$;


-- =====================================================
-- 5. 메타 개념 보류 및 기존 분류 유지
-- =====================================================

CREATE TEMP TABLE stage_classified AS

SELECT

    d.content_id,
    d.concept_id,

    s.isbn_count,

    d.source_weight,
    d.document_frequency,
    d.is_broad,
    d.search_role,

    d.decision AS previous_decision,

    CASE

        WHEN d.search_role = 'TOPIC'

             AND m.concept_label IS NOT NULL

            THEN 'HOLD_BOOK_META'

        ELSE d.concept_class

    END AS concept_class

FROM dictionary_v2.book_concept_decision_v1 d

JOIN stage_isbn_support s
    USING (content_id, concept_id)

LEFT JOIN stage_book_meta m

    ON m.concept_label =
        public.normalize_keyword(
            d.concept_label
        );


ALTER TABLE stage_classified
ADD PRIMARY KEY (
    content_id,
    concept_id
);

ANALYZE stage_classified;


-- =====================================================
-- 6. 전체 TOPIC 후보 순위 재계산
--
-- 기존 SELECTED만 대상으로 하지 않는다.
-- HOLD_RANK였던 개념도 다시 경쟁한다.
-- =====================================================

CREATE TEMP TABLE stage_rank AS

SELECT

    content_id,
    concept_id,

    ROW_NUMBER() OVER (

        PARTITION BY content_id

        ORDER BY
            source_weight DESC NULLS LAST,
            isbn_count DESC,
            document_frequency ASC,
            concept_id ASC

    ) AS topic_rank

FROM stage_classified

WHERE concept_class = 'TOPIC_CANDIDATE'

  AND NOT is_broad

  AND search_role = 'TOPIC';


ALTER TABLE stage_rank
ADD PRIMARY KEY (
    content_id,
    concept_id
);


-- =====================================================
-- 7. 최종 선별 결과
-- =====================================================

CREATE TEMP TABLE stage_selection AS

SELECT

    c.content_id,
    c.concept_id,

    c.isbn_count,

    c.previous_decision,
    c.concept_class,

    r.topic_rank,

    CASE

        WHEN c.concept_class = 'TOPIC_CANDIDATE'

             AND r.topic_rank <= 10

            THEN 'SELECTED'

        WHEN c.concept_class = 'TOPIC_CANDIDATE'

            THEN 'HOLD_RANK'

        ELSE c.concept_class

    END AS decision,

    COALESCE(

        c.concept_class = 'TOPIC_CANDIDATE'

        AND r.topic_rank <= 10,

        false

    ) AS general_traversal_eligible,

    false AS setting_filter_eligible,

    'PROVISIONAL'::text AS relation_status,

    'book-concept-selection-v2'::text
        AS rule_version

FROM stage_classified c

LEFT JOIN stage_rank r
    USING (content_id, concept_id);


ALTER TABLE stage_selection
ADD PRIMARY KEY (
    content_id,
    concept_id
);


-- =====================================================
-- 8. 최종 정책 검증
-- =====================================================

DO $$
DECLARE
    bad bigint;
BEGIN

    IF (
        SELECT COUNT(*)
        FROM stage_selection
    ) <> 378506 THEN

        RAISE EXCEPTION
            '개념 판정 누락';

    END IF;


    SELECT COUNT(*)
    INTO bad

    FROM stage_selection s

    JOIN dictionary_v2.book_concept_decision_v1 d
        USING (content_id, concept_id)

    WHERE s.setting_filter_eligible

       OR s.general_traversal_eligible
          IS DISTINCT FROM
          (s.decision = 'SELECTED')

       OR (

           s.general_traversal_eligible

           AND (

               d.search_role <> 'TOPIC'

               OR d.is_broad

               OR s.concept_class = 'HOLD_BOOK_META'

               OR s.topic_rank IS NULL

               OR s.topic_rank > 10

           )

       );

    IF bad <> 0 THEN

        RAISE EXCEPTION
            '선별 정책 위반: %', bad;

    END IF;


    SELECT COUNT(*)
    INTO bad

    FROM (

        SELECT content_id

        FROM stage_selection

        WHERE general_traversal_eligible

        GROUP BY content_id

        HAVING COUNT(*) > 10

    ) q;

    IF bad <> 0 THEN

        RAISE EXCEPTION
            '최대 개념 수 위반: %', bad;

    END IF;


    IF EXISTS (

        SELECT 1

        FROM dictionary_v2.content_concept_v1 cc

        JOIN public.content c
            USING (content_id)

        WHERE c.content_type = 'book'

    ) THEN

        RAISE EXCEPTION
            '기존 관계 테이블에 도서 존재';

    END IF;


    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.content_concept_v1
        WHERE content_type = 'movie'
    ) <> 112826

    OR (
        SELECT COUNT(*)
        FROM dictionary_v2.content_concept_v1
        WHERE content_type = 'tv'
    ) <> 12084 THEN

        RAISE EXCEPTION
            '기존 영화·드라마 관계 수 불일치';

    END IF;


    RAISE NOTICE '전체 판정 보존: PASS';
    RAISE NOTICE '일반 탐색 정책: PASS';
    RAISE NOTICE '작품별 최대 10개: PASS';
    RAISE NOTICE '시대 배경 필터 노출: 0 | PASS';
    RAISE NOTICE '기존 관계 테이블 보존: PASS';

END $$;


-- =====================================================
-- 9. 최종 선별 상태 저장
--
-- 기존 JSON evidence는 v1에 그대로 보존
-- v2에는 최종 판정과 순위만 저장
-- =====================================================

CREATE TABLE IF NOT EXISTS
    dictionary_v2.book_concept_selection_v2 (

    LIKE stage_selection INCLUDING ALL

);


DO $$
BEGIN

    IF EXISTS (

        SELECT 1

        FROM dictionary_v2.book_concept_selection_v2

        WHERE rule_version IS DISTINCT FROM
            'book-concept-selection-v2'

    ) THEN

        RAISE EXCEPTION
            '기존 선별 정책 불일치';

    END IF;

END $$;


DELETE FROM dictionary_v2.book_concept_selection_v2

WHERE rule_version = 'book-concept-selection-v2';


INSERT INTO dictionary_v2.book_concept_selection_v2

SELECT * FROM stage_selection;


CREATE INDEX IF NOT EXISTS
    idx_book_concept_selection_v2_concept

ON dictionary_v2.book_concept_selection_v2 (
    concept_id,
    content_id
)

WHERE general_traversal_eligible;


ANALYZE dictionary_v2.book_concept_selection_v2;


DO $$
BEGIN

    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.book_concept_selection_v2
    ) <> 378506 THEN

        RAISE EXCEPTION
            '최종 선별 적재 건수 불일치';

    END IF;

    RAISE NOTICE '최종 선별 적재: PASS';

END $$;


-- =====================================================
-- 10. 판정별 결과
-- =====================================================

\echo '=== 최종 개념 판정 ==='

SELECT

    decision,

    COUNT(*) AS links,

    COUNT(DISTINCT content_id) AS works,

    COUNT(DISTINCT concept_id) AS concepts

FROM stage_selection

GROUP BY decision

ORDER BY links DESC;


-- =====================================================
-- 11. 이전 정책과 변경 비교
-- =====================================================

\echo '=== SELECTED 변경 현황 ==='

SELECT

    COUNT(*) FILTER (

        WHERE previous_decision = 'SELECTED'

          AND decision = 'SELECTED'

    ) AS retained,

    COUNT(*) FILTER (

        WHERE previous_decision = 'SELECTED'

          AND decision <> 'SELECTED'

    ) AS removed,

    COUNT(*) FILTER (

        WHERE previous_decision <> 'SELECTED'

          AND decision = 'SELECTED'

    ) AS newly_selected,

    COUNT(*) FILTER (

        WHERE decision = 'SELECTED'

    ) AS final_selected

FROM stage_selection;


-- =====================================================
-- 12. 메타 개념 보류 내역
-- =====================================================

\echo '=== 도서 메타 개념 보류 ==='

SELECT

    d.concept_label,

    COUNT(*) AS held_links,

    COUNT(*) FILTER (

        WHERE s.previous_decision = 'SELECTED'

    ) AS previously_selected

FROM stage_selection s

JOIN dictionary_v2.book_concept_decision_v1 d
    USING (content_id, concept_id)

WHERE s.decision = 'HOLD_BOOK_META'

GROUP BY d.concept_label

ORDER BY held_links DESC;


-- =====================================================
-- 13. 작품별 최종 개념 수
-- =====================================================

\echo '=== 작품별 최종 개념 수 ==='

WITH keyword_works AS (

    SELECT DISTINCT content_id

    FROM dictionary_v2.book_keyword_decision_v1

    WHERE decision = 'PASS'

      AND rule_version = 'book-keyword-filter-v2'

),

counts AS (

    SELECT

        w.content_id,

        COUNT(s.concept_id) AS selected_count

    FROM keyword_works w

    LEFT JOIN stage_selection s

        ON s.content_id = w.content_id

       AND s.general_traversal_eligible

    GROUP BY w.content_id

)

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
    ) AS avg_selected,

    COUNT(*) FILTER (
        WHERE selected_count = 10
    ) AS max_count_works,

    MAX(selected_count) AS max_count

FROM counts;


-- =====================================================
-- 14. 복수 ISBN 근거 효과
-- =====================================================

\echo '=== SELECTED ISBN 근거 분포 ==='

SELECT

    isbn_count,

    COUNT(*) AS links,

    COUNT(DISTINCT content_id) AS works

FROM stage_selection

WHERE general_traversal_eligible

GROUP BY isbn_count

ORDER BY isbn_count;


-- =====================================================
-- 15. 최종 탐색 허브
-- =====================================================

\echo '=== SELECTED 개념 상위 20개 ==='

SELECT

    d.concept_label,

    COUNT(*) AS selected_works,

    MAX(d.document_frequency) AS original_df,

    ROUND(
        COUNT(*)::numeric
            / MAX(d.df_population) * 100,
        2
    ) AS selected_df_percent

FROM stage_selection s

JOIN dictionary_v2.book_concept_decision_v1 d
    USING (content_id, concept_id)

WHERE s.general_traversal_eligible

GROUP BY
    d.concept_id,
    d.concept_label

ORDER BY
    selected_works DESC,
    d.concept_id

LIMIT 20;


-- =====================================================
-- 16. 대표 도서 판본 수 및 최종 개념
-- =====================================================

\echo '=== 대표 도서 최종 개념 ==='

WITH editions AS (

    SELECT

        content_id,

        COUNT(DISTINCT isbn13)
            AS edition_count

    FROM public.book_edition

    GROUP BY content_id

)

SELECT

    c.content_id,
    c.title,

    e.edition_count,

    COUNT(s.concept_id) AS selected_count,

    COALESCE(

        STRING_AGG(

            d.concept_label

            || ' [w='

            || d.source_weight::text

            || ',isbn='

            || s.isbn_count::text

            || ']',

            ', '

            ORDER BY s.topic_rank

        ),

        '[선택 개념 없음]'

    ) AS concepts

FROM public.content c

JOIN editions e
    USING (content_id)

LEFT JOIN stage_selection s

    ON s.content_id = c.content_id

   AND s.general_traversal_eligible

LEFT JOIN dictionary_v2.book_concept_decision_v1 d

    ON d.content_id = s.content_id

   AND d.concept_id = s.concept_id

WHERE c.content_id IN (

    85992,
    87648,
    86451,
    87457,
    86705,
    91359,
    112181,
    112619,
    95588,
    87797,
    91938,
    100552

)

GROUP BY
    c.content_id,
    c.title,
    e.edition_count

ORDER BY c.title, c.content_id;


-- =====================================================
-- 17. 대표 작품의 순위 변경
-- =====================================================

\echo '=== 대표 도서 변경 개념 ==='

SELECT

    s.content_id,
    c.title,
    d.concept_label,

    d.source_weight,
    s.isbn_count,

    s.previous_decision,
    s.decision,

    s.topic_rank

FROM stage_selection s

JOIN dictionary_v2.book_concept_decision_v1 d
    USING (content_id, concept_id)

JOIN public.content c
    USING (content_id)

WHERE s.content_id IN (
    85992,
    87797,
    100552
)

  AND (

      s.previous_decision = 'SELECTED'

      OR s.decision = 'SELECTED'

  )

  AND s.previous_decision <> s.decision

ORDER BY

    s.content_id,

    s.topic_rank NULLS LAST,

    d.source_weight DESC,

    s.concept_id;


-- =====================================================
-- 18. COMMIT / DRY RUN
-- =====================================================

\if :apply

COMMIT;

\echo '[COMMIT 완료]'

\else

ROLLBACK;

\echo '[DRY RUN 완료 - 전체 ROLLBACK]'

\endif
