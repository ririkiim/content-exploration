BEGIN READ ONLY;

SET LOCAL statement_timeout = '180s';

\pset pager off
\timing on


\echo '=== 1. 전체 관계 유형별 다중 엣지 검사 ==='

WITH edges AS (

    SELECT

        'CONTENT_CONCEPT' AS edge_group,
        source_key,
        target_key,
        relation_type

    FROM serving_v1.content_concept

    UNION ALL

    SELECT
        'CONCEPT_RELATION',
        source_key, target_key, relation_type
    FROM serving_v1.concept_relation

    UNION ALL

    SELECT
        'CONTENT_TOPIC',
        source_key, target_key, relation_type
    FROM serving_v1.content_topic

    UNION ALL

    SELECT
        'B03_TOPIC_CONCEPT',
        source_key, target_key, relation_type
    FROM serving_integration_v1.topic_concept_link

    UNION ALL

    SELECT
        'B03_MEMBERSHIP',
        source_key, target_key, 'MEMBERSHIP'
    FROM serving_integration_v1.topic_concept_membership

    UNION ALL

    SELECT
        'B04_TOPIC_RELATION',
        source_key, target_key, relation_type
    FROM serving_integration_v1.topic_relation_candidate

    UNION ALL

    SELECT
        'CONTENT_ENTITY',
        source_key, target_key, relation_type
    FROM serving_integration_v1.content_entity_pair_v2

    UNION ALL

    SELECT
        'ENTITY_RELATION',
        source_key, target_key, relation_type
    FROM serving_v1.entity_relation

    UNION ALL

    SELECT
        'CONTENT_AUTHOR',
        source_key, target_key, relation_type
    FROM serving_v1.content_author
    WHERE has_graph_endpoint

    UNION ALL

    SELECT
        'CONTENT_ERA',
        source_key, target_key, 'ERA_ASSOCIATION'
    FROM serving_integration_v1.content_era_pair_v2

    UNION ALL

    SELECT
        'ERA_RELATION',
        source_key, target_key, relation_type
    FROM serving_integration_v1.era_relation_v2

),

grouped AS (

    SELECT

        edge_group,
        source_key,
        target_key,
        relation_type,
        COUNT(*) AS row_count

    FROM edges

    GROUP BY 1, 2, 3, 4

)

SELECT

    edge_group,

    SUM(row_count) AS total_rows,

    COUNT(*) AS unique_edges,

    COUNT(*) FILTER (
        WHERE row_count > 1
    ) AS duplicated_groups,

    SUM(row_count - 1) AS extra_rows,

    MAX(row_count) AS max_multiplicity

FROM grouped

GROUP BY edge_group

ORDER BY edge_group;


\echo '=== 2. 개념 관계 방향 및 정책 중복 검사 ==='

WITH pairs AS (

    SELECT

        LEAST(source_key, target_key) AS key_a,

        GREATEST(source_key, target_key) AS key_b,

        COUNT(*) AS row_count,

        COUNT(*) FILTER (
            WHERE source_key < target_key
        ) AS forward_rows,

        COUNT(*) FILTER (
            WHERE source_key > target_key
        ) AS reverse_rows,

        COUNT(DISTINCT relation_type)
            AS relation_types,

        COUNT(DISTINCT source_layer)
            AS source_layers,

        COUNT(DISTINCT weight)
            AS weight_variants,

        BOOL_OR(traversal_eligible)
            AS any_allowed,

        BOOL_OR(NOT traversal_eligible)
            AS any_blocked,

        BOOL_OR(block_direct_temporal_hop)
            AS temporal_blocked

    FROM serving_v1.concept_relation

    GROUP BY 1, 2

)

SELECT

    SUM(row_count) AS total_rows,

    COUNT(*) AS canonical_pairs,

    COUNT(*) FILTER (

        WHERE forward_rows > 0
          AND reverse_rows > 0

    ) AS bidirectional_pairs,

    COUNT(*) FILTER (
        WHERE relation_types > 1
    ) AS multiple_relation_types,

    COUNT(*) FILTER (
        WHERE source_layers > 1
    ) AS multiple_source_layers,

    COUNT(*) FILTER (
        WHERE weight_variants > 1
    ) AS different_weights,

    COUNT(*) FILTER (
        WHERE any_allowed AND any_blocked
    ) AS mixed_traversal_policy,

    COUNT(*) FILTER (
        WHERE any_allowed AND temporal_blocked
    ) AS temporal_policy_conflicts

FROM pairs;


\echo '=== 3. 개념 관계 중복 상세 샘플 ==='

WITH duplicate_pairs AS (

    SELECT

        LEAST(source_key, target_key) AS key_a,

        GREATEST(source_key, target_key) AS key_b,

        COUNT(*) AS row_count

    FROM serving_v1.concept_relation

    GROUP BY 1, 2

    HAVING COUNT(*) > 1

    ORDER BY row_count DESC, key_a, key_b

    LIMIT 20

)

SELECT

    ca.concept_label AS concept_a,

    cb.concept_label AS concept_b,

    r.source_layer,

    r.relation_type,

    r.rule_id,

    r.weight,

    r.usage_scope,

    r.traversal_eligible,

    r.block_direct_temporal_hop

