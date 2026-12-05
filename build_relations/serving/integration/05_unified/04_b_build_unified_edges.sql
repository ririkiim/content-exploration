BEGIN;

SET LOCAL statement_timeout = '180s';

\pset pager off
\timing on


CREATE VIEW serving_v2.edge AS

WITH

-- ==================================================
-- 1. 기존 작품-개념 + B03 소속 통합
-- ==================================================

memberships AS (

    SELECT

        COALESCE(a.source_key, b.source_key)
            AS source_key,

        COALESCE(a.target_key, b.target_key)
            AS target_key,

        CASE
            WHEN a.content_id IS NOT NULL
                THEN COALESCE(a.traversal_eligible, false)
            ELSE true
        END AS semantic_allowed,

        COALESCE(a.setting_filter_eligible, false)
            AS filter_allowed,

        CASE
            WHEN a.content_id IS NOT NULL
             AND b.content_id IS NOT NULL
                THEN 'BASE_AND_B03'
            WHEN a.content_id IS NOT NULL
                THEN 'BASE_ONLY'
            ELSE 'B03_ONLY'
        END AS membership_origin,

        JSONB_BUILD_OBJECT(
            'base', TO_JSONB(a),
            'b03', TO_JSONB(b)
        ) AS evidence

    FROM serving_v1.content_concept a

    FULL OUTER JOIN
        serving_integration_v1.topic_concept_membership b

      ON a.content_id = b.content_id

     AND a.concept_id = b.concept_id

),

-- ==================================================
-- 2. 도서 저자 관계 중복 통합
-- ==================================================

author_pairs AS (

    SELECT

        source_key,

        target_key,

        relation_type,

        COUNT(*) AS evidence_count,

        JSONB_AGG(
            TO_JSONB(a)
            ORDER BY book_edition_id, author_role, author_name
        ) AS evidence

    FROM serving_v1.content_author a

    WHERE has_graph_endpoint

      AND NULLIF(BTRIM(target_key), '') IS NOT NULL

    GROUP BY
        source_key,
        target_key,
        relation_type

),

-- ==================================================
-- 3. B04 탐색 후보 등급
-- ==================================================

topic_candidates AS (

    SELECT

        r.*,

        CASE

            WHEN quality_review_status = 'BLOCK'
                THEN 'BLOCK'

            WHEN quality_review_status = 'DISAGREE'
                THEN 'HOLD'

            WHEN integration_default_candidate_eligible
             AND integration_candidate_eligible
                THEN 'PRIMARY'

            WHEN integration_candidate_eligible
                THEN 'EXPANSION'

            ELSE 'HOLD'

        END AS unified_candidate_tier

    FROM serving_integration_v1.topic_relation_candidate r

),

-- ==================================================
-- 4. 모든 관계를 공통 스키마로 변환
-- ==================================================

