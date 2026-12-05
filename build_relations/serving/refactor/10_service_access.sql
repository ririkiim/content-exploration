BEGIN;

CREATE ROLE admin_pipeline
    NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
    NOREPLICATION NOBYPASSRLS;

CREATE ROLE service_read
    NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
    NOREPLICATION NOBYPASSRLS;

CREATE ROLE service_write
    NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
    NOREPLICATION NOBYPASSRLS;

REVOKE EXECUTE ON ALL FUNCTIONS
IN SCHEMA content_policy_v1, graph_store_v1
FROM PUBLIC;

GRANT USAGE
ON SCHEMA content_policy_v1, graph_store_v1
TO admin_pipeline;

GRANT EXECUTE ON ALL FUNCTIONS
IN SCHEMA content_policy_v1, graph_store_v1
TO admin_pipeline;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname IN (
            'content_policy_v1','graph_store_v1'
        )
        AND (
            has_function_privilege(
                'service_read',p.oid,'EXECUTE'
            )
            OR has_function_privilege(
                'service_write',p.oid,'EXECUTE'
            )
            OR NOT has_function_privilege(
                'admin_pipeline',p.oid,'EXECUTE'
            )
        )
    ) THEN
        RAISE EXCEPTION 'Routine permission mismatch';
    END IF;
END;
$$;

COMMIT;

BEGIN;

CREATE SCHEMA service_api_v1;

REVOKE ALL ON SCHEMA service_api_v1 FROM PUBLIC;

CREATE VIEW service_api_v1.eligible_node AS
SELECT n.*
FROM graph_store_v1.node n
WHERE CASE
    WHEN n.node_type='CONTENT' THEN EXISTS (
        SELECT 1
        FROM content_policy_v1.content_eligibility e
        JOIN content_policy_v1.release r
          USING(policy_version)
        WHERE r.status='ACTIVE'
          AND e.purpose='serving'
          AND e.eligible
          AND e.content_id=CASE
              WHEN n.node_key ~ '^content:[0-9]{1,18}$'
              THEN substring(n.node_key FROM 9)::bigint
          END
    )
    WHEN n.node_type='TOPIC' THEN EXISTS (
        SELECT 1
        FROM content_policy_v1.topic_owner t
        JOIN content_policy_v1.content_eligibility e
          USING(content_id)
        JOIN content_policy_v1.release r
          USING(policy_version)
        WHERE r.status='ACTIVE'
          AND e.purpose='serving'
          AND e.eligible
          AND t.topic_id=CASE
              WHEN n.node_key ~ '^topic:[0-9]{1,18}$'
              THEN substring(n.node_key FROM 7)::bigint
          END
    )
    ELSE n.node_type IN ('CONCEPT','ENTITY','AUTHOR','ERA')
END;

CREATE VIEW service_api_v1.eligible_edge AS
SELECT e.*
FROM graph_store_v1.edge e
JOIN service_api_v1.eligible_node s
  ON s.node_key=e.source_key
JOIN service_api_v1.eligible_node t
  ON t.node_key=e.target_key
WHERE e.graph_export_eligible;

CREATE VIEW service_api_v1.node
WITH (security_barrier=true) AS
SELECT n.node_key,n.node_type,n.node_subtype,
       n.native_id,n.display_label
FROM service_api_v1.eligible_node n
WHERE n.node_type='CONTENT'
   OR EXISTS (
       SELECT 1 FROM service_api_v1.eligible_edge e
       WHERE e.source_key=n.node_key
   )
   OR EXISTS (
       SELECT 1 FROM service_api_v1.eligible_edge e
       WHERE e.target_key=n.node_key
   );

CREATE VIEW service_api_v1.semantic_edge
WITH (security_barrier=true) AS
SELECT edge_key,canonical_pair_key,edge_group,
       source_key,target_key,relation_type,
       direction_mode,score,usage_scope,
       candidate_tier,next_hop_eligible,
       semantic_expansion_eligible
FROM service_api_v1.eligible_edge
WHERE general_semantic_eligible
  AND traversal_eligible;

CREATE VIEW service_api_v1.explicit_edge
WITH (security_barrier=true) AS
SELECT edge_key,canonical_pair_key,edge_group,
       source_key,target_key,relation_type,
       direction_mode,score,usage_scope,
       candidate_tier,next_hop_eligible
FROM service_api_v1.eligible_edge
WHERE explicit_exploration_eligible
  AND traversal_eligible;

CREATE VIEW service_api_v1.topic_candidate_edge
WITH (security_barrier=true) AS
SELECT edge_key,source_key,target_key,
       relation_type,direction_mode,score,
       candidate_tier,usage_scope
FROM service_api_v1.eligible_edge
WHERE topic_candidate_eligible
  AND edge_group='TOPIC_RELATION'
  AND candidate_tier IN ('PRIMARY','EXPANSION');

