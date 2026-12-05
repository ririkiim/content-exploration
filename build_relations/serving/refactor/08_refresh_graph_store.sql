
BEGIN;
SET LOCAL statement_timeout='600s';
SET LOCAL lock_timeout='5s';
SET LOCAL work_mem='64MB';
SET LOCAL max_parallel_workers_per_gather=0;

CREATE TABLE graph_store_v1.refresh_log (
    refresh_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    release_key text NOT NULL
        REFERENCES graph_store_v1.release(release_key),
    changes jsonb NOT NULL,
    refreshed_at timestamptz NOT NULL DEFAULT now()
);

CREATE FUNCTION graph_store_v1.refresh_graph()
RETURNS jsonb
LANGUAGE plpgsql
AS $$
DECLARE
    n_node_insert bigint;
    n_node_update bigint;
    n_node_delete bigint;
    n_edge_insert bigint;
    n_edge_update bigint;
    n_edge_delete bigint;
    result jsonb;
BEGIN
    IF current_setting('transaction_isolation')
        NOT IN ('repeatable read','serializable')
    THEN
        RAISE EXCEPTION 'REPEATABLE READ transaction required';
    END IF;

    PERFORM pg_advisory_xact_lock(
        hashtextextended('content_policy_v1.refresh',0)
    );

    LOCK TABLE graph_store_v1.node,
               graph_store_v1.edge
    IN SHARE ROW EXCLUSIVE MODE;

    IF NOT EXISTS (
        SELECT 1
        FROM content_policy_v1.release
        WHERE policy_version='content-eligibility-v1'
          AND status='ACTIVE'
    ) THEN
        RAISE EXCEPTION 'Active content policy missing';
    END IF;

    CREATE TEMP TABLE next_graph_node
    ON COMMIT DROP AS
    SELECT * FROM serving_v2.node;

    ALTER TABLE next_graph_node
    ADD PRIMARY KEY(node_key);

    CREATE TEMP TABLE next_graph_edge
    ON COMMIT DROP AS
    SELECT * FROM serving_v2.edge;

    ALTER TABLE next_graph_edge
    ADD PRIMARY KEY(edge_key);

    ANALYZE next_graph_node;
    ANALYZE next_graph_edge;

    IF EXISTS (
        SELECT 1 FROM next_graph_edge e
        LEFT JOIN next_graph_node s
            ON s.node_key=e.source_key
        LEFT JOIN next_graph_node t
            ON t.node_key=e.target_key
        WHERE s.node_key IS NULL OR t.node_key IS NULL
    ) THEN
        RAISE EXCEPTION 'Graph endpoint missing';
    END IF;

    IF EXISTS (
        SELECT 1 FROM next_graph_node n
        JOIN content_policy_v1.blocked_node b
            USING(node_key)
    ) THEN
        RAISE EXCEPTION 'Blocked node in graph';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM next_graph_node n
        WHERE n.node_type='CONTENT'
          AND NOT content_policy_v1.is_eligible(
              n.native_id::bigint,'serving'
          )
    ) THEN
        RAISE EXCEPTION 'Ineligible content in graph';
    END IF;

    IF EXISTS (
        SELECT 1 FROM next_graph_node n
        LEFT JOIN content_policy_v1.topic_owner o
            ON n.node_key='topic:'||o.topic_id
        WHERE n.node_type='TOPIC'
          AND (
              o.topic_id IS NULL
              OR NOT content_policy_v1.is_eligible(
                  o.content_id,'serving'
              )
          )
    ) THEN
        RAISE EXCEPTION 'Ineligible or unowned topic';
    END IF;

    -- 기존에 없던 노드 추가
    INSERT INTO graph_store_v1.node
    SELECT n.*
    FROM next_graph_node n
    WHERE NOT EXISTS (
        SELECT 1 FROM graph_store_v1.node o
        WHERE o.node_key=n.node_key
    );

    GET DIAGNOSTICS n_node_insert=ROW_COUNT;

    -- 변경된 노드만 수정
    UPDATE graph_store_v1.node o
    SET node_type=n.node_type,
        node_subtype=n.node_subtype,
        native_id=n.native_id,
        display_label=n.display_label,
        properties=n.properties,
        source_view=n.source_view,
        label_fallback_used=n.label_fallback_used
    FROM next_graph_node n
    WHERE o.node_key=n.node_key
      AND o IS DISTINCT FROM n;

    GET DIAGNOSTICS n_node_update=ROW_COUNT;

    -- 제거 대상 관계 먼저 삭제
    DELETE FROM graph_store_v1.edge o
    WHERE NOT EXISTS (
        SELECT 1 FROM next_graph_edge n
        WHERE n.edge_key=o.edge_key
    );

    GET DIAGNOSTICS n_edge_delete=ROW_COUNT;

    -- 신규 관계 추가
    INSERT INTO graph_store_v1.edge
    SELECT n.*
    FROM next_graph_edge n
    WHERE NOT EXISTS (
        SELECT 1 FROM graph_store_v1.edge o
        WHERE o.edge_key=n.edge_key
    );

    GET DIAGNOSTICS n_edge_insert=ROW_COUNT;

    -- 변경된 관계만 수정
    UPDATE graph_store_v1.edge o
    SET canonical_pair_key=n.canonical_pair_key,
        edge_group=n.edge_group,
        source_key=n.source_key,
        target_key=n.target_key,
        relation_type=n.relation_type,
        direction_mode=n.direction_mode,
        score=n.score,
        usage_scope=n.usage_scope,
        candidate_tier=n.candidate_tier,
        graph_export_eligible=n.graph_export_eligible,
        general_semantic_eligible=n.general_semantic_eligible,
        explicit_exploration_eligible=n.explicit_exploration_eligible,
        traversal_eligible=n.traversal_eligible,
        next_hop_eligible=n.next_hop_eligible,
        filter_eligible=n.filter_eligible,
        rag_eligible=n.rag_eligible,
        evidence_count=n.evidence_count,
        properties=n.properties,
        policy_version=n.policy_version,
        review_id=n.review_id,
        review_decision=n.review_decision,
        review_policy_version=n.review_policy_version,
        semantic_expansion_eligible=n.semantic_expansion_eligible,
        temporal_traversal_eligible=n.temporal_traversal_eligible,
        topic_candidate_eligible=n.topic_candidate_eligible
    FROM next_graph_edge n
    WHERE o.edge_key=n.edge_key
      AND o IS DISTINCT FROM n;

    GET DIAGNOSTICS n_edge_update=ROW_COUNT;

    -- 관계 정리 이후 제거 대상 노드 삭제
    DELETE FROM graph_store_v1.node o
    WHERE NOT EXISTS (
        SELECT 1 FROM next_graph_node n
        WHERE n.node_key=o.node_key
    );

    GET DIAGNOSTICS n_node_delete=ROW_COUNT;

    IF EXISTS (
        SELECT 1 FROM graph_store_v1.node o
        FULL JOIN next_graph_node n USING(node_key)
        WHERE o.node_key IS NULL
           OR n.node_key IS NULL
           OR o IS DISTINCT FROM n
    ) THEN
        RAISE EXCEPTION 'Node refresh mismatch';
    END IF;

    IF EXISTS (
        SELECT 1 FROM graph_store_v1.edge o
        FULL JOIN next_graph_edge n USING(edge_key)
        WHERE o.edge_key IS NULL
           OR n.edge_key IS NULL
           OR o IS DISTINCT FROM n
    ) THEN
        RAISE EXCEPTION 'Edge refresh mismatch';
    END IF;

    result := jsonb_build_object(
        'node_insert',n_node_insert,
        'node_update',n_node_update,
        'node_delete',n_node_delete,
        'edge_insert',n_edge_insert,
        'edge_update',n_edge_update,
        'edge_delete',n_edge_delete
    );

    UPDATE graph_store_v1.release
    SET node_count=(
            SELECT count(*) FROM graph_store_v1.node
        ),
        edge_count=(
            SELECT count(*) FROM graph_store_v1.edge
        )
    WHERE release_key='graph-store-v1-initial';

    INSERT INTO graph_store_v1.refresh_log(
        release_key,changes
    )
    VALUES ('graph-store-v1-initial',result);

    DROP TABLE next_graph_edge;
    DROP TABLE next_graph_node;

    RETURN result;
END;
$$;

COMMIT;

\echo === Graph refresh function installed ===

BEGIN ISOLATION LEVEL REPEATABLE READ;

SET LOCAL statement_timeout='600s';
SET LOCAL lock_timeout='5s';
SET LOCAL work_mem='64MB';
SET LOCAL max_parallel_workers_per_gather=0;

CREATE TEMP TABLE refresh_test AS
SELECT graph_store_v1.refresh_graph() AS result;

SELECT jsonb_pretty(result)
FROM refresh_test;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM refresh_test r
        CROSS JOIN LATERAL jsonb_each_text(r.result) c
        WHERE c.value::bigint<>0
    ) THEN
        RAISE EXCEPTION 'Unexpected graph changes';
    END IF;
END $$;

COMMIT;

\echo === Final graph release ===

SELECT release_key,status,node_count,edge_count
FROM graph_store_v1.release;

\echo === R07-F GRAPH REFRESH PASS ===