edge_rows (

    edge_group,
    source_key,
    target_key,
    relation_type,
    direction_mode,
    score,
    usage_scope,
    candidate_tier,
    graph_export_eligible,
    general_semantic_eligible,
    explicit_exploration_eligible,
    next_hop_eligible,
    filter_eligible,
    rag_eligible,
    evidence_count,
    properties

) AS (

    -- 4-1. 작품-개념

    SELECT

        'CONTENT_CONCEPT',

        source_key,

        target_key,

        'HAS_CONCEPT',

        'DIRECTED',

        NULL::double precision,

        CASE
            WHEN semantic_allowed THEN 'GENERAL'
            WHEN filter_allowed THEN 'FILTER'
            ELSE 'INACTIVE'
        END,

        CASE
            WHEN semantic_allowed THEN 'PRIMARY'
            ELSE 'NONE'
        END,

        semantic_allowed,

        semantic_allowed,

        false,

        semantic_allowed,

        filter_allowed,

        false,

        CASE
            WHEN membership_origin = 'BASE_AND_B03'
                THEN 2::bigint
            ELSE 1::bigint
        END,

        JSONB_BUILD_OBJECT(
            'membership_origin', membership_origin,
            'source_evidence', evidence
        )

    FROM memberships


    UNION ALL


    -- 4-2. 개념-개념
    -- 현재는 기존 정책 유지
    -- I-05에서 Luna 리뷰 결과를 추가 반영

    SELECT

        'CONCEPT_RELATION',

        r.source_key,

        r.target_key,

        r.relation_type,

        'UNDIRECTED',

        r.weight::double precision,

        CASE
            WHEN r.traversal_eligible
             AND NOT COALESCE(r.block_direct_temporal_hop, false)
                THEN 'GENERAL'
            ELSE 'INACTIVE'
        END,

        CASE
            WHEN r.traversal_eligible
             AND NOT COALESCE(r.block_direct_temporal_hop, false)
                THEN 'PRIMARY'
            ELSE 'NONE'
        END,

        COALESCE(r.traversal_eligible, false)
            AND NOT COALESCE(r.block_direct_temporal_hop, false),

        COALESCE(r.traversal_eligible, false)
            AND NOT COALESCE(r.block_direct_temporal_hop, false),

        false,

        false,

        false,

        false,

        1::bigint,

        TO_JSONB(r) || JSONB_BUILD_OBJECT(
            'review_integration_status', 'PENDING_FULL_REVIEW'
        )

    FROM serving_v1.concept_relation r


    UNION ALL


    -- 4-3. 작품-토픽

    SELECT

        'CONTENT_TOPIC',

        r.source_key,

        r.target_key,

        r.relation_type,

        'DIRECTED',

        NULL::double precision,

        CASE
            WHEN r.traversal_eligible THEN 'GENERAL'
            ELSE 'INACTIVE'
        END,

        CASE
            WHEN r.traversal_eligible THEN 'PRIMARY'
            ELSE 'NONE'
        END,

        COALESCE(r.traversal_eligible, false),

        COALESCE(r.traversal_eligible, false),

        false,

        COALESCE(r.traversal_eligible, false),

        false,

        false,

        1::bigint,

        TO_JSONB(r)

    FROM serving_v1.content_topic r


    UNION ALL


    -- 4-4. B03 토픽-개념 원본 근거
    -- 그래프 관계는 보존하되 의미 점수에는 중복 반영하지 않음

    SELECT

        'TOPIC_CONCEPT',

        r.source_key,

        r.target_key,

        r.relation_type,

        'DIRECTED',

        NULL::double precision,

        'EVIDENCE',

        'NONE',

        COALESCE(
            r.integration_traversal_eligible, false
        ),

        false,

        false,

        false,

        false,

        false,

        1::bigint,

        TO_JSONB(r) || JSONB_BUILD_OBJECT(
            'ranking_policy', 'MEMBERSHIP_ONLY'
        )

    FROM serving_integration_v1.topic_concept_link r


    UNION ALL


    -- 4-5. B04 토픽-토픽
    -- 단일 의미 연결 후보로만 사용

    SELECT

        'TOPIC_RELATION',

        r.source_key,

        r.target_key,

        r.relation_type,

        'DIRECTED',

        r.score,

        CASE
            WHEN r.unified_candidate_tier IN (
                'PRIMARY', 'EXPANSION'
            )
                THEN 'TOPIC_CANDIDATE'
            ELSE 'INACTIVE'
        END,

        r.unified_candidate_tier,

        r.unified_candidate_tier IN (
            'PRIMARY', 'EXPANSION'
        ),

        r.unified_candidate_tier IN (
            'PRIMARY', 'EXPANSION'
        ),

        false,

        false,

        false,

        false,

        1::bigint,

        TO_JSONB(r)

    FROM topic_candidates r


    UNION ALL


    -- 4-6. 작품-엔터티

    SELECT

        'CONTENT_ENTITY',

        r.source_key,

        r.target_key,

        r.relation_type,

        'DIRECTED',

        NULL::double precision,

        CASE

            WHEN r.explicit_exploration_eligible
                THEN 'EXPLICIT'

            WHEN r.relation_type = 'GENRE'
                THEN 'FILTER'

            ELSE 'INACTIVE'

        END,

        'NONE',

        r.graph_export_eligible,

        false,

        r.explicit_exploration_eligible,

        false,

        r.relation_type = 'GENRE',

        false,

        r.evidence_count,

        TO_JSONB(r)

    FROM serving_integration_v1.content_entity_pair_v2 r


    UNION ALL


    -- 4-7. 엔터티-엔터티
    -- 기존 WRITTEN_BY 등 보존

    SELECT

        'ENTITY_RELATION',

        r.source_key,

        r.target_key,

        r.relation_type,

        'DIRECTED',

        NULL::double precision,

        'INACTIVE',

        'NONE',

        false,

        false,

        false,

        false,

        false,

        false,

        1::bigint,

        TO_JSONB(r)

    FROM serving_v1.entity_relation r


    UNION ALL


    -- 4-8. 작품-저자 후보
    -- 엔드포인트 존재 관계만 통합 목록에 포함
    -- 실제 탐색 및 그래프 적재는 보류

    SELECT

        'CONTENT_AUTHOR',

        r.source_key,

        r.target_key,

        r.relation_type,

        'DIRECTED',

        NULL::double precision,

        'INACTIVE',

        'NONE',

        false,

        false,

        false,

        false,

        false,

        false,

        r.evidence_count,

        JSONB_BUILD_OBJECT(
            'source_evidence', r.evidence,
            'identity_verified', false
        )

    FROM author_pairs r


    UNION ALL


    -- 4-9. 작품-시대

    SELECT

        'CONTENT_ERA',

        r.source_key,

        r.target_key,

        'ERA_ASSOCIATION',

        'DIRECTED',

        NULL::double precision,

        CASE
            WHEN r.graph_export_eligible
                THEN 'TEMPORAL'
            ELSE 'INACTIVE'
        END,

        'NONE',

        r.graph_export_eligible,

        false,

        false,

        false,

        (
            r.setting_filter_eligible
            OR r.era_association_filter_eligible
        ),

        r.rag_text_eligible,

        r.evidence_count,

        TO_JSONB(r)

    FROM serving_integration_v1.content_era_pair_v2 r


    UNION ALL


    -- 4-10. 시대 계층 관계

    SELECT

        'ERA_RELATION',

        r.source_key,

        r.target_key,

        r.relation_type,

        'DIRECTED',

        NULL::double precision,

        CASE
            WHEN r.hierarchy_filter_eligible
                THEN 'TEMPORAL'
            ELSE 'INACTIVE'
        END,

        'NONE',

        r.hierarchy_filter_eligible,

        false,

        false,

        false,

        r.hierarchy_filter_eligible,

        false,

        1::bigint,

        TO_JSONB(r)

    FROM serving_integration_v1.era_relation_v2 r

)

