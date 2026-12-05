BEGIN READ ONLY;

SET LOCAL statement_timeout = '180s';

\pset pager off
\timing on


\echo '=== 1. 통합 노드 키 검증 ==='

WITH nodes AS (

    SELECT
        'CONTENT' AS node_type,
        content_key AS node_key
    FROM serving_v1.content

    UNION ALL

    SELECT 'CONCEPT', concept_key
    FROM serving_v1.concept

    UNION ALL

    SELECT 'TOPIC', topic_key
    FROM serving_v1.topic

    UNION ALL

    SELECT 'ENTITY', entity_key
    FROM serving_v1.entity

    UNION ALL

    SELECT 'AUTHOR', author_key
    FROM serving_v1.author

    UNION ALL

    SELECT 'ERA', era_key
    FROM serving_integration_v1.era_v2

)

SELECT

    node_type,

    COUNT(*) AS nodes,

    COUNT(DISTINCT node_key) AS unique_keys,

    COUNT(*) FILTER (
        WHERE NULLIF(BTRIM(node_key), '') IS NULL
    ) AS invalid_keys,

    ARRAY_AGG(
        DISTINCT SPLIT_PART(node_key, ':', 1)
    ) AS key_prefixes

FROM nodes

GROUP BY node_type

ORDER BY node_type;


\echo '=== 2. 전체 노드 간 식별자 충돌 ==='

WITH nodes AS (

    SELECT content_key AS node_key
    FROM serving_v1.content

    UNION ALL

    SELECT concept_key
    FROM serving_v1.concept

    UNION ALL

    SELECT topic_key
    FROM serving_v1.topic

    UNION ALL

    SELECT entity_key
    FROM serving_v1.entity

    UNION ALL

    SELECT author_key
    FROM serving_v1.author

    UNION ALL

    SELECT era_key
    FROM serving_integration_v1.era_v2

)

SELECT

    COUNT(*) AS total_nodes,

    COUNT(DISTINCT node_key) AS unique_keys,

    COUNT(node_key)
        - COUNT(DISTINCT node_key)
        AS duplicate_keys

FROM nodes;


\echo '=== 3. 관계 엔드포인트 무결성 ==='

WITH nodes AS MATERIALIZED (

    SELECT
        'CONTENT' AS node_type,
        content_key AS node_key
    FROM serving_v1.content

    UNION

    SELECT 'CONCEPT', concept_key
    FROM serving_v1.concept

    UNION

    SELECT 'TOPIC', topic_key
    FROM serving_v1.topic

    UNION

    SELECT 'ENTITY', entity_key
    FROM serving_v1.entity

    UNION

    SELECT 'AUTHOR', author_key
    FROM serving_v1.author

    UNION

    SELECT 'ERA', era_key
    FROM serving_integration_v1.era_v2

),

edges AS (

    SELECT

        'CONTENT_CONCEPT' AS edge_group,

        'CONTENT' AS source_type,

        'CONCEPT' AS target_type,

        source_key,

        target_key

    FROM serving_v1.content_concept

    UNION ALL

    SELECT
        'CONCEPT_RELATION',
        'CONCEPT', 'CONCEPT',
        source_key, target_key
    FROM serving_v1.concept_relation

    UNION ALL

    SELECT
        'CONTENT_TOPIC',
        'CONTENT', 'TOPIC',
        source_key, target_key
    FROM serving_v1.content_topic

    UNION ALL

    SELECT
        'B03_TOPIC_CONCEPT',
        'TOPIC', 'CONCEPT',
        source_key, target_key
    FROM serving_integration_v1.topic_concept_link

    UNION ALL

    SELECT
        'B03_MEMBERSHIP',
        'CONTENT', 'CONCEPT',
        source_key, target_key
    FROM serving_integration_v1.topic_concept_membership

    UNION ALL

    SELECT
        'B04_TOPIC_RELATION',
        'TOPIC', 'TOPIC',
        source_key, target_key
    FROM serving_integration_v1.topic_relation_candidate

    UNION ALL

    SELECT
        'CONTENT_ENTITY_V2',
        'CONTENT', 'ENTITY',
        source_key, target_key
    FROM serving_integration_v1.content_entity_pair_v2

    UNION ALL

    SELECT
        'ENTITY_RELATION',
        'ENTITY', 'ENTITY',
        source_key, target_key
    FROM serving_v1.entity_relation

    UNION ALL

    SELECT
        'CONTENT_AUTHOR',
        'CONTENT', 'AUTHOR',
        source_key, target_key
    FROM serving_v1.content_author

    UNION ALL

    SELECT
        'CONTENT_ERA_V2',
        'CONTENT', 'ERA',
        source_key, target_key
    FROM serving_integration_v1.content_era_pair_v2

    UNION ALL

    SELECT
        'ERA_RELATION_V2',
        'ERA', 'ERA',
        source_key, target_key
    FROM serving_integration_v1.era_relation_v2

)

