\set ON_ERROR_STOP on
BEGIN;
SET LOCAL statement_timeout='300s';
SET LOCAL max_parallel_workers_per_gather=0;
SET LOCAL work_mem='64MB';

CREATE TEMP TABLE vn AS SELECT * FROM serving_v2.node;
CREATE TEMP TABLE ve AS SELECT * FROM serving_v2.edge;
CREATE UNIQUE INDEX ON vn(node_key);
CREATE UNIQUE INDEX ON ve(edge_key);
CREATE INDEX ON ve(source_key);
CREATE INDEX ON ve(target_key);
ANALYZE vn;
ANALYZE ve;

CREATE TEMP TABLE checks (
    check_name text PRIMARY KEY,
    violations bigint NOT NULL
);

INSERT INTO checks
SELECT 'GRAPH_ENDPOINT_MISSING',count(*)
FROM ve e
LEFT JOIN vn s ON s.node_key=e.source_key
LEFT JOIN vn t ON t.node_key=e.target_key
WHERE s.node_key IS NULL OR t.node_key IS NULL;

INSERT INTO checks
SELECT 'BOOK_BLOCKED_NODE',count(*)
FROM vn JOIN serving_integration_v1.book_blocked_node_v3
USING(node_key);

INSERT INTO checks
SELECT 'BOOK_ELIGIBLE_NODE_MISSING',count(*)
FROM public.book_service_effective_v3 b
LEFT JOIN vn n ON n.node_key='content:'||b.content_id
WHERE b.serving_eligible AND n.node_key IS NULL;

INSERT INTO checks
SELECT 'BOOK_INVALID_REPRESENTATIVE',count(*)
FROM public.book_service_effective_v3 a
LEFT JOIN public.book_service_effective_v3 b
ON b.content_id=a.representative_content_id
WHERE a.service_status='ON'
AND b.serving_eligible IS DISTINCT FROM true;

INSERT INTO checks
SELECT 'BOOK_EXCLUDED_ELIGIBLE',count(*)
FROM public.book_service_effective_v3
WHERE product_excluded AND serving_eligible;

INSERT INTO checks
SELECT 'B03_FORM_LINK',count(*)
FROM serving_integration_v1.topic_concept_link_p8_snapshot
WHERE upper(search_role::text)='FORM';

INSERT INTO checks
SELECT 'B03_GENERAL_PERMISSION',count(*)
FROM ve WHERE edge_group='TOPIC_CONCEPT'
AND (general_semantic_eligible OR explicit_exploration_eligible
OR next_hop_eligible);

INSERT INTO checks
SELECT 'B03_BROAD_PERMISSION',count(*)
FROM ve
WHERE edge_group='CONTENT_CONCEPT'
AND properties->>'membership_origin'='B03_ONLY'
AND properties#>>'{source_evidence,b03,content_type}'='book'
AND EXISTS (
    SELECT 1 FROM dictionary_v2.book_broad_effective_v1 b
    WHERE ve.target_key='concept:'||b.concept_id
)
AND (general_semantic_eligible OR explicit_exploration_eligible
OR traversal_eligible OR next_hop_eligible OR filter_eligible
OR rag_eligible OR semantic_expansion_eligible
OR (graph_export_eligible AND (
    usage_scope IS DISTINCT FROM 'EVIDENCE'
    OR candidate_tier IS DISTINCT FROM 'NONE'
)));

INSERT INTO checks
SELECT 'B04_TRAVERSAL_PERMISSION',count(*)
FROM ve WHERE edge_group='TOPIC_RELATION'
AND (general_semantic_eligible OR traversal_eligible
OR next_hop_eligible);

INSERT INTO checks
SELECT 'B04_DIRECTION',count(*)
FROM ve WHERE edge_group='TOPIC_RELATION'
AND direction_mode IS DISTINCT FROM 'DIRECTED';

INSERT INTO checks
SELECT 'B04_TIER_PERMISSION',count(*)
FROM ve WHERE edge_group='TOPIC_RELATION'
AND (
    topic_candidate_eligible IS DISTINCT FROM
    (candidate_tier IN ('PRIMARY','EXPANSION'))
    OR graph_export_eligible IS DISTINCT FROM topic_candidate_eligible
);

INSERT INTO checks
SELECT 'B04_DUPLICATE_DIRECTION',count(*)
FROM (
    SELECT source_key,target_key FROM ve
    WHERE edge_group='TOPIC_RELATION'
    GROUP BY 1,2 HAVING count(*)>1
) d;

INSERT INTO checks
SELECT 'CONCEPT_RELATION_NEXT_HOP',count(*)
FROM ve WHERE edge_group='CONCEPT_RELATION'
AND next_hop_eligible;

INSERT INTO checks
SELECT 'ENTITY_GENERAL_PERMISSION',count(*)
FROM ve WHERE edge_group='CONTENT_ENTITY'
AND (general_semantic_eligible OR next_hop_eligible);

INSERT INTO checks
SELECT 'AUTHOR_ENTITY_RELATION_EXPORT',count(*)
FROM ve WHERE edge_group IN ('CONTENT_AUTHOR','ENTITY_RELATION')
AND graph_export_eligible;

\echo === V4 POLICY CHECKS ===

SELECT check_name,violations,
       CASE WHEN violations=0 THEN 'PASS' ELSE 'FAIL' END AS result
FROM checks ORDER BY check_name;

\echo === GRAPH NODE SUMMARY ===

SELECT node_type,count(*) AS nodes
FROM vn GROUP BY 1 ORDER BY 1;

\echo === GRAPH EDGE SUMMARY ===

SELECT edge_group,count(*) AS edges,
       count(*) FILTER (WHERE graph_export_eligible) AS exported,
       count(*) FILTER (WHERE general_semantic_eligible) AS semantic,
       count(*) FILTER (WHERE topic_candidate_eligible) AS candidates
FROM ve GROUP BY 1 ORDER BY 1;

\echo === ERA POLICY SUMMARY ===

SELECT edge_group,usage_scope,candidate_tier,count(*)
FROM ve WHERE edge_group IN ('CONTENT_ERA','ERA_RELATION')
GROUP BY 1,2,3 ORDER BY 1,2,3;

\echo === FINAL BASELINE ===

SELECT (SELECT count(*) FROM vn) AS nodes,
       count(*) AS edges,
       count(*) FILTER (WHERE graph_export_eligible) AS exported,
       count(*) FILTER (WHERE topic_candidate_eligible) AS candidates
FROM ve;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM checks WHERE violations<>0) THEN
        RAISE EXCEPTION 'V4 POLICY CHECK FAILED';
    END IF;
    RAISE NOTICE 'V4 CORE POLICY CHECKS PASS';
END $$;

ROLLBACK;
