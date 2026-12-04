BEGIN READ ONLY;

SET LOCAL statement_timeout = '120s';

\pset pager off
\timing on

\echo '=== 1. 통합 시대 범위 및 활성화 정책 ==='

SELECT
    range_policy,
    COUNT(*) AS nodes,
    COUNT(*) FILTER (
        WHERE year_range_filter_candidate
    ) AS year_filter_candidates,
    COUNT(*) FILTER (
        WHERE approximate_range_filter_candidate
    ) AS approximate_candidates,
    COUNT(*) FILTER (
        WHERE temporal_conflict_eligible
    ) AS temporal_conflict_enabled
FROM serving_integration_v1.era_node_candidate_v2
GROUP BY range_policy
ORDER BY range_policy;


\echo '=== 2. 기존 시간 충돌 정책 ==='

SELECT
    source_layer,
    temporal_relation,
    block_direct_temporal_hop,
    traversal_eligible,
    COUNT(*) AS relations
FROM serving_v1.concept_relation
WHERE temporal_relation IS NOT NULL
   OR block_direct_temporal_hop
GROUP BY
    source_layer,
    temporal_relation,
    block_direct_temporal_hop,
    traversal_eligible
ORDER BY relations DESC;


\echo '=== 3. 신규 시대 범위 기반 관계 재계산 ==='

WITH mapped_relations AS MATERIALIZED (

    SELECT
        r.concept_a,
        r.concept_b,

        ma.concept_label AS label_a,
        mb.concept_label AS label_b,

        a.era_code AS era_a,
        b.era_code AS era_b,

        a.era_kind AS kind_a,
        b.era_kind AS kind_b,

        a.start_year AS start_a,
        a.end_year_exclusive AS end_a,

        b.start_year AS start_b,
        b.end_year_exclusive AS end_b,

        a.range_policy AS policy_a,
        b.range_policy AS policy_b,

        ma.mapping_method AS method_a,
        mb.mapping_method AS method_b,

        a.year_range_filter_candidate
            AS exact_range_a,

        b.year_range_filter_candidate
            AS exact_range_b,

        a.temporal_conflict_eligible
            AS conflict_eligible_a,

        b.temporal_conflict_eligible
            AS conflict_eligible_b,

        r.source_layer,
        r.rule_id,
        r.weight,
        r.usage_scope,

        r.temporal_relation
            AS previous_temporal_relation,

        r.block_direct_temporal_hop
            AS previous_block,

        r.traversal_eligible
            AS previous_traversal

    FROM serving_v1.concept_relation r

    JOIN serving_integration_v1
        .concept_era_candidate_v2 ma
        ON ma.concept_id = r.concept_a

    JOIN serving_integration_v1
        .concept_era_candidate_v2 mb
        ON mb.concept_id = r.concept_b

    JOIN serving_integration_v1
        .era_node_candidate_v2 a
        ON a.era_code = ma.era_code

    JOIN serving_integration_v1
        .era_node_candidate_v2 b
        ON b.era_code = mb.era_code

),

classified AS (

    SELECT
        *,

        CASE

            WHEN era_a = era_b
                THEN 'SAME_ERA'

            WHEN start_a IS NULL
              OR end_a IS NULL
              OR start_b IS NULL
              OR end_b IS NULL
                THEN 'UNKNOWN'

            WHEN start_a < end_b
             AND start_b < end_a
                THEN 'OVERLAP'

            WHEN GREATEST(start_a, start_b)
                 - LEAST(end_a, end_b) = 0
                THEN 'BOUNDARY_ADJACENT'

            WHEN GREATEST(start_a, start_b)
                 - LEAST(end_a, end_b) <= 20
                THEN 'NEAR_WITHIN_20_YEARS'

            ELSE 'DISJOINT'

        END AS calculated_relation,

        CASE

            WHEN start_a IS NOT NULL
             AND end_a IS NOT NULL
             AND start_b IS NOT NULL
             AND end_b IS NOT NULL

            THEN GREATEST(
                0,
                GREATEST(start_a, start_b)
                - LEAST(end_a, end_b)
            )

            ELSE NULL

        END AS gap_years

    FROM mapped_relations

),

reviewed AS (

    SELECT
        *,

        CASE

            WHEN previous_block IS TRUE
                THEN 'PRESERVE_EXISTING_BLOCK'

            WHEN calculated_relation = 'UNKNOWN'
                THEN 'INSUFFICIENT_RANGE'

            WHEN calculated_relation = 'DISJOINT'
             AND exact_range_a
             AND exact_range_b
                THEN 'DISJOINT_EXACT_RANGE_REVIEW'

            WHEN calculated_relation = 'DISJOINT'
                THEN 'DISJOINT_APPROXIMATE_REVIEW'

            ELSE 'NO_NEW_BLOCK'

        END AS review_decision

    FROM classified

)

SELECT jsonb_pretty(

    jsonb_build_object(

        'total_comparable_relations',

            (SELECT COUNT(*) FROM reviewed),

        'calculated_relation_counts',

            (
                SELECT jsonb_object_agg(
                    calculated_relation, n
                )
                FROM (
                    SELECT
                        calculated_relation,
                        COUNT(*) AS n
                    FROM reviewed
                    GROUP BY calculated_relation
                ) x
            ),

        'review_decision_counts',

            (
                SELECT jsonb_object_agg(
                    review_decision, n
                )
                FROM (
                    SELECT
                        review_decision,
                        COUNT(*) AS n
                    FROM reviewed
                    GROUP BY review_decision
                ) x
            ),

        'review_samples',

            COALESCE(
                (
                    SELECT jsonb_agg(to_jsonb(x))
                    FROM (
                        SELECT
                            label_a,
                            label_b,
                            era_a,
                            era_b,
                            start_a,
                            end_a,
                            start_b,
                            end_b,
                            policy_a,
                            policy_b,
                            method_a,
                            method_b,
                            gap_years,
                            rule_id,
                            weight,
                            previous_temporal_relation,
                            previous_block,
                            previous_traversal,
                            calculated_relation,
                            review_decision
                        FROM reviewed
                        WHERE review_decision IN (
                            'PRESERVE_EXISTING_BLOCK',
                            'DISJOINT_EXACT_RANGE_REVIEW',
                            'DISJOINT_APPROXIMATE_REVIEW'
                        )
                        ORDER BY
                            previous_block DESC NULLS LAST,
                            weight DESC NULLS LAST,
                            concept_a,
                            concept_b
                        LIMIT 100
                    ) x
                ),
                '[]'::jsonb
            ),

        'db_changed', false,

        'new_blocks_applied', 0
    )

) AS temporal_review;


\echo '=== 4. 기존 관계 제한 이력 확인 ==='

SELECT
    suppression_status,
    suppression_reason,
    COUNT(*) AS rows
FROM serving_integration_v1.era_suppression_audit_v2
GROUP BY
    suppression_status,
    suppression_reason;


\echo '=== 5. 기존 시대 계층 관계 ==='

SELECT
    relation_type,
    hierarchy_filter_eligible,
    traversal_eligible,
    COUNT(*) AS relations
FROM serving_v1.era_relation
GROUP BY
    relation_type,
    hierarchy_filter_eligible,
    traversal_eligible;


\echo '=== 6. RAG materialized view 확인 ==='

SELECT
    schemaname,
    matviewname,
    definition ILIKE '%content_era%'
        AS references_content_era,
    definition ILIKE '%era%'
        AS contains_era_reference
FROM pg_matviews
WHERE schemaname IN (
    'serving_v1',
    'serving_integration_v1'
)
ORDER BY schemaname, matviewname;


ROLLBACK;