SELECT

    e.edge_group,

    COUNT(*) AS edges,

    COUNT(*) FILTER (

        WHERE s.node_key IS NOT NULL

          AND t.node_key IS NOT NULL

    ) AS valid_endpoints,

    COUNT(*) FILTER (

        WHERE NULLIF(BTRIM(e.source_key), '') IS NULL

    ) AS empty_source,

    COUNT(*) FILTER (

        WHERE NULLIF(BTRIM(e.target_key), '') IS NULL

    ) AS empty_target,

    COUNT(*) FILTER (

        WHERE NULLIF(BTRIM(e.source_key), '') IS NOT NULL

          AND s.node_key IS NULL

    ) AS missing_source,

    COUNT(*) FILTER (

        WHERE NULLIF(BTRIM(e.target_key), '') IS NOT NULL

          AND t.node_key IS NULL

    ) AS missing_target,

    COUNT(*) FILTER (

        WHERE e.source_key = e.target_key

    ) AS self_loops

FROM edges e

LEFT JOIN nodes s

  ON s.node_type = e.source_type

 AND s.node_key = e.source_key

LEFT JOIN nodes t

  ON t.node_type = e.target_type

 AND t.node_key = e.target_key

GROUP BY e.edge_group

ORDER BY e.edge_group;


\echo '=== 4. B03 작품-개념 중복 현황 ==='

WITH existing AS (

    SELECT

        content_id,
        concept_id,

        BOOL_OR(traversal_eligible)
            AS traversal_eligible

    FROM serving_v1.content_concept

    GROUP BY content_id, concept_id

)

SELECT

    COUNT(*) AS b03_memberships,

    COUNT(*) FILTER (

        WHERE e.content_id IS NOT NULL

    ) AS existing_memberships,

    COUNT(*) FILTER (

        WHERE e.traversal_eligible

    ) AS already_traversable,

    COUNT(*) FILTER (

        WHERE e.content_id IS NULL

    ) AS new_memberships

FROM serving_integration_v1.topic_concept_membership b

LEFT JOIN existing e

  ON e.content_id = b.content_id

 AND e.concept_id = b.concept_id;


\echo '=== 5. B04 탐색 정책 보존 확인 ==='

SELECT

    quality_review_status,

    integration_default_candidate_eligible
        AS default_candidate,

    integration_candidate_eligible
        AS expansion_candidate,

    integration_traversal_eligible
        AS traversal,

    COUNT(*) AS relations

FROM serving_integration_v1.topic_relation_candidate

GROUP BY 1, 2, 3, 4

ORDER BY 1, 2, 3, 4;


\echo '=== 6. 도서 저자 그래프 엔드포인트 ==='

SELECT

    has_graph_endpoint,

    identity_status,

    COUNT(*) AS relations,

    COUNT(*) FILTER (
        WHERE traversal_eligible
    ) AS traversal_allowed

FROM serving_v1.content_author

GROUP BY 1, 2

ORDER BY relations DESC;


\echo '=== 7. 통합 뷰 생성용 전체 컬럼 ==='

\pset format unaligned

SELECT

    table_schema || '.' || table_name

    || E'\n  '

    || STRING_AGG(

        column_name || ':' || data_type,

        E'\n  '

        ORDER BY ordinal_position

    )

FROM information_schema.columns

WHERE (

    table_schema = 'serving_v1'

    AND table_name IN (

        'author',
        'content_concept',
        'content_topic',
        'concept_relation'

    )

)

OR (

    table_schema = 'serving_integration_v1'

    AND table_name IN (

        'era_v2',
        'topic_concept_link',
        'topic_concept_membership',
        'topic_relation_candidate',
        'era_relation_v2',
        'content_entity_pair_v2',
        'content_era_pair_v2'

    )

)

GROUP BY table_schema, table_name

ORDER BY table_schema, table_name;

\pset format aligned


ROLLBACK;