FROM serving_v1.concept_relation r

JOIN duplicate_pairs p

  ON p.key_a = LEAST(r.source_key, r.target_key)

 AND p.key_b = GREATEST(r.source_key, r.target_key)

JOIN serving_v1.concept ca
  ON ca.concept_key = r.source_key

JOIN serving_v1.concept cb
  ON cb.concept_key = r.target_key

ORDER BY p.key_a, p.key_b, r.source_layer;


\echo '=== 4. B04 방향별 후보 정책 검사 ==='

WITH pairs AS (

    SELECT

        LEAST(source_key, target_key) AS key_a,

        GREATEST(source_key, target_key) AS key_b,

        COUNT(*) AS row_count,

        COUNT(*) FILTER (
            WHERE source_key < target_key
        ) AS forward_rows,

        COUNT(*) FILTER (
            WHERE source_key > target_key
        ) AS reverse_rows,

        COUNT(DISTINCT candidate_lane)
            AS lane_variants,

        COUNT(DISTINCT score)
            AS score_variants,

        COUNT(DISTINCT quality_review_status)
            AS review_variants,

        COUNT(DISTINCT relation_type)
            AS relation_types

    FROM serving_integration_v1.topic_relation_candidate

    GROUP BY 1, 2

)

SELECT

    SUM(row_count) AS directed_rows,

    COUNT(*) AS canonical_pairs,

    COUNT(*) FILTER (

        WHERE forward_rows > 0
          AND reverse_rows > 0

    ) AS bidirectional_pairs,

    COUNT(*) FILTER (

        WHERE forward_rows = 0
           OR reverse_rows = 0

    ) AS single_direction_pairs,

    COUNT(*) FILTER (
        WHERE lane_variants > 1
    ) AS different_candidate_lanes,

    COUNT(*) FILTER (
        WHERE score_variants > 1
    ) AS different_scores,

    COUNT(*) FILTER (
        WHERE review_variants > 1
    ) AS different_review_status,

    COUNT(*) FILTER (
        WHERE relation_types > 1
    ) AS different_relation_types,

    COUNT(*) FILTER (
        WHERE forward_rows > 1
           OR reverse_rows > 1
    ) AS repeated_directions

FROM pairs;


\echo '=== 5. 작품-개념 기존 소속 중복 및 정책 ==='

WITH memberships AS (

    SELECT

        content_id,

        concept_id,

        COUNT(*) AS row_count,

        COUNT(DISTINCT source_layer)
            AS source_layers,

        BOOL_OR(traversal_eligible)
            AS any_allowed,

        BOOL_OR(NOT traversal_eligible)
            AS any_blocked

    FROM serving_v1.content_concept

    GROUP BY 1, 2

)

SELECT

    SUM(row_count) AS total_rows,

    COUNT(*) AS unique_memberships,

    COUNT(*) FILTER (
        WHERE row_count > 1
    ) AS duplicated_memberships,

    COUNT(*) FILTER (
        WHERE source_layers > 1
    ) AS multiple_sources,

    COUNT(*) FILTER (
        WHERE any_allowed AND any_blocked
    ) AS mixed_policy_memberships,

    COUNT(*) FILTER (
        WHERE any_allowed
    ) AS eligible_memberships

FROM memberships;


\echo '=== 6. B03 통합 이후 작품-개념 소속 예상 규모 ==='

WITH base AS MATERIALIZED (

    SELECT

        content_id,

        concept_id,

        BOOL_OR(traversal_eligible)
            AS eligible

    FROM serving_v1.content_concept

    GROUP BY 1, 2

),

b03 AS MATERIALIZED (

    SELECT DISTINCT

        content_id,
        concept_id

    FROM serving_integration_v1.topic_concept_membership

),

combined AS (

    SELECT

        COALESCE(b.content_id, t.content_id)
            AS content_id,

        COALESCE(b.concept_id, t.concept_id)
            AS concept_id,

        b.content_id IS NOT NULL AS has_base,

        t.content_id IS NOT NULL AS has_b03,

        COALESCE(b.eligible, false)
            AS base_eligible

    FROM base b

    FULL OUTER JOIN b03 t

      ON b.content_id = t.content_id

     AND b.concept_id = t.concept_id

)

SELECT

    COUNT(*) AS combined_unique_memberships,

    COUNT(*) FILTER (
        WHERE has_base
    ) AS original_memberships,

    COUNT(*) FILTER (
        WHERE has_b03
    ) AS b03_memberships,

    COUNT(*) FILTER (

        WHERE has_base AND has_b03

    ) AS overlap_memberships,

    COUNT(*) FILTER (

        WHERE NOT has_base AND has_b03

    ) AS new_memberships,

    COUNT(*) FILTER (

        WHERE has_base
          AND NOT base_eligible
          AND has_b03

    ) AS blocked_base_overlap,

    COUNT(*) FILTER (

        WHERE base_eligible

           OR (NOT has_base AND has_b03)

    ) AS expected_eligible_memberships

FROM combined;


ROLLBACK;