CREATE VIEW service_api_v1.filter_edge
WITH (security_barrier=true) AS
SELECT edge_key,edge_group,source_key,target_key,
       relation_type,direction_mode,usage_scope
FROM service_api_v1.eligible_edge
WHERE filter_eligible;

GRANT USAGE ON SCHEMA service_api_v1 TO service_read;

GRANT SELECT ON
    service_api_v1.node,
    service_api_v1.semantic_edge,
    service_api_v1.explicit_edge,
    service_api_v1.topic_candidate_edge,
    service_api_v1.filter_edge
TO service_read;

DO $$
BEGIN
    IF has_table_privilege(
        'service_read','graph_store_v1.edge','SELECT'
    ) OR has_table_privilege(
        'service_read','service_api_v1.eligible_edge','SELECT'
    ) OR has_table_privilege(
        'service_read','service_api_v1.eligible_node','SELECT'
    ) OR has_table_privilege(
        'service_read','public.content_entity','UPDATE'
    ) THEN
        RAISE EXCEPTION 'Unexpected service permission';
    END IF;
END;
$$;

SET LOCAL ROLE service_read;

DO $$
DECLARE
    n bigint;
BEGIN
    SELECT count(*) INTO n
    FROM service_api_v1.explicit_edge
    WHERE relation_type='ORIGINAL_AUTHOR';

    IF n<>391 THEN
        RAISE EXCEPTION 'Original author mismatch: %',n;
    END IF;

    RAISE NOTICE 'Eligible original authors: %',n;

    SELECT count(*) INTO n
    FROM service_api_v1.topic_candidate_edge;

    IF n<>39039 THEN
        RAISE EXCEPTION 'Topic candidate mismatch: %',n;
    END IF;

    RAISE NOTICE 'Eligible topic candidates: %',n;

    SELECT count(*) INTO n
    FROM service_api_v1.node
    WHERE node_type='CONTENT';

    IF n<>83069 THEN
        RAISE EXCEPTION 'Content node mismatch: %',n;
    END IF;

    RAISE NOTICE 'Eligible contents: %',n;
END;
$$;

RESET ROLE;

COMMIT;


BEGIN;

SET LOCAL search_path=pg_catalog;

DO $$
DECLARE
    r record;
    n integer := 0;
BEGIN
    FOR r IN
        SELECT p.oid,
               p.oid::regprocedure AS signature,
               p.prosecdef,
               p.prokind,
               pg_get_userbyid(p.proowner) AS owner
        FROM pg_proc p
        JOIN pg_namespace ns
          ON ns.oid=p.pronamespace
        WHERE ns.nspname='public'
          AND NOT EXISTS (
              SELECT 1
              FROM pg_depend d
              WHERE d.classid='pg_proc'::regclass
                AND d.objid=p.oid
                AND d.refclassid='pg_extension'::regclass
                AND d.deptype='e'
          )
    LOOP
        IF r.owner<>'root'
           OR r.prosecdef
           OR r.prokind<>'f' THEN
            RAISE EXCEPTION
                'Unexpected routine: %',r.signature;
        END IF;

        EXECUTE format(
            'REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC',
            r.signature
        );

        EXECUTE format(
            'GRANT EXECUTE ON FUNCTION %s TO admin_pipeline',
            r.signature
        );

        RAISE NOTICE 'Protected: %',r.signature;
        n := n+1;
    END LOOP;

    IF n<>3 THEN
        RAISE EXCEPTION 'Expected 3 routines, found %',n;
    END IF;
END;
$$;

ALTER DEFAULT PRIVILEGES FOR ROLE root
REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname IN (
            'public',
            'content_policy_v1',
            'graph_store_v1'
        )
        AND NOT EXISTS (
            SELECT 1
            FROM pg_depend d
            WHERE d.classid='pg_proc'::regclass
              AND d.objid=p.oid
              AND d.refclassid='pg_extension'::regclass
              AND d.deptype='e'
        )
        AND (
            has_function_privilege(
                'service_read',p.oid,'EXECUTE'
            )
            OR has_function_privilege(
                'service_write',p.oid,'EXECUTE'
            )
        )
    ) THEN
        RAISE EXCEPTION 'Unexpected routine access';
    END IF;
END;
$$;

COMMIT;


BEGIN;

GRANT USAGE ON SCHEMA public TO service_write;

GRANT SELECT ON
    public.user_profile,
    public.user_preference,
    public.user_interaction
TO service_write;

GRANT INSERT (external_user_key)
ON public.user_profile TO service_write;

GRANT UPDATE (updated_at)
ON public.user_profile TO service_write;

GRANT INSERT (
    user_id, preference_type, preference_value,
    target_content_type, preference_weight,
    preference_source
)
ON public.user_preference TO service_write;

GRANT UPDATE (preference_weight, updated_at)
ON public.user_preference TO service_write;

