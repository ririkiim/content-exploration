\pset pager off
\timing on

BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;

SET LOCAL statement_timeout = '60s';

-- 1. 기존 개념 보유 작품

WITH baseline AS MATERIALIZED (

    SELECT DISTINCT
        content_id,
        target_key AS concept_key
    FROM serving_v1.content_concept
    WHERE traversal_eligible IS TRUE

),

baseline_works AS (

    SELECT DISTINCT content_id
    FROM baseline

),

-- 2. 승인된 B03 관계

b03 AS MATERIALIZED (

    SELECT DISTINCT
        t.content_id,
        t.content_type,
        b.target_key AS concept_key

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

),

-- 3. 기존 개념별 작품 ID 범위

baseline_bounds AS MATERIALIZED (

    SELECT
        concept_key,
        MIN(content_id) AS min_id,
        MAX(content_id) AS max_id

    FROM baseline

    GROUP BY concept_key

),

-- 4. B03 개념별 작품 ID 범위

b03_bounds AS MATERIALIZED (

    SELECT
        concept_key,
        MIN(content_id) AS min_id,
        MAX(content_id) AS max_id

    FROM b03

    GROUP BY concept_key

),

-- 5. 양방향 개념 관계

links AS MATERIALIZED (

    SELECT source_key, target_key
    FROM serving_v1.concept_relation
    WHERE traversal_eligible IS TRUE

    UNION

    SELECT target_key, source_key
    FROM serving_v1.concept_relation
    WHERE traversal_eligible IS TRUE

),

-- 6. 의미 확장으로 도달 가능한 작품 범위

semantic_bounds AS MATERIALIZED (

    SELECT
        l.source_key AS concept_key,

        MIN(b.min_id) AS min_id,
        MAX(b.max_id) AS max_id

    FROM links l

    JOIN baseline_bounds b
        ON b.concept_key = l.target_key

    JOIN b03_bounds k
        ON k.concept_key = l.source_key

    GROUP BY l.source_key

),

-- 7. 다른 작품 존재 여부 확인

checks AS (

    SELECT
        b.content_id,
        b.content_type,

        COALESCE(
            a.min_id <> b.content_id
            OR a.max_id <> b.content_id,
            false
        ) AS exact_reachable,

        COALESCE(
            s.min_id <> b.content_id
            OR s.max_id <> b.content_id,
            false
        ) AS semantic_reachable,

        COALESCE(
            p.min_id <> b.content_id
            OR p.max_id <> b.content_id,
            false
        ) AS b03_peer_reachable,

        (w.content_id IS NULL)
            AS newly_covered

    FROM b03 b

    LEFT JOIN baseline_bounds a
        ON a.concept_key = b.concept_key

    LEFT JOIN semantic_bounds s
        ON s.concept_key = b.concept_key

    LEFT JOIN b03_bounds p
        ON p.concept_key = b.concept_key

    LEFT JOIN baseline_works w
        ON w.content_id = b.content_id

),

-- 8. 작품 단위 통합

work_checks AS (

    SELECT
        content_id,
        content_type,
        newly_covered,

        BOOL_OR(exact_reachable)
            AS exact_reachable,

        BOOL_OR(semantic_reachable)
            AS semantic_reachable,

        BOOL_OR(b03_peer_reachable)
            AS b03_peer_reachable

    FROM checks

    GROUP BY
        content_id,
        content_type,
        newly_covered

)

-- 9. 최종 커버리지

SELECT
    content_type,
    newly_covered,

    COUNT(*) AS works,

    COUNT(*) FILTER (
        WHERE exact_reachable
    ) AS exact_reachable_works,

    COUNT(*) FILTER (
        WHERE semantic_reachable
    ) AS semantic_reachable_works,

    COUNT(*) FILTER (
        WHERE b03_peer_reachable
    ) AS b03_peer_works,

    COUNT(*) FILTER (
        WHERE exact_reachable
           OR semantic_reachable
           OR b03_peer_reachable
    ) AS any_reachable_works,

    COUNT(*) FILTER (
        WHERE NOT (
            exact_reachable
            OR semantic_reachable
            OR b03_peer_reachable
        )
    ) AS unreachable_works

FROM work_checks

GROUP BY content_type, newly_covered

ORDER BY
    content_type,
    newly_covered DESC;

ROLLBACK;