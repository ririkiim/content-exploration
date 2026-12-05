BEGIN READ ONLY;

SET LOCAL statement_timeout = '120s';

\pset pager off
\timing on


\echo '=== 1. 엔터티 및 저자 관련 실제 테이블 위치 ==='

SELECT
    table_schema,
    table_name,
    table_type
FROM information_schema.tables
WHERE table_schema NOT IN (
    'pg_catalog',
    'information_schema'
)
AND table_name ~* '(entity|author|contributor|person)'
ORDER BY table_schema, table_name;


\echo '=== 2. 작품-엔터티 관계 점수 ==='

SELECT
    content_type,
    relation_type,

    COUNT(*) AS relations,

    COUNT(score) AS scored_relations,

    ROUND(MIN(score)::numeric, 4)
        AS min_score,

    ROUND(AVG(score)::numeric, 4)
        AS avg_score,

    ROUND(MAX(score)::numeric, 4)
        AS max_score,

    COUNT(*) FILTER (
        WHERE next_hop_eligible
    ) AS next_hop_allowed,

    COUNT(*) FILTER (
        WHERE traversal_eligible
    ) AS traversal_allowed

FROM serving_v1.content_entity

GROUP BY content_type, relation_type

ORDER BY content_type, relations DESC;


\echo '=== 3. 관계의 근거 및 신뢰 상태 ==='

SELECT
    relation_type,
    link_role,
    fact_status,
    evidence_status,
    relation_basis,
    policy_version,

    COUNT(*) AS relations

FROM serving_v1.content_entity

GROUP BY
    relation_type,
    link_role,
    fact_status,
    evidence_status,
    relation_basis,
    policy_version

ORDER BY relations DESC;


\echo '=== 4. 인물 식별 현황 ==='

SELECT
    COUNT(*) AS persons,

    COUNT(*) FILTER (
        WHERE wikidata_qid IS NOT NULL
          AND wikidata_qid <> ''
    ) AS persons_with_qid,

    COUNT(DISTINCT canonical_entity_id)
        AS canonical_persons,

    COUNT(DISTINCT entity_name)
        AS distinct_names

FROM serving_v1.entity

WHERE entity_type = 'PERSON';


\echo '=== 5. 동명 인물 노드 존재 여부 ==='

SELECT
    entity_name,

    COUNT(*) AS nodes,

    COUNT(DISTINCT canonical_entity_id)
        AS canonical_ids,

    COUNT(DISTINCT wikidata_qid)
        AS distinct_qids

FROM serving_v1.entity

WHERE entity_type = 'PERSON'

GROUP BY entity_name

HAVING COUNT(*) > 1

ORDER BY nodes DESC, entity_name

LIMIT 20;


\echo '=== 6. 실제 배우 및 감독 관계 근거 샘플 ==='

WITH ranked AS (

    SELECT
        e.*,

        ROW_NUMBER() OVER (
            PARTITION BY relation_type
            ORDER BY
                score DESC NULLS LAST,
                content_entity_id
        ) AS rn

    FROM serving_v1.content_entity e

    WHERE relation_type IN (
        'CAST',
        'DIRECTOR',
        'SCREENWRITER',
        'ORIGINAL_AUTHOR',
        'ORIGINAL_STORY'
    )

)

SELECT jsonb_pretty(

    jsonb_build_object(

        'content_id', content_id,

        'title', title,

        'entity_id', entity_id,

        'canonical_entity_id',
            canonical_entity_id,

        'entity_name', entity_name,

        'relation_type', relation_type,

        'score', score,

        'fact_status', fact_status,

        'evidence_status', evidence_status,

        'relation_basis', relation_basis,

        'next_hop_eligible', next_hop_eligible,

        'evidence', evidence,

        'candidate_evidence', candidate_evidence

    )

)

FROM ranked

WHERE rn <= 2;


\echo '=== 7. 원작 엔터티의 작품 연결 현황 ==='

SELECT
    e.canonical_entity_id,
    e.entity_name,

    COUNT(DISTINCT e.content_id) FILTER (
        WHERE e.content_type = 'movie'
    ) AS movies,

    COUNT(DISTINCT e.content_id) FILTER (
        WHERE e.content_type = 'tv'
    ) AS tv,

    COUNT(DISTINCT e.content_id) FILTER (
        WHERE e.content_type = 'book'
    ) AS books,

    ARRAY_AGG(DISTINCT e.relation_type)
        AS relation_types

FROM serving_v1.content_entity e

WHERE e.entity_type = 'WORK'

GROUP BY
    e.canonical_entity_id,
    e.entity_name

ORDER BY books DESC, movies DESC, tv DESC

LIMIT 30;


\echo '=== 8. 도서 저자 관계 및 식별 정책 ==='

SELECT
    author_role,
    identity_status,
    identity_risk,
    role_basis,
    has_graph_endpoint,
    next_hop_eligible,
    traversal_eligible,

    COUNT(*) AS relations,

    COUNT(DISTINCT content_id) AS works,

    COUNT(DISTINCT author_candidate_id)
        AS candidates

FROM serving_v1.content_author

GROUP BY
    author_role,
    identity_status,
    identity_risk,
    role_basis,
    has_graph_endpoint,
    next_hop_eligible,
    traversal_eligible

ORDER BY relations DESC;


\echo '=== 9. 도서 저자 관계 샘플 ==='

SELECT
    book_title,
    author_name,
    author_role,
    author_candidate_id,
    identity_status,
    identity_risk,
    name_group_work_count,
    has_graph_endpoint,
    next_hop_eligible

FROM serving_v1.content_author

ORDER BY content_id, author_name

LIMIT 20;


\echo '=== 10. 동일 저자의 복수 작품 연결 후보 ==='

SELECT
    author_candidate_id,

    MIN(author_name) AS author_name,

    COUNT(DISTINCT content_id) AS works,

    ARRAY_AGG(DISTINCT identity_status)
        AS identity_statuses,

    ARRAY_AGG(DISTINCT identity_risk)
        AS identity_risks

FROM serving_v1.content_author

WHERE author_candidate_id IS NOT NULL
  AND author_role = 'AUTHOR'

GROUP BY author_candidate_id

HAVING COUNT(DISTINCT content_id) > 1

ORDER BY works DESC

LIMIT 20;


ROLLBACK;