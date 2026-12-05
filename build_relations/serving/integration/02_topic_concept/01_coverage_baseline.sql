\pset pager off
\timing on

BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;

SET LOCAL statement_timeout = '180s';

-- ============================================================
-- 1. 기존 개념과 B03의 작품 탐색 커버리지 비교
-- ============================================================

WITH base AS MATERIALIZED (

    SELECT
        content_id,
        COUNT(DISTINCT target_key) AS concept_count
    FROM serving_v1.content_concept
    WHERE traversal_eligible IS TRUE
    GROUP BY content_id

),

b03 AS MATERIALIZED (

    SELECT
        t.content_id,
        COUNT(DISTINCT b.target_key) AS concept_count
    FROM serving_v1.topic_concept b

    JOIN serving_v1.topic t
        ON t.topic_key = b.source_key

    JOIN serving_v1.concept c
        ON c.concept_key = b.target_key

    JOIN serving_v1.content_topic ct
        ON ct.target_key = t.topic_key
       AND ct.content_id = t.content_id
       AND ct.traversal_eligible IS TRUE

    WHERE b.status = 'ACCEPTED'
      AND b.policy_id = 3
      AND b.evidence_run_id = 2
      AND c.search_role = 'TOPIC'

    GROUP BY t.content_id

),

coverage AS (

    SELECT
        c.content_id,
        c.content_type,

        COALESCE(a.concept_count, 0)
            AS base_count,

        COALESCE(b.concept_count, 0)
            AS b03_count

    FROM serving_v1.content c

    LEFT JOIN base a
        ON a.content_id = c.content_id

    LEFT JOIN b03 b
        ON b.content_id = c.content_id

)

SELECT
    content_type,

    COUNT(*) AS total_works,

    COUNT(*) FILTER (
        WHERE base_count > 0
    ) AS baseline_covered,

    COUNT(*) FILTER (
        WHERE b03_count > 0
    ) AS b03_covered,

    COUNT(*) FILTER (
        WHERE base_count > 0
          AND b03_count > 0
    ) AS both_covered,

    COUNT(*) FILTER (
        WHERE base_count = 0
          AND b03_count > 0
    ) AS newly_covered,

    COUNT(*) FILTER (
        WHERE base_count > 0
           OR b03_count > 0
    ) AS combined_covered,

    COUNT(*) FILTER (
        WHERE base_count = 0
          AND b03_count = 0
    ) AS still_uncovered,

    ROUND(
        100.0 * COUNT(*) FILTER (
            WHERE base_count > 0
        ) / NULLIF(COUNT(*), 0),
        2
    ) AS baseline_pct,

    ROUND(
        100.0 * COUNT(*) FILTER (
            WHERE base_count > 0
               OR b03_count > 0
        ) / NULLIF(COUNT(*), 0),
        2
    ) AS combined_pct

FROM coverage

GROUP BY content_type

ORDER BY content_type;

ROLLBACK;