GRANT INSERT (
    user_id, session_id, parent_event_id,
    event_type, target_type, entity_id,
    content_id, source_content_id, selected_entity_id
)
ON public.user_interaction TO service_write;

SET LOCAL ROLE service_write;

EXPLAIN (COSTS OFF)
INSERT INTO public.user_profile (external_user_key)
VALUES ('__permission_test__')
ON CONFLICT (external_user_key)
DO UPDATE SET updated_at=NOW()
RETURNING user_id;

EXPLAIN (COSTS OFF)
INSERT INTO public.user_preference (
    user_id, preference_type, preference_value,
    target_content_type, preference_weight,
    preference_source
)
VALUES (
    -1,'content_type','movie',NULL,0.5,'explicit'
)
ON CONFLICT (
    user_id, preference_type, preference_value,
    (COALESCE(target_content_type,'__all__')),
    preference_source
)
DO UPDATE SET
    preference_weight=EXCLUDED.preference_weight,
    updated_at=NOW();

EXPLAIN (COSTS OFF)
INSERT INTO public.user_interaction (
    user_id, session_id, parent_event_id,
    event_type, target_type, entity_id,
    content_id, source_content_id, selected_entity_id
)
VALUES (
    -1,'00000000-0000-0000-0000-000000000000',
    NULL,'view','content',NULL,-1,NULL,NULL
)
RETURNING event_id;

RESET ROLE;

DO $$
DECLARE
    t text;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'public.user_profile',
        'public.user_preference',
        'public.user_interaction'
    ]
    LOOP
        IF has_table_privilege('service_read',t,'SELECT')
           OR has_table_privilege('service_write',t,'DELETE')
           OR has_table_privilege('service_write',t,'TRUNCATE')
           OR has_table_privilege('service_write',t,'UPDATE')
           OR NOT has_table_privilege('service_write',t,'SELECT')
        THEN
            RAISE EXCEPTION 'Permission mismatch: %',t;
        END IF;
    END LOOP;

    RAISE NOTICE 'User state permissions PASS';
END;
$$;

COMMIT;


BEGIN ISOLATION LEVEL REPEATABLE READ;

SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='600s';
SET LOCAL work_mem='64MB';
SET LOCAL max_parallel_workers_per_gather=0;

GRANT USAGE ON SCHEMA
    public, enrichment, serving_v2,
    content_policy_v1, graph_store_v1
TO admin_pipeline;

GRANT SELECT ON
    public.content,
    public.book_service_effective_v3,
    enrichment.active_topics,
    enrichment.preparation_job,
    enrichment.extraction_job,
    serving_v2.node,
    serving_v2.edge
TO admin_pipeline;

GRANT MAINTAIN ON
    enrichment.preparation_job,
    enrichment.extraction_job
TO admin_pipeline;

GRANT SELECT ON ALL TABLES
IN SCHEMA content_policy_v1, graph_store_v1
TO admin_pipeline;

GRANT UPDATE ON content_policy_v1.release
TO admin_pipeline;

GRANT INSERT, UPDATE ON
    content_policy_v1.content_identity,
    content_policy_v1.content_eligibility
TO admin_pipeline;

GRANT INSERT, UPDATE, DELETE ON
    content_policy_v1.topic_owner,
    content_policy_v1.blocked_node,
    graph_store_v1.node,
    graph_store_v1.edge
TO admin_pipeline;

GRANT UPDATE ON graph_store_v1.release
TO admin_pipeline;

GRANT INSERT ON
    content_policy_v1.refresh_log,
    graph_store_v1.refresh_log
TO admin_pipeline;

GRANT USAGE ON ALL SEQUENCES
IN SCHEMA content_policy_v1, graph_store_v1
TO admin_pipeline;

SAVEPOINT maintenance_test;

SET LOCAL ROLE admin_pipeline;

\echo === Policy refresh test ===

SELECT content_policy_v1.refresh_active_policy();

\echo === Graph refresh test ===

SELECT graph_store_v1.refresh_graph();

RESET ROLE;

ROLLBACK TO SAVEPOINT maintenance_test;

\echo === Protected source tables ===

SELECT
    has_table_privilege(
        'admin_pipeline','public.content','UPDATE'
    ) AS content_update,
    has_table_privilege(
        'admin_pipeline','public.content_entity','UPDATE'
    ) AS relation_update,
    has_table_privilege(
        'admin_pipeline','enrichment.extraction_job','UPDATE'
    ) AS queue_update,
    has_table_privilege(
        'service_read','graph_store_v1.edge','SELECT'
    ) AS reader_raw_graph;

COMMIT;



-- R08-F-1: Collation-aligned node lookup index
-- Existing primary key and access policies retained.
BEGIN;

CREATE INDEX graph_node_key_c_idx
ON graph_store_v1.node (node_key COLLATE "C");

COMMIT;
