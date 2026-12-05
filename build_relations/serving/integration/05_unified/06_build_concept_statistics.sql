BEGIN;

SET LOCAL statement_timeout = '180s';

\pset pager off
\timing on


CREATE VIEW serving_v2.concept_statistics AS

WITH corpus AS (

    SELECT

        COUNT(*) AS corpus_size

    FROM serving_v1.content

),

base_df AS (

    SELECT

        concept_id,

        COUNT(DISTINCT content_id) AS df

    FROM serving_v1.content_concept

    WHERE traversal_eligible

    GROUP BY concept_id

),

integrated_df AS (

    SELECT

        target_key AS concept_key,

        COUNT(DISTINCT source_key) AS df

    FROM serving_v2.edge

    WHERE edge_group = 'CONTENT_CONCEPT'

      AND general_semantic_eligible

    GROUP BY target_key

),

statistics AS (

    SELECT

        c.concept_id,

        c.concept_key,

        c.concept_label,

        c.search_role,

        n.corpus_size,

        COALESCE(b.df, 0)::bigint
            AS old_df,

        COALESCE(i.df, 0)::bigint
            AS document_frequency

    FROM serving_v1.concept c

    CROSS JOIN corpus n

    LEFT JOIN base_df b
      ON b.concept_id = c.concept_id

    LEFT JOIN integrated_df i
      ON i.concept_key = c.concept_key

),

scores AS (

    SELECT

        *,

        document_frequency - old_df
            AS df_delta,

        LN(

            (corpus_size + 1.0)

            / (old_df + 1.0)

        ) AS old_idf,

        LN(

            (corpus_size + 1.0)

            / (document_frequency + 1.0)

        ) AS idf,

        document_frequency::numeric

            / NULLIF(corpus_size, 0)

            AS df_ratio

    FROM statistics

)

SELECT

    *,

    idf - old_idf AS idf_delta,

    'concept-statistics-v2'::text
        AS policy_version

FROM scores;


-- 검증 및 결과 출력용 임시 스냅샷
-- 동일 VIEW의 반복 계산 방지

CREATE TEMP TABLE concept_statistics_check
ON COMMIT DROP
AS

SELECT *
FROM serving_v2.concept_statistics;


\echo '=== 1. 통합 DF 및 IDF 현황 ==='

SELECT

    COUNT(*) AS total_concepts,

    MAX(corpus_size) AS corpus_size,

    SUM(old_df) AS old_memberships,

    SUM(document_frequency)
        AS integrated_memberships,

    SUM(df_delta)
        AS added_memberships,

    COUNT(*) FILTER (
        WHERE old_df > 0
    ) AS old_active_concepts,

    COUNT(*) FILTER (
        WHERE document_frequency > 0
    ) AS integrated_active_concepts,

    COUNT(*) FILTER (
        WHERE df_delta > 0
    ) AS increased_df_concepts,

    COUNT(*) FILTER (
        WHERE df_delta < 0
    ) AS decreased_df_concepts

FROM concept_statistics_check;


\echo '=== 2. 개념 역할별 통계 ==='

SELECT

    search_role,

    COUNT(*) AS concepts,

    SUM(old_df) AS old_memberships,

    SUM(document_frequency)
        AS integrated_memberships,

    SUM(df_delta) AS added_memberships,

    COUNT(*) FILTER (
        WHERE df_delta > 0
    ) AS changed_concepts

FROM concept_statistics_check

GROUP BY search_role

ORDER BY added_memberships DESC;


\echo '=== 3. DF 증가 상위 30개 개념 ==='

SELECT

    concept_label,

    search_role,

    old_df,

    document_frequency AS new_df,

    df_delta,

    ROUND(old_idf, 4) AS old_idf,

    ROUND(idf, 4) AS new_idf,

    ROUND(idf_delta, 4) AS idf_delta

FROM concept_statistics_check

WHERE df_delta > 0

ORDER BY df_delta DESC, concept_id

LIMIT 30;


\echo '=== 4. IDF 감소 상위 30개 개념 ==='

SELECT

    concept_label,

    old_df,

    document_frequency AS new_df,

    df_delta,

    ROUND(old_idf, 4) AS old_idf,

    ROUND(idf, 4) AS new_idf,

    ROUND(idf_delta, 4) AS idf_delta

