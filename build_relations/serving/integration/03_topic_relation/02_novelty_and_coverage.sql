\pset pager off
\timing on

BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;

SET LOCAL statement_timeout = '60s';


-- ============================================================
-- 1. 기존 선정 정책 무결성 확인
-- ============================================================

\echo '=== B04 candidate integrity ==='

WITH edges AS MATERIALIZED (

    SELECT *
    FROM serving_v1.topic_relation

),

topic_groups AS (

    SELECT
        source_topic_id,
        COUNT(*) AS n,
        COUNT(DISTINCT target_content_id) AS targets,
        COUNT(DISTINCT source_topic_rank) AS ranks,
        MIN(source_topic_rank) AS min_rank,
        MAX(source_topic_rank) AS max_rank

    FROM edges
    GROUP BY source_topic_id

)

SELECT
    COUNT(*) AS directed_edges,

    COUNT(DISTINCT (
        LEAST(source_topic_id, target_topic_id),
        GREATEST(source_topic_id, target_topic_id)
    )) AS unique_topic_pairs,

    COUNT(DISTINCT (
        source_content_id,
        target_content_id
    )) AS directed_work_pairs,

    COUNT(DISTINCT (
        LEAST(source_content_id, target_content_id),
        GREATEST(source_content_id, target_content_id)
    )) AS unique_work_pairs,

    COUNT(DISTINCT source_content_id)
        AS source_works,

    COUNT(*) FILTER (
        WHERE source_content_id = target_content_id
    ) AS same_work_violations,

    COUNT(*) FILTER (
        WHERE score IS NULL OR score <= -3.0
    ) AS score_violations,

    COUNT(*) FILTER (
        WHERE payload ->> 'work_pair_decision'
            IS DISTINCT FROM 'NO_RULE_TRIGGER'
    ) AS risk_violations,

    COUNT(*) FILTER (
        WHERE payload ->> 'high_direction_difference'
            = 'true'
    ) AS high_direction_difference,

    (
        SELECT COUNT(*)
        FROM topic_groups
        WHERE n > 5
           OR n <> targets
           OR n <> ranks
           OR min_rank <> 1
           OR max_rank <> n
    ) AS topic_policy_violations

FROM edges;


-- ============================================================
-- 2. 기존 탐색 경로 대비 신규 작품 연결 측정
-- ============================================================

\echo '=== B04 novelty and coverage ==='

WITH edges AS MATERIALIZED (

    SELECT
        source_content_id,
        target_content_id,
        score

    FROM serving_v1.topic_relation

),

-- 동일 방향의 작품 쌍 단위 집계

pairs AS MATERIALIZED (

    SELECT
        source_content_id,
        target_content_id,

        MAX(score) AS best_score,

        COUNT(*) AS topic_paths

    FROM edges

    GROUP BY
        source_content_id,
        target_content_id

),

-- B04에 등장한 작품만 검사

endpoints AS MATERIALIZED (

    SELECT source_content_id AS content_id
    FROM pairs

    UNION

    SELECT target_content_id
    FROM pairs

),

-- 기존 키워드 관계 독립 집계

baseline AS MATERIALIZED (

    SELECT DISTINCT
        content_id,
        target_key AS concept_key

    FROM serving_v1.content_concept

    WHERE traversal_eligible IS TRUE

),

-- B03 확장 개념
-- 기존 탐색 차단 관계는 우회하지 않음

expanded AS MATERIALIZED (

    SELECT
        content_id,
        target_key AS concept_key

    FROM serving_integration_v1.topic_concept_membership

    WHERE
        NOT already_in_content_concept
        OR already_in_traversable_concept

),

-- 기존 개념 + B03 통합

membership_rows AS MATERIALIZED (

    SELECT
        b.content_id,
        b.concept_key,
        true AS is_baseline

    FROM baseline b

    JOIN endpoints e
        USING (content_id)

    UNION ALL

    SELECT
        b.content_id,
        b.concept_key,
        false

    FROM expanded b

    JOIN endpoints e
        USING (content_id)

),

memberships AS MATERIALIZED (

    SELECT
        content_id,
        concept_key,
        BOOL_OR(is_baseline) AS is_baseline

    FROM membership_rows

    GROUP BY
        content_id,
        concept_key

),

-- 작품별 개념 집합

concept_sets AS MATERIALIZED (

    SELECT
        content_id,

        ARRAY_AGG(concept_key)
            FILTER (WHERE is_baseline)
            AS baseline_keys,

        ARRAY_AGG(concept_key)
            AS combined_keys

    FROM memberships

    GROUP BY content_id

),

-- 기존 양방향 의미 관계

links AS MATERIALIZED (

    SELECT source_key, target_key
    FROM serving_v1.concept_relation
    WHERE traversal_eligible IS TRUE

    UNION

    SELECT target_key, source_key
    FROM serving_v1.concept_relation
    WHERE traversal_eligible IS TRUE

),

-- 작품별 1단계 의미 확장 개념 집합

semantic_sets AS MATERIALIZED (

    SELECT
        m.content_id,

        ARRAY_AGG(DISTINCT l.target_key)
            FILTER (WHERE m.is_baseline)
            AS baseline_semantic_keys,

        ARRAY_AGG(DISTINCT l.target_key)
            AS combined_semantic_keys

    FROM memberships m

    JOIN links l
        ON l.source_key = m.concept_key

    GROUP BY m.content_id

),

-- 선정된 작품 쌍만 비교

checks AS MATERIALIZED (

    SELECT
        p.*,

        COALESCE(
            a.baseline_keys && b.baseline_keys,
            false
        ) AS baseline_exact,

        COALESCE(
            s.baseline_semantic_keys
                && b.baseline_keys,
            false
        ) AS baseline_semantic,

        COALESCE(
            a.combined_keys && b.combined_keys,
            false
        ) AS combined_exact,

        COALESCE(
            s.combined_semantic_keys
                && b.combined_keys,
            false
        ) AS combined_semantic,

        (a.combined_keys IS NULL)
            AS source_without_concepts,

        CASE
            WHEN p.best_score >= 0
                THEN '01_0_or_higher'
            WHEN p.best_score >= -1
                THEN '02_minus1_to_0'
            WHEN p.best_score >= -2
                THEN '03_minus2_to_minus1'
            ELSE '04_below_minus2'
        END AS score_group

    FROM pairs p

    LEFT JOIN concept_sets a
        ON a.content_id = p.source_content_id

    LEFT JOIN concept_sets b
        ON b.content_id = p.target_content_id

    LEFT JOIN semantic_sets s
        ON s.content_id = p.source_content_id

)

SELECT
    COALESCE(score_group, 'ALL')
        AS score_group,

    COUNT(*) AS work_pairs,

    COUNT(*) FILTER (
        WHERE baseline_exact
           OR baseline_semantic
    ) AS baseline_reachable,

    COUNT(*) FILTER (
        WHERE combined_exact
           OR combined_semantic
    ) AS combined_reachable,

    COUNT(*) FILTER (
        WHERE NOT (
            combined_exact
            OR combined_semantic
        )
    ) AS b04_only_pairs,

    COUNT(DISTINCT source_content_id)
        FILTER (
            WHERE NOT (
                combined_exact
                OR combined_semantic
            )
        ) AS works_with_new_targets,

    COUNT(DISTINCT source_content_id)
        FILTER (
            WHERE source_without_concepts
        ) AS sources_without_concepts

FROM checks

GROUP BY GROUPING SETS (
    (),
    (score_group)
)

ORDER BY
    GROUPING(score_group) DESC,
    score_group;

ROLLBACK;