\set ON_ERROR_STOP on

BEGIN;

SET LOCAL statement_timeout='300s';
SET LOCAL max_parallel_workers_per_gather=0;
SET LOCAL work_mem='64MB';

CREATE TEMP TABLE ve AS
SELECT * FROM serving_v2.edge;

CREATE TEMP TABLE vn AS
SELECT * FROM serving_v2.node;

CREATE INDEX ON ve(edge_group);
CREATE INDEX ON ve(source_key);
CREATE INDEX ON ve(target_key);
CREATE UNIQUE INDEX ON vn(node_key);

ANALYZE ve;
ANALYZE vn;

\echo === 개념 관계 검증 이력 ===

SELECT review_decision,
       review_policy_version,
       count(*) AS edges,
       count(*) FILTER (
           WHERE semantic_expansion_eligible
       ) AS expansion
FROM ve
WHERE edge_group='CONCEPT_RELATION'
GROUP BY 1,2 ORDER BY 1,2;

\echo === 개념 관계 근거 구조 표본 ===

SELECT edge_key,
       review_id,
       jsonb_typeof(
           properties->'canonical_source_evidence'
       ) AS evidence_type,
       left(
           (properties->'canonical_source_evidence')::text,
           600
       ) AS evidence_sample
FROM ve
WHERE edge_group='CONCEPT_RELATION'
AND graph_export_eligible
LIMIT 2;

\echo === 시대 관계 전체 권한 ===

SELECT edge_group,
       usage_scope,
       graph_export_eligible AS export,
       general_semantic_eligible AS semantic,
       traversal_eligible AS traversal,
       temporal_traversal_eligible AS temporal,
       next_hop_eligible AS next_hop,
       filter_eligible AS filtering,
       rag_eligible AS rag,
       count(*)
FROM ve
WHERE edge_group IN ('CONTENT_ERA','ERA_RELATION')
GROUP BY 1,2,3,4,5,6,7,8,9
ORDER BY 1,2,3;

\echo === 사전 접근 정책 ===

SELECT action,count(*)
FROM dictionary_quality_v1.active_access_policy
WHERE release_id='f98c59fbcdb08092'
GROUP BY 1;

\echo === 접근 제한 위반 ===

WITH restricted AS (
    SELECT 'concept:'||concept_id AS node_key,
           bool_or(action='BLOCK') AS blocked,
           bool_or(action='EXPLICIT_ONLY') AS explicit_only
    FROM dictionary_quality_v1.active_access_policy
    WHERE release_id='f98c59fbcdb08092'
    GROUP BY 1
)
SELECT
    count(DISTINCT e.edge_key) FILTER (
        WHERE r.blocked AND (
            e.graph_export_eligible
            OR e.general_semantic_eligible
            OR e.explicit_exploration_eligible
            OR e.traversal_eligible
            OR e.next_hop_eligible
            OR e.filter_eligible
            OR e.rag_eligible
            OR e.semantic_expansion_eligible
            OR e.temporal_traversal_eligible
            OR e.topic_candidate_eligible
        )
    ) AS blocked_active,
    count(DISTINCT e.edge_key) FILTER (
        WHERE r.explicit_only AND (
            e.general_semantic_eligible
            OR e.semantic_expansion_eligible
            OR e.next_hop_eligible
        )
    ) AS explicit_only_general
FROM ve e
JOIN restricted r
ON r.node_key=e.source_key
OR r.node_key=e.target_key;

\echo === 시대 및 예외 관련 객체 ===

SELECT table_schema,table_name
FROM information_schema.tables
WHERE table_schema IN (
    'serving_integration_v1',
    'dictionary_quality_v1'
)
AND table_name ~ '(era|event|exception)'
ORDER BY 1,2;

ROLLBACK;
