
\pset pager off
\timing on

BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;

SET LOCAL statement_timeout = '1200s';


\echo '=== 1. 전체 노드 ID 무결성 ==='

WITH nodes AS MATERIALIZED (

    SELECT 'content' AS node_type, content_key AS node_key
    FROM serving_v1.content

    UNION ALL
    SELECT 'concept', concept_key
    FROM serving_v1.concept

    UNION ALL
    SELECT 'topic', topic_key
    FROM serving_v1.topic

    UNION ALL
    SELECT 'entity', entity_key
    FROM serving_v1.entity

    UNION ALL
    SELECT 'author', author_key
    FROM serving_v1.author

    UNION ALL
    SELECT 'era', era_key
    FROM serving_v1.era

)

SELECT
    node_type,
    count(*) AS total,
    count(DISTINCT node_key) AS unique_keys,

    count(node_key)
        - count(DISTINCT node_key) AS duplicates,

    count(*) FILTER (
        WHERE node_key IS NULL
    ) AS null_keys

FROM nodes
GROUP BY node_type
ORDER BY node_type;


\echo '=== 2. 전체 관계 Endpoint 검증 ==='

WITH nodes AS MATERIALIZED (

    SELECT content_key AS node_key
    FROM serving_v1.content

    UNION
    SELECT concept_key
    FROM serving_v1.concept

    UNION
    SELECT topic_key
    FROM serving_v1.topic

    UNION
    SELECT entity_key
    FROM serving_v1.entity

    UNION
    SELECT author_key
    FROM serving_v1.author

    UNION
    SELECT era_key
    FROM serving_v1.era

),

edges AS MATERIALIZED (

    SELECT
        'content_concept' AS edge_type,
        source_key,
        target_key,
        traversal_eligible
    FROM serving_v1.content_concept

    UNION ALL
    SELECT 'concept_relation',
        source_key, target_key, traversal_eligible
    FROM serving_v1.concept_relation

    UNION ALL
    SELECT 'content_topic',
        source_key, target_key, traversal_eligible
    FROM serving_v1.content_topic

    UNION ALL
    SELECT 'topic_concept',
        source_key, target_key, traversal_eligible
    FROM serving_v1.topic_concept

    UNION ALL
    SELECT 'topic_relation',
        source_key, target_key, traversal_eligible
    FROM serving_v1.topic_relation

    UNION ALL
    SELECT 'content_entity',
        source_key, target_key, traversal_eligible
    FROM serving_v1.content_entity

    UNION ALL
    SELECT 'entity_relation',
        source_key, target_key, traversal_eligible
    FROM serving_v1.entity_relation

    UNION ALL
    SELECT 'content_author',
        source_key, target_key, traversal_eligible
    FROM serving_v1.content_author

    UNION ALL
    SELECT 'content_era',
        source_key, target_key, traversal_eligible
    FROM serving_v1.content_era

    UNION ALL
    SELECT 'era_relation',
        source_key, target_key, traversal_eligible
    FROM serving_v1.era_relation

)

SELECT
    e.edge_type,
    count(*) AS total,

    count(*) FILTER (
        WHERE e.traversal_eligible IS TRUE
    ) AS traversal_allowed,

    count(*) FILTER (
        WHERE e.source_key IS NULL
    ) AS null_source,

    count(*) FILTER (
        WHERE e.target_key IS NULL
    ) AS null_target,

    count(*) FILTER (
        WHERE e.source_key IS NOT NULL
          AND s.node_key IS NULL
    ) AS orphan_source,

    count(*) FILTER (
        WHERE e.target_key IS NOT NULL
          AND t.node_key IS NULL
    ) AS orphan_target,

    count(*) FILTER (
        WHERE e.source_key = e.target_key
    ) AS self_loops,

    count(*) FILTER (
        WHERE e.traversal_eligible IS TRUE
          AND (
              s.node_key IS NULL
              OR t.node_key IS NULL
          )
    ) AS invalid_traversal

FROM edges e

LEFT JOIN nodes s
    ON s.node_key = e.source_key

LEFT JOIN nodes t
    ON t.node_key = e.target_key

GROUP BY e.edge_type
ORDER BY e.edge_type;


\echo '=== 3. 주요 관계 중복 확인 ==='

WITH edges AS (

    SELECT
        'content_concept' AS edge_type,
        source_key,
        target_key
    FROM serving_v1.content_concept

    UNION ALL
    SELECT 'concept_relation',
        source_key, target_key
    FROM serving_v1.concept_relation

    UNION ALL
    SELECT 'content_topic',
        source_key, target_key
    FROM serving_v1.content_topic

    UNION ALL
    SELECT 'topic_concept',
        source_key, target_key
    FROM serving_v1.topic_concept

    UNION ALL
    SELECT 'topic_relation',
        source_key, target_key
    FROM serving_v1.topic_relation

),

grouped AS (

    SELECT
        edge_type,
        source_key,
        target_key,
        count(*) AS n

    FROM edges
    GROUP BY 1, 2, 3

)

SELECT
    edge_type,
    sum(n) AS total_rows,
    count(*) AS unique_pairs,

    count(*) FILTER (
        WHERE n > 1
    ) AS duplicate_pair_groups,

    sum(n - 1) AS extra_rows

FROM grouped
GROUP BY edge_type
ORDER BY edge_type;


\echo '=== 4. 탐색 및 시대 정책 검증 ==='

SELECT
    'B03_UNAPPROVED_TRAVERSAL' AS check_name,
    count(*) AS violations
FROM serving_v1.topic_concept
WHERE traversal_eligible IS TRUE

UNION ALL

SELECT
    'B04_UNAPPROVED_TRAVERSAL',
    count(*)
FROM serving_v1.topic_relation
WHERE traversal_eligible IS TRUE