FROM concept_statistics_check

WHERE df_delta > 0

ORDER BY idf_delta ASC, concept_id

LIMIT 30;


\echo '=== 5. 신규 활성 개념 ==='

SELECT

    concept_label,

    document_frequency AS new_df,

    ROUND(idf, 4) AS new_idf

FROM concept_statistics_check

WHERE old_df = 0

  AND document_frequency > 0

ORDER BY document_frequency DESC, concept_id

LIMIT 30;


\echo '=== 6. 의미 확장 DF 50 경계 변화 ==='

-- 기존 랭킹 코드의 경계 조건 확인을 위해
-- 50 미만 / 50 이하 기준을 모두 출력

SELECT

    COUNT(*) FILTER (

        WHERE old_df < 50

          AND document_frequency >= 50

    ) AS crossed_lt_50,

    COUNT(*) FILTER (

        WHERE old_df <= 50

          AND document_frequency > 50

    ) AS crossed_le_50,

    COUNT(*) FILTER (

        WHERE old_df >= 50

          AND document_frequency < 50

    ) AS returned_lt_50,

    COUNT(*) FILTER (

        WHERE old_df > 50

          AND document_frequency <= 50

    ) AS returned_le_50

FROM concept_statistics_check;


\echo '=== 7. DF 경계 변화 상세 ==='

SELECT

    concept_id,

    concept_label,

    old_df,

    document_frequency AS new_df,

    df_delta,

    (
        old_df < 50
        AND document_frequency >= 50
    ) AS crossed_lt_50,

    (
        old_df <= 50
        AND document_frequency > 50
    ) AS crossed_le_50

FROM concept_statistics_check

WHERE (

    old_df < 50

    AND document_frequency >= 50

)

OR (

    old_df <= 50

    AND document_frequency > 50

)

ORDER BY df_delta DESC, concept_id;


\echo '=== 8. 매체별 통합 소속 현황 ==='

SELECT

    c.content_type,

    COUNT(*) AS memberships,

    COUNT(DISTINCT e.source_key)
        AS covered_contents,

    COUNT(DISTINCT e.target_key)
        AS unique_concepts

FROM serving_v2.edge e

JOIN serving_v1.content c

  ON c.content_key = e.source_key

WHERE e.edge_group = 'CONTENT_CONCEPT'

  AND e.general_semantic_eligible

GROUP BY c.content_type

ORDER BY c.content_type;


\echo '=== 9. 통계 무결성 검증 ==='

DO $$
DECLARE

    result RECORD;

BEGIN

    SELECT

        COUNT(*) AS concepts,

        COUNT(DISTINCT concept_key)
            AS unique_concepts,

        MIN(corpus_size) AS min_corpus,

        MAX(corpus_size) AS max_corpus,

        SUM(old_df) AS old_memberships,

        SUM(document_frequency)
            AS new_memberships,

        SUM(df_delta) AS added_memberships,

        COUNT(*) FILTER (

            WHERE df_delta < 0

        ) AS invalid_df_decrease,

        COUNT(*) FILTER (

            WHERE idf_delta > 0

        ) AS invalid_idf_increase,

        COUNT(*) FILTER (

            WHERE old_df < 0

               OR document_frequency < 0

               OR old_df > corpus_size

               OR document_frequency > corpus_size

               OR idf < 0

               OR old_idf < 0

               OR idf IS NULL

               OR old_idf IS NULL

        ) AS invalid_statistics

    INTO result

    FROM concept_statistics_check;


    IF result.concepts <> 24773

       OR result.unique_concepts <> result.concepts

       OR result.min_corpus <> 85395

       OR result.max_corpus <> 85395

       OR result.old_memberships <> 298601

       OR result.new_memberships <> 302933

       OR result.added_memberships <> 4332

       OR result.invalid_df_decrease <> 0

       OR result.invalid_idf_increase <> 0

       OR result.invalid_statistics <> 0

    THEN

        RAISE EXCEPTION

            'Concept statistics validation failed: %',

            result;

    END IF;


    RAISE NOTICE

        'Concept statistics validation passed';

END $$;


COMMIT;