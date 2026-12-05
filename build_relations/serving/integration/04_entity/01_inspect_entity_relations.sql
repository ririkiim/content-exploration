BEGIN READ ONLY;

SET LOCAL statement_timeout = '120s';

\pset pager off
\timing on


\echo '=== 1. 엔터티 테이블 구조 ==='

SELECT
    table_name,
    ordinal_position,
    column_name,
    data_type
FROM information_schema.columns
WHERE table_schema = 'serving_v1'
  AND table_name IN (
      'entity',
      'content_entity',
      'entity_relation',
      'author_candidate',
      'content_author'
  )
ORDER BY table_name, ordinal_position;


\echo '=== 2. 엔터티 유형별 수량 ==='

SELECT
    COALESCE(
        j ->> 'entity_type',
        j ->> 'entity_kind',
        'UNKNOWN'
    ) AS entity_type,

    COUNT(*) AS entities

FROM (
    SELECT to_jsonb(e) AS j
    FROM serving_v1.entity e
) x
GROUP BY 1
ORDER BY entities DESC;


\echo '=== 3. 작품 - 엔터티 관계 분포 ==='

WITH relations AS MATERIALIZED (

    SELECT to_jsonb(e) AS j
    FROM serving_v1.content_entity e

)

SELECT
    j ->> 'content_type' AS content_type,

    j ->> 'relation_type' AS relation_type,

    j ->> 'entity_role' AS entity_role,

    j ->> 'source_layer' AS source_layer,

    j ->> 'status' AS status,

    j ->> 'traversal_eligible' AS traversal_eligible,

    COUNT(*) AS relations

FROM relations

GROUP BY 1, 2, 3, 4, 5, 6

ORDER BY relations DESC;


\echo '=== 4. 엔터티 - 엔터티 관계 분포 ==='

SELECT
    j ->> 'relation_type' AS relation_type,

    j ->> 'status' AS status,

    j ->> 'traversal_eligible' AS traversal_eligible,

    COUNT(*) AS relations

FROM (
    SELECT to_jsonb(e) AS j
    FROM serving_v1.entity_relation e
) x

GROUP BY 1, 2, 3

ORDER BY relations DESC;


\echo '=== 5. 저자 후보 상태 ==='

SELECT
    j ->> 'status' AS status,

    j ->> 'candidate_status' AS candidate_status,

    j ->> 'mapping_status' AS mapping_status,

    COUNT(*) AS candidates

FROM (
    SELECT to_jsonb(a) AS j
    FROM serving_v1.author_candidate a
) x

GROUP BY 1, 2, 3

ORDER BY candidates DESC;


\echo '=== 6. 작품 - 저자 관계 분포 ==='

SELECT
    j ->> 'content_type' AS content_type,

    j ->> 'relation_type' AS relation_type,

    j ->> 'status' AS status,

    j ->> 'endpoint_status' AS endpoint_status,

    j ->> 'contributor_role' AS contributor_role,

    j ->> 'traversal_eligible' AS traversal_eligible,

    COUNT(*) AS relations

FROM (
    SELECT to_jsonb(a) AS j
    FROM serving_v1.content_author a
) x

GROUP BY 1, 2, 3, 4, 5, 6

ORDER BY relations DESC;


\echo '=== 7. 실제 엔터티 데이터 샘플 ==='

SELECT jsonb_pretty(to_jsonb(e))
FROM serving_v1.entity e
LIMIT 3;


\echo '=== 8. 작품 - 엔터티 샘플 ==='

SELECT jsonb_pretty(to_jsonb(e))
FROM serving_v1.content_entity e
LIMIT 5;


\echo '=== 9. 엔터티 - 엔터티 샘플 ==='

SELECT jsonb_pretty(to_jsonb(e))
FROM serving_v1.entity_relation e
LIMIT 5;


\echo '=== 10. 저자 후보 샘플 ==='

SELECT jsonb_pretty(to_jsonb(a))
FROM serving_v1.author_candidate a
LIMIT 5;


\echo '=== 11. 작품 - 저자 샘플 ==='

SELECT jsonb_pretty(to_jsonb(a))
FROM serving_v1.content_author a
LIMIT 5;


ROLLBACK;