-- ==================================================
-- 5. 최종 공통 관계 인터페이스
-- ==================================================

SELECT

    JSONB_BUILD_ARRAY(
        edge_group,
        source_key,
        target_key,
        relation_type
    )::text AS edge_key,

    CASE

        WHEN edge_group IN (
            'CONCEPT_RELATION',
            'TOPIC_RELATION'
        )

        THEN JSONB_BUILD_ARRAY(
            edge_group,
            LEAST(source_key, target_key),
            GREATEST(source_key, target_key)
        )::text

        ELSE NULL

    END AS canonical_pair_key,

    edge_group,

    source_key,

    target_key,

    relation_type,

    direction_mode,

    score,

    usage_scope,

    candidate_tier,

    graph_export_eligible,

    general_semantic_eligible,

    explicit_exploration_eligible,

    (
        (
            general_semantic_eligible
            AND edge_group <> 'TOPIC_RELATION'
        )
        OR explicit_exploration_eligible
    ) AS traversal_eligible,

    next_hop_eligible,

    filter_eligible,

    rag_eligible,

    evidence_count,

    properties,

    'unified-edge-policy-v2'::text AS policy_version

FROM edge_rows;


-- ==================================================
-- 6. 검증
-- ==================================================

\echo '=== 1. 통합 관계 유형별 현황 ==='

SELECT

    edge_group,

    COUNT(*) AS edges,

    COUNT(*) FILTER (
        WHERE graph_export_eligible
    ) AS graph_export,

    COUNT(*) FILTER (
        WHERE general_semantic_eligible
    ) AS general_semantic,

    COUNT(*) FILTER (
        WHERE explicit_exploration_eligible
    ) AS explicit_exploration,

    COUNT(*) FILTER (
        WHERE filter_eligible
    ) AS filters,

    COUNT(*) FILTER (
        WHERE rag_eligible
    ) AS rag

FROM serving_v2.edge

GROUP BY edge_group

ORDER BY edge_group;


\echo '=== 2. 탐색 정책별 분포 ==='

SELECT

    usage_scope,

    candidate_tier,

    COUNT(*) AS edges,

    COUNT(*) FILTER (
        WHERE graph_export_eligible
    ) AS graph_export

FROM serving_v2.edge

GROUP BY 1, 2

ORDER BY 1, 2;


\echo '=== 3. B03 통합 결과 ==='

