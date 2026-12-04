
\echo '=== 8. 스냅샷 무결성 검증 ==='

CREATE TABLE validation AS

SELECT
    'RELEASE_CONCEPT_COUNT'::text AS check_name,
    ABS(COUNT(*) - 24273)::bigint AS violations
FROM concept

UNION ALL

SELECT
    'MISSING_CONCEPT_ROLE',
    COUNT(*)
FROM concept
WHERE search_role IS NULL

UNION ALL

SELECT
    'ALIAS_NODE_REMAINING',
    COUNT(*)
FROM concept c
JOIN identity_mapping m USING (concept_id)
WHERE m.concept_id <> m.canonical_concept_id

UNION ALL

SELECT
    'MISSING_EDGE_ENDPOINT',
    COUNT(*)
FROM edge e
LEFT JOIN node s
    ON s.node_key = e.source_key
LEFT JOIN node t
    ON t.node_key = e.target_key
WHERE s.node_key IS NULL
   OR t.node_key IS NULL

UNION ALL

SELECT
    'SELF_LOOP',
    COUNT(*)
FROM edge
WHERE source_key = target_key

UNION ALL

SELECT
    'NON_TOPIC_MEMBERSHIP',
    COUNT(*)
FROM membership m
JOIN concept c USING (concept_id)
WHERE c.search_role <> 'TOPIC'
   OR c.access_action IS NOT NULL

UNION ALL

SELECT
    'INVALID_DF_IDF',
    COUNT(*)
FROM concept_df
WHERE df > n
   OR df < 0
   OR idf < 0
   OR idf IS NULL

UNION ALL

SELECT
    'MEDIA_POPULATION_MISSING',
    3 - COUNT(*)
FROM media_population
WHERE eligible_contents > 0;

TABLE validation;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM validation
        WHERE violations <> 0
    ) THEN
        RAISE EXCEPTION 'Snapshot validation failed';
    END IF;
END
$$;


\echo '=== 9. 키워드 정책 확인 ==='

SELECT
    label,
    search_role,
    access_action
FROM concept
WHERE label IN (
    '영화', '연극', '복수극',
    '북극', '반공영화',
    'sf', '비극', '희극',
    '눈', '배', '말', '.'
)
ORDER BY label;


\echo '=== 역할별 실제 일반 탐색 관계 ==='

SELECT
    k.search_role,
    COUNT(*) AS general_edges
FROM edge e
JOIN concept k
    ON k.concept_key = e.target_key
WHERE e.edge_group = 'CONTENT_CONCEPT'
  AND e.general_semantic_eligible
GROUP BY k.search_role
ORDER BY general_edges DESC;


\echo '=== 10. 스냅샷 전체 관계 통계 ==='

SELECT
    edge_group,
    COUNT(*) AS total,

    COUNT(*) FILTER (
        WHERE general_semantic_eligible
    ) AS semantic,

    COUNT(*) FILTER (
        WHERE graph_export_eligible
    ) AS exported,

    COUNT(*) FILTER (
        WHERE topic_candidate_eligible
    ) AS topic_candidate

FROM edge

GROUP BY edge_group
ORDER BY edge_group;


\echo '=== 11. 주요 키워드 매체별 DF / IDF ==='

SELECT
    label,
    media,
    n,
    df,
    ROUND(idf::numeric, 4) AS idf
FROM concept_df
WHERE label IN (
    '가족', '죽음', '우정', '여성',
    '삼각관계', '첫사랑', 'first love',
    '복수', 'revenge', '빈부격차',
    '계급', '한국전쟁'
)
ORDER BY label, media;


\echo '=== 12. 매체별 허브 키워드 TOP 10 ==='

WITH ranked AS (
    SELECT
        *,
        ROW_NUMBER() OVER (
            PARTITION BY media
            ORDER BY df DESC, concept_id
        ) AS rn
    FROM concept_df
)
SELECT
    media,
    rn,
    label,
    df,
    ROUND(idf::numeric, 4) AS idf
FROM ranked
WHERE rn <= 10
ORDER BY media, rn;


\echo '=== 13. 스냅샷 manifest 저장 ==='

CREATE TABLE manifest AS

SELECT jsonb_build_object(
    'snapshot_id',
        'ranking_snapshot_c2241a90_v1',
    'dictionary_release_id',
        'c2241a90dba36274',
    'snapshot_at',
        transaction_timestamp(),
    'transaction_snapshot',
        txid_current_snapshot()::text,
    'nodes',
        (SELECT COUNT(*) FROM node),
    'edges',
        (SELECT COUNT(*) FROM edge),
    'concepts',
        (SELECT COUNT(*) FROM concept),
    'active_concept_relations',
        (SELECT COUNT(*) FROM edge
         WHERE edge_group = 'CONCEPT_RELATION'
           AND semantic_expansion_eligible),
    'content_topic_edges',
        (SELECT COUNT(*) FROM edge
         WHERE edge_group = 'CONTENT_TOPIC'),
    'current_topic_releases',
        (SELECT COUNT(*) FROM topic_release),
    'keyword_memberships',
        (SELECT COUNT(*) FROM membership),
    'idf_rows',
        (SELECT COUNT(*) FROM concept_df),
    'idf_formula',
        'ln((eligible_media_contents+1)/(df+1))',
    'idf_population',
        'contents_with_eligible_topic_membership',
    'validation_passed',
        true
) AS payload;

SELECT jsonb_pretty(payload)
FROM manifest;

COMMIT;

\echo '=== 스냅샷 및 DF/IDF 생성 완료 ==='

