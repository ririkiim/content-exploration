BEGIN READ ONLY;

SET LOCAL statement_timeout = '180s';

\pset pager off
\timing on


\echo '=== 1. 기존 서빙 및 통합 객체 현황 ==='

SELECT

    n.nspname AS schema_name,

    c.relname AS object_name,

    CASE c.relkind
        WHEN 'r' THEN 'TABLE'
        WHEN 'v' THEN 'VIEW'
        WHEN 'm' THEN 'MATERIALIZED_VIEW'
        WHEN 'p' THEN 'PARTITIONED_TABLE'
    END AS object_type

FROM pg_class c

JOIN pg_namespace n
  ON n.oid = c.relnamespace

WHERE n.nspname IN (
    'serving_v1',
    'serving_integration_v1'
)

AND c.relkind IN ('r', 'v', 'm', 'p')

ORDER BY 1, 2;


\echo '=== 2. 기존 콘텐츠 구성 ==='

SELECT

    content_type,

    COUNT(*) AS contents,

    COUNT(DISTINCT content_id)
        AS unique_content_ids,

    COUNT(DISTINCT content_key)
        AS unique_content_keys,

    COUNT(*) FILTER (
        WHERE has_overview
    ) AS with_overview,

    COUNT(*) FILTER (
        WHERE has_image
    ) AS with_image

FROM serving_v1.content

GROUP BY content_type

ORDER BY content_type;


\echo '=== 3. 기존 노드 데이터 규모 ==='

SELECT 'CONTENT' AS node_type, COUNT(*) AS rows
FROM serving_v1.content

UNION ALL

SELECT 'CONCEPT', COUNT(*)
FROM serving_v1.concept

UNION ALL

SELECT 'TOPIC', COUNT(*)
FROM serving_v1.topic

UNION ALL

SELECT 'ENTITY', COUNT(*)
FROM serving_v1.entity

UNION ALL

SELECT 'AUTHOR_CANDIDATE', COUNT(*)
FROM serving_v1.author

UNION ALL

SELECT 'ERA_V1', COUNT(*)
FROM serving_v1.era

UNION ALL

SELECT 'ERA_V2', COUNT(*)
FROM serving_integration_v1.era_v2;


\echo '=== 4. 기존 관계 데이터 규모 ==='

SELECT
    'CONTENT_CONCEPT' AS relation_type,
    COUNT(*) AS rows
FROM serving_v1.content_concept

UNION ALL

SELECT 'CONCEPT_RELATION', COUNT(*)
FROM serving_v1.concept_relation

UNION ALL

SELECT 'CONTENT_TOPIC', COUNT(*)
FROM serving_v1.content_topic

UNION ALL

SELECT 'TOPIC_CONCEPT', COUNT(*)
FROM serving_v1.topic_concept

UNION ALL

SELECT 'TOPIC_RELATION', COUNT(*)
FROM serving_v1.topic_relation

UNION ALL

SELECT 'CONTENT_ENTITY', COUNT(*)
FROM serving_v1.content_entity

UNION ALL

SELECT 'ENTITY_RELATION', COUNT(*)
FROM serving_v1.entity_relation

UNION ALL

SELECT 'CONTENT_AUTHOR', COUNT(*)
FROM serving_v1.content_author

UNION ALL

SELECT 'CONTENT_ERA', COUNT(*)
FROM serving_v1.content_era

UNION ALL

SELECT 'ERA_RELATION', COUNT(*)
FROM serving_v1.era_relation;


\echo '=== 5. 신규 통합 관계 규모 ==='

SELECT
    'B03_TOPIC_CONCEPT_LINK' AS relation_type,
    COUNT(*) AS rows
FROM serving_integration_v1.topic_concept_link

UNION ALL

SELECT 'B03_MEMBERSHIP', COUNT(*)
FROM serving_integration_v1.topic_concept_membership

UNION ALL

SELECT 'B04_TOPIC_RELATION', COUNT(*)
FROM serving_integration_v1.topic_relation_candidate

UNION ALL

SELECT 'CONTENT_ERA_V2', COUNT(*)
FROM serving_integration_v1.content_era_v2

UNION ALL

SELECT 'CONTENT_ERA_PAIR_V2', COUNT(*)
FROM serving_integration_v1.content_era_pair_v2

UNION ALL

SELECT 'ERA_RELATION_V2', COUNT(*)
FROM serving_integration_v1.era_relation_v2

UNION ALL

SELECT 'CONTENT_ENTITY_V2', COUNT(*)
FROM serving_integration_v1.content_entity_v2

UNION ALL

SELECT 'CONTENT_ENTITY_PAIR_V2', COUNT(*)
FROM serving_integration_v1.content_entity_pair_v2;


\echo '=== 6. 노드 식별자 및 관계 정책 컬럼 ==='

SELECT

    table_schema,
    table_name,

    STRING_AGG(
        column_name || ':' || data_type,
        ', '
        ORDER BY ordinal_position
    ) AS relevant_columns

FROM information_schema.columns

WHERE table_schema IN (
    'serving_v1',
    'serving_integration_v1'
)

AND table_name IN (

    'content',
    'concept',
    'topic',
    'entity',
    'author',
    'era',
    'era_v2',

    'content_concept',
    'concept_relation',
    'content_topic',
    'topic_concept_link',
    'topic_concept_membership',
    'topic_relation_candidate',

    'content_entity_pair_v2',
    'entity_relation',
    'content_author',

    'content_era_pair_v2',
    'era_relation_v2'

)

AND (

    column_name LIKE '%key%'

    OR column_name LIKE '%_id'

    OR column_name LIKE '%eligible%'

    OR column_name LIKE '%status%'

    OR column_name LIKE '%policy%'

    OR column_name LIKE '%tier%'

    OR column_name LIKE '%scope%'

    OR column_name LIKE '%type%'

    OR column_name IN (
        'weight',
        'score',
        'ce_score',
        'service_activated',
        'selected',
        'accepted'
    )

)

GROUP BY table_schema, table_name

ORDER BY table_schema, table_name;


\echo '=== 7. 기존 개념 탐색 정책 ==='

SELECT

    source_layer,

    rule_id,

    usage_scope,

    COUNT(*) AS relations,

    COUNT(*) FILTER (
        WHERE traversal_eligible
    ) AS traversal_allowed,

    COUNT(*) FILTER (
        WHERE block_direct_temporal_hop
    ) AS temporal_blocked

FROM serving_v1.concept_relation

GROUP BY 1, 2, 3

ORDER BY 1, 2, 3;


\echo '=== 8. 시대 및 엔터티 활용 정책 ==='

SELECT

    'ERA' AS relation_group,

    COUNT(*) AS total,

    COUNT(*) FILTER (
        WHERE graph_export_eligible
    ) AS graph_allowed

FROM serving_integration_v1.content_era_pair_v2

UNION ALL

SELECT

    'ENTITY',

    COUNT(*),

    COUNT(*) FILTER (
        WHERE graph_export_eligible
    )

FROM serving_integration_v1.content_entity_pair_v2;


ROLLBACK;