UNION ALL

SELECT
    'TEMPORAL_CONFLICT_TRAVERSAL',
    count(*)
FROM serving_v1.concept_relation
WHERE block_direct_temporal_hop IS TRUE
  AND traversal_eligible IS TRUE

UNION ALL

SELECT
    'ERA_GENERAL_TRAVERSAL',
    count(*)
FROM serving_v1.content_era
WHERE traversal_eligible IS TRUE

UNION ALL

SELECT
    'ERA_RELATION_GENERAL_TRAVERSAL',
    count(*)
FROM serving_v1.era_relation
WHERE traversal_eligible IS TRUE

UNION ALL

SELECT
    'BOOK_ERA_NOISE_POLICY',
    count(*)
FROM serving_v1.content_era
WHERE bibliographic_noise_risk IS TRUE
  AND (
      graph_export_eligible IS TRUE
      OR rag_text_eligible IS TRUE
      OR setting_filter_eligible IS TRUE
      OR traversal_eligible IS TRUE
  )

UNION ALL

SELECT
    'CONVENTIONAL_ERA_STRICT_FILTER',
    count(*)
FROM serving_v1.era
WHERE precision = 'CONVENTIONAL_YEAR_ENVELOPE'
  AND year_range_filterable IS TRUE

UNION ALL

SELECT
    'AUTHOR_ENDPOINT_POLICY',
    count(*)
FROM serving_v1.content_author
WHERE has_graph_endpoint
      IS DISTINCT FROM (target_key IS NOT NULL);


\echo '=== 5. 수동 시대 충돌 보정 보존 여부 ==='

SELECT
    count(*) AS override_rows,

    count(*) FILTER (
        WHERE block_direct_temporal_hop IS TRUE
          AND traversal_eligible IS FALSE
    ) AS correctly_blocked

FROM serving_v1.concept_relation

WHERE temporal_check_basis =
    'serving_v1_reviewed_temporal_override';


\echo '=== 6. RAG 문서 무결성 ==='

SELECT
    count(*) AS documents,

    count(DISTINCT document_id)
        AS unique_documents,

    count(DISTINCT content_id)
        AS unique_contents,

    count(*) FILTER (
        WHERE NULLIF(btrim(document_text), '') IS NULL
    ) AS empty_documents

FROM serving_v1.rag_document;


\echo '=== 7. 콘텐츠와 RAG 문서 동기화 ==='

SELECT

    count(*) FILTER (
        WHERE r.content_id IS NULL
    ) AS missing_rag_documents,

    count(*) FILTER (
        WHERE c.content_id IS NULL
    ) AS orphan_rag_documents,

    count(*) FILTER (
        WHERE c.content_id IS NOT NULL
          AND r.content_id IS NOT NULL
          AND c.content_type IS DISTINCT FROM r.content_type
    ) AS content_type_mismatches

FROM serving_v1.content c

FULL JOIN serving_v1.rag_document r
    ON c.content_id = r.content_id;


\echo '=== 8. 활성 LLM 토픽 개수 동기화 ==='

WITH active AS (

    SELECT
        content_id,
        count(*) AS topic_count

    FROM enrichment.active_topics
    GROUP BY content_id

)

SELECT

    count(*) FILTER (
        WHERE a.content_id IS NOT NULL
          AND r.content_id IS NULL
    ) AS missing_rag_documents,

    count(*) FILTER (
        WHERE r.content_id IS NOT NULL
          AND r.topic_count <>
              COALESCE(a.topic_count, 0)
    ) AS topic_count_mismatches

FROM serving_v1.rag_document r

FULL JOIN active a
    ON a.content_id = r.content_id;


\echo '=== 9. 활성 LLM 토픽 ID 및 Release 동기화 ==='

WITH active AS MATERIALIZED (

    SELECT
        content_id,
        topic_id::text AS topic_id,
        release_id::text AS release_id,
        release_version::text AS release_version

    FROM enrichment.active_topics

),

rag_topics AS MATERIALIZED (

    SELECT
        r.content_id,
        t.item ->> 'topic_id' AS topic_id,
        t.item ->> 'release_id' AS release_id,
        t.item ->> 'release_version' AS release_version

    FROM serving_v1.rag_document r

    CROSS JOIN LATERAL
        jsonb_array_elements(
            r.metadata -> 'topics'
        ) AS t(item)

)

SELECT
    'MISSING_ACTIVE_TOPIC_IN_RAG' AS check_name,
    count(*) AS mismatches
FROM (

    SELECT * FROM active
    EXCEPT ALL
    SELECT * FROM rag_topics

) s

UNION ALL

SELECT
    'STALE_OR_EXTRA_RAG_TOPIC',
    count(*)
FROM (

    SELECT * FROM rag_topics
    EXCEPT ALL
    SELECT * FROM active

) s;


\echo '=== 10. RAG 시대 메타데이터 정책 ==='

SELECT count(*) AS policy_violations

FROM serving_v1.rag_document r

CROSS JOIN LATERAL
    jsonb_array_elements(
        r.metadata -> 'eras'
    ) AS e(item)

WHERE e.item ->> 'bibliographic_noise_risk' = 'true'
  AND e.item ->> 'rag_text_eligible' = 'true';


\echo '=== 11. 최종 서빙 객체 수 ==='

SELECT
    CASE c.relkind
        WHEN 'v' THEN 'VIEW'
        WHEN 'm' THEN 'MATERIALIZED VIEW'
    END AS object_type,

    count(*) AS total

FROM pg_class c
JOIN pg_namespace n
    ON c.relnamespace = n.oid

WHERE n.nspname = 'serving_v1'
  AND c.relkind IN ('v', 'm')

GROUP BY c.relkind;


COMMIT;
