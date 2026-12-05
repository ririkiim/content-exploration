
BEGIN ISOLATION LEVEL REPEATABLE READ;

SET LOCAL statement_timeout='600s';
SET LOCAL lock_timeout='5s';
SET LOCAL max_parallel_workers_per_gather=0;
SET LOCAL work_mem='64MB';

CREATE SCHEMA graph_store_v1;

CREATE TABLE graph_store_v1.release (
    release_key text PRIMARY KEY,
    status text NOT NULL CHECK (
        status IN ('STAGED','ACTIVE','RETIRED')
    ),
    content_policy_version text NOT NULL
        REFERENCES content_policy_v1.release(policy_version),
    source_version text NOT NULL,
    node_count bigint NOT NULL,
    edge_count bigint NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

\echo === 1. Materialize nodes ===

CREATE TABLE graph_store_v1.node AS
SELECT * FROM serving_v2.node;

ALTER TABLE graph_store_v1.node
ADD PRIMARY KEY(node_key);

\echo === 2. Materialize edges ===

CREATE TABLE graph_store_v1.edge AS
SELECT * FROM serving_v2.edge;

ALTER TABLE graph_store_v1.edge
ADD PRIMARY KEY(edge_key);

ALTER TABLE graph_store_v1.edge
    ALTER COLUMN source_key SET NOT NULL,
    ALTER COLUMN target_key SET NOT NULL;

ALTER TABLE graph_store_v1.edge
ADD CONSTRAINT graph_edge_source_fk
FOREIGN KEY(source_key)
REFERENCES graph_store_v1.node(node_key);

ALTER TABLE graph_store_v1.edge
ADD CONSTRAINT graph_edge_target_fk
FOREIGN KEY(target_key)
REFERENCES graph_store_v1.node(node_key);

\echo === 3. Build indexes ===

CREATE INDEX graph_node_native_idx
ON graph_store_v1.node(node_type,native_id);

CREATE INDEX graph_edge_source_idx
ON graph_store_v1.edge(source_key,edge_group);

CREATE INDEX graph_edge_target_idx
ON graph_store_v1.edge(target_key,edge_group);

CREATE INDEX graph_edge_pair_idx
ON graph_store_v1.edge(canonical_pair_key);

CREATE INDEX graph_edge_semantic_idx
ON graph_store_v1.edge(source_key,score DESC NULLS LAST)
WHERE graph_export_eligible
  AND general_semantic_eligible;

CREATE INDEX graph_edge_explicit_idx
ON graph_store_v1.edge(source_key,edge_group)
WHERE graph_export_eligible
  AND explicit_exploration_eligible;

CREATE INDEX graph_edge_topic_candidate_idx
ON graph_store_v1.edge(
    source_key,candidate_tier,score DESC NULLS LAST
)
WHERE graph_export_eligible
  AND topic_candidate_eligible;

ANALYZE graph_store_v1.node;
ANALYZE graph_store_v1.edge;

\echo === 4. Exact regression comparison ===

CREATE TEMP TABLE graph_checks AS

SELECT 'NODE_ADDED' AS check_name,count(*) AS violations
FROM (
    SELECT * FROM graph_store_v1.node
    EXCEPT ALL
    SELECT * FROM serving_v2.node
) d

UNION ALL

SELECT 'NODE_REMOVED',count(*)
FROM (
    SELECT * FROM serving_v2.node
    EXCEPT ALL
    SELECT * FROM graph_store_v1.node
) d

UNION ALL

SELECT 'EDGE_ADDED',count(*)
FROM (
    SELECT * FROM graph_store_v1.edge
    EXCEPT ALL
    SELECT * FROM serving_v2.edge
) d

UNION ALL

SELECT 'EDGE_REMOVED',count(*)
FROM (
    SELECT * FROM serving_v2.edge
    EXCEPT ALL
    SELECT * FROM graph_store_v1.edge
) d

UNION ALL

SELECT 'BLOCKED_NODE_PRESENT',count(*)
FROM graph_store_v1.node n
JOIN content_policy_v1.blocked_node b USING(node_key)

UNION ALL

SELECT 'BLOCKED_EDGE_ENDPOINT',count(*)
FROM graph_store_v1.edge e
WHERE EXISTS (
    SELECT 1
    FROM content_policy_v1.blocked_node b
    WHERE b.node_key=e.source_key
       OR b.node_key=e.target_key
)

UNION ALL

SELECT 'NODE_COUNT_DIFF',abs(count(*)-206175)
FROM graph_store_v1.node

UNION ALL

SELECT 'EDGE_COUNT_DIFF',abs(count(*)-752484)
FROM graph_store_v1.edge;

TABLE graph_checks;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM graph_checks WHERE violations<>0
    ) THEN
        RAISE EXCEPTION 'Graph materialization regression failed';
    END IF;
END $$;

\echo === 5. Register staged graph release ===

INSERT INTO graph_store_v1.release (
    release_key,status,content_policy_version,
    source_version,node_count,edge_count
)
VALUES (
    'graph-store-v1-initial',
    'STAGED',
    'content-eligibility-v1',
    'frozen-v4',
    (SELECT count(*) FROM graph_store_v1.node),
    (SELECT count(*) FROM graph_store_v1.edge)
);

\echo === 6. Actual storage size ===

SELECT t,
       pg_size_pretty(pg_table_size(t::regclass)) AS table_size,
       pg_size_pretty(pg_indexes_size(t::regclass)) AS index_size,
       pg_size_pretty(pg_total_relation_size(t::regclass)) AS total_size
FROM (
    VALUES ('graph_store_v1.node'),
           ('graph_store_v1.edge')
) x(t);

\echo === 7. Export permission summary ===

SELECT edge_group,
       count(*) AS total,
       count(*) FILTER (
           WHERE graph_export_eligible
       ) AS exportable
FROM graph_store_v1.edge
GROUP BY edge_group ORDER BY edge_group;

COMMIT;

\echo === R07-B-D GRAPH STORE STAGED PASS ===