SELECT

    properties ->> 'membership_origin'
        AS membership_origin,

    COUNT(*) AS edges,

    COUNT(*) FILTER (
        WHERE general_semantic_eligible
    ) AS semantic_allowed

FROM serving_v2.edge

WHERE edge_group = 'CONTENT_CONCEPT'

GROUP BY 1

ORDER BY 1;


\echo '=== 4. B04 탐색 후보 정책 ==='

SELECT

    candidate_tier,

    COUNT(*) AS edges,

    COUNT(*) FILTER (
        WHERE general_semantic_eligible
    ) AS candidate_allowed,

    COUNT(*) FILTER (
        WHERE traversal_eligible
    ) AS generic_traversal,

    COUNT(*) FILTER (
        WHERE next_hop_eligible
    ) AS next_hop

FROM serving_v2.edge

WHERE edge_group = 'TOPIC_RELATION'

GROUP BY 1

ORDER BY 1;


\echo '=== 5. 전체 관계 무결성 검사 ==='

DO $$
DECLARE

    result RECORD;

BEGIN

    SELECT

        COUNT(*) AS total_edges,

        COUNT(DISTINCT edge_key)
            AS unique_edge_keys,

        COUNT(*) FILTER (

            WHERE source_key IS NULL

               OR target_key IS NULL

               OR source_key = target_key

        ) AS invalid_edges,

        COUNT(*) FILTER (

            WHERE edge_group = 'CONTENT_CONCEPT'

        ) AS memberships,

        COUNT(*) FILTER (

            WHERE edge_group = 'CONTENT_CONCEPT'

              AND general_semantic_eligible

        ) AS eligible_memberships,

        COUNT(*) FILTER (

            WHERE edge_group = 'CONCEPT_RELATION'

              AND general_semantic_eligible

        ) AS eligible_concept_relations,

        COUNT(*) FILTER (

            WHERE edge_group = 'TOPIC_RELATION'

              AND general_semantic_eligible

        ) AS b04_candidates,

        COUNT(*) FILTER (

            WHERE edge_group = 'TOPIC_RELATION'

              AND (

                  next_hop_eligible
                  OR traversal_eligible

              )

        ) AS invalid_b04_expansion,

        COUNT(*) FILTER (

            WHERE edge_group = 'TOPIC_CONCEPT'

              AND general_semantic_eligible

        ) AS duplicated_b03_scoring,

        COUNT(*) FILTER (

            WHERE edge_group = 'CONTENT_ENTITY'

              AND explicit_exploration_eligible

        ) AS explicit_entities,

        COUNT(*) FILTER (

            WHERE edge_group = 'CONTENT_AUTHOR'

              AND (

                  graph_export_eligible
                  OR traversal_eligible

              )

        ) AS invalid_author_activation

    INTO result

    FROM serving_v2.edge;


    IF result.total_edges <> 744164

       OR result.unique_edge_keys <> result.total_edges

       OR result.invalid_edges <> 0

       OR result.memberships <> 317824

       OR result.eligible_memberships <> 302933

       OR result.eligible_concept_relations <> 42886

       OR result.b04_candidates <> 24759

       OR result.invalid_b04_expansion <> 0

       OR result.duplicated_b03_scoring <> 0

       OR result.explicit_entities <> 57450

       OR result.invalid_author_activation <> 0

    THEN

        RAISE EXCEPTION
            'Unified edge validation failed: %',
            result;

    END IF;


    -- 관계 엔드포인트만 임시 저장
    -- 복잡한 VIEW에 대한 반복 JOIN 방지

    CREATE TEMP TABLE unified_edge_endpoint_check
    ON COMMIT DROP
    AS

    SELECT

        source_key,
        target_key

    FROM serving_v2.edge;


    -- 전체 엔드포인트와 노드 키의 집합 차이 검사

    IF EXISTS (

        WITH endpoint_keys AS (

            SELECT source_key AS node_key

            FROM pg_temp.unified_edge_endpoint_check

            UNION

            SELECT target_key AS node_key

            FROM pg_temp.unified_edge_endpoint_check

        )

        SELECT node_key

        FROM endpoint_keys

        EXCEPT

        SELECT node_key

        FROM serving_v2.node

    ) THEN

        RAISE EXCEPTION
            'Unified edge endpoint validation failed';

    END IF;


    RAISE NOTICE
        'Unified edge validation passed';

END $$;


COMMIT;