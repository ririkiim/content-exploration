-- Activate a B03 link policy for a snapshot (psql -v parent_policy=.. -v policy=.. -v apply=on|off).

\set ON_ERROR_STOP on
\timing on

BEGIN ISOLATION LEVEL REPEATABLE READ;

SET LOCAL jit=off;
SET LOCAL statement_timeout='600s';
SET LOCAL lock_timeout='5s';
SET LOCAL max_parallel_workers_per_gather=0;
SET LOCAL work_mem='64MB';

SELECT pg_advisory_xact_lock(
    hashtext('kontext-b03-incremental')
);

CREATE TEMP TABLE b03_control AS
SELECT :'parent_policy'::bigint AS parent_id,
       :'policy'::bigint AS policy_id;

SELECT format(
    'topic_concept_link_p%s_snapshot', policy_id
) AS target
FROM b03_control
\gset

CREATE TEMP TABLE b03_mapping AS
SELECT concept_id,canonical_concept_id
FROM dictionary_quality_v1.active_mapping;

CREATE UNIQUE INDEX ON b03_mapping(concept_id);

CREATE TEMP TABLE b03_access AS
SELECT DISTINCT concept_id,action
FROM dictionary_quality_v1.active_access_policy;

CREATE INDEX ON b03_access(concept_id);

CREATE TEMP TABLE b03_before AS
SELECT DISTINCT
    b.topic_id,
    COALESCE(m.canonical_concept_id,b.concept_id) AS concept_id
FROM serving_integration_v1.topic_concept_link b
LEFT JOIN b03_mapping m USING(concept_id);

-- Verify the parent and switch the raw policy view.
DO $$
DECLARE
    cfg record;
    definition text;
    old_condition text;
BEGIN
    SELECT * INTO STRICT cfg FROM b03_control;

    IF NOT EXISTS (
        SELECT 1
        FROM enrichment.concept_link_policy
        WHERE policy_id=cfg.policy_id
          AND parent_policy_id=cfg.parent_id
    ) THEN
        RAISE EXCEPTION 'Policy lineage mismatch';
    END IF;

    definition := pg_get_viewdef(
        'serving_v1.topic_concept'::regclass,true
    );

    old_condition := format(
        'd.policy_id = %s',cfg.parent_id
    );

    IF strpos(definition,old_condition)=0 THEN
        RAISE EXCEPTION 'Service parent mismatch';
    END IF;

    EXECUTE
        'CREATE OR REPLACE VIEW serving_v1.topic_concept AS '
        || replace(
            definition,
            old_condition,
            format('d.policy_id = %s',cfg.policy_id)
        );
END $$;

-- Detect conflicting historical decisions.
CREATE TEMP TABLE b03_conflicts AS
SELECT
    c.topic_id,
    COALESCE(m.canonical_concept_id,c.concept_id) AS concept_id
FROM enrichment.concept_link_decision d
JOIN enrichment.topic_concept_candidate c USING(candidate_id)
LEFT JOIN b03_mapping m USING(concept_id)
WHERE d.policy_id=(SELECT policy_id FROM b03_control)
GROUP BY 1,2
HAVING bool_or(d.status='ACCEPTED')
   AND bool_or(d.status<>'ACCEPTED');

CREATE UNIQUE INDEX ON b03_conflicts(topic_id,concept_id);

CREATE TEMP TABLE b03_nodes AS
SELECT native_id::text AS concept_id,
       node_key,
       display_label,
       properties->>'search_role' AS search_role
FROM serving_v2.node
WHERE node_type='CONCEPT';

CREATE UNIQUE INDEX ON b03_nodes(concept_id);

CREATE TEMP TABLE b03_topics AS
SELECT topic_key,content_key,content_id,content_type
FROM serving_v1.topic;

CREATE INDEX ON b03_topics(topic_key);

CREATE TEMP TABLE b03_contents AS
SELECT DISTINCT content_id
FROM serving_v1.content;

CREATE UNIQUE INDEX ON b03_contents(content_id);

CREATE TEMP TABLE b03_ct AS
SELECT DISTINCT source_key,target_key,content_id
FROM serving_v1.content_topic
WHERE traversal_eligible IS TRUE;

CREATE INDEX ON b03_ct(target_key,content_id);

ANALYZE b03_mapping;
ANALYZE b03_access;
ANALYZE b03_nodes;
ANALYZE b03_topics;
ANALYZE b03_contents;
ANALYZE b03_ct;

-- Classify approved relations using current service policy.
CREATE TEMP TABLE b03_checked AS
SELECT
    b.*,
    t.content_id,
    t.content_type,
    n.concept_id AS canonical_concept_id,
    n.node_key AS canonical_target_key,
    n.display_label AS canonical_label,
    n.search_role,
    CASE
        WHEN t.topic_key IS NULL
            THEN 'MISSING_TOPIC'
        WHEN w.content_id IS NULL
            THEN 'MISSING_CONTENT'
        WHEN ct.target_key IS NULL
            THEN 'INELIGIBLE_CONTENT_TOPIC'
        WHEN NOT content_policy_v1.is_eligible(
            t.content_id,'serving'
        ) THEN 'INELIGIBLE_CONTENT'
        WHEN n.concept_id IS NULL
            THEN 'MISSING_CONCEPT'
        WHEN EXISTS (
            SELECT 1 FROM b03_access a
            WHERE a.concept_id IN (
                b.concept_id,n.concept_id
            )
            AND a.action='BLOCK'
        ) THEN 'BLOCK'
        WHEN n.search_role IS DISTINCT FROM 'TOPIC'
            THEN 'NON_TOPIC'
        WHEN conflict.topic_id IS NOT NULL
            THEN 'HISTORY_CONFLICT'
        WHEN EXISTS (
            SELECT 1 FROM b03_access a
            WHERE a.concept_id=b.concept_id
              AND a.action='EXPLICIT_ONLY'
        ) AND NOT EXISTS (
            SELECT 1 FROM b03_access a
            WHERE a.concept_id=n.concept_id
              AND a.action='EXPLICIT_ONLY'
        ) THEN 'ACCESS_MAPPING_MISMATCH'
        WHEN EXISTS (
            SELECT 1 FROM b03_access a
            WHERE a.concept_id=n.concept_id
              AND a.action='EXPLICIT_ONLY'
        ) THEN 'EXPLICIT_ONLY'
        ELSE 'GENERAL'
    END AS service_class
FROM serving_v1.topic_concept b
LEFT JOIN b03_topics t
    ON t.topic_key=b.source_key
LEFT JOIN b03_contents w
    ON w.content_id=t.content_id
LEFT JOIN b03_ct ct
    ON ct.target_key=t.topic_key
   AND ct.source_key=t.content_key
   AND ct.content_id=t.content_id
LEFT JOIN b03_mapping m
    ON m.concept_id=b.concept_id
LEFT JOIN b03_nodes n
    ON n.concept_id=COALESCE(
        m.canonical_concept_id,b.concept_id
    )
LEFT JOIN b03_conflicts conflict
    ON conflict.topic_id=b.topic_id
   AND conflict.concept_id=n.concept_id;

-- Preserve the existing service table contract.
CREATE TABLE serving_integration_v1.:"target" AS
SELECT *
FROM serving_integration_v1.topic_concept_link
WITH NO DATA;

INSERT INTO serving_integration_v1.:"target"
SELECT
    source_key,
    canonical_target_key,
    topic_id,
    canonical_concept_id,
    content_id,
    content_type,
    canonical_label,
    search_role,
    relation_type,
    status,
    status_origin,
    traversal_eligible,
    policy_is_active,
    true,
    'TOPIC_CONCEPT_LINKING',
    'topic-concept-integration-v2-policy'||policy_id,
    policy_id,
    evidence_run_id,
    decision_id,
    candidate_id,
    rule_id,
    rule_version,
    snapshot_id,
    reason,
    evidence || jsonb_build_object(
        'original_concept_id',concept_id,
        'canonical_concept_id',canonical_concept_id,
        'service_class',service_class
    )
FROM b03_checked
WHERE service_class IN ('GENERAL','EXPLICIT_ONLY');

ALTER TABLE serving_integration_v1.:"target"
ADD PRIMARY KEY(topic_id,concept_id);

CREATE INDEX ON serving_integration_v1.:"target"
(content_id,concept_id);

ANALYZE serving_integration_v1.:"target";

-- Validation reports.
SELECT evidence_run_id,service_class,count(*)
FROM b03_checked
GROUP BY 1,2
ORDER BY 1,2;

CREATE TEMP TABLE b03_after AS
SELECT topic_id,concept_id
FROM serving_integration_v1.:"target";

SELECT 'before' AS item,count(*) FROM b03_before
UNION ALL
SELECT 'after',count(*) FROM b03_after
UNION ALL
SELECT 'added',count(*) FROM (
    SELECT * FROM b03_after
    EXCEPT SELECT * FROM b03_before
) a
UNION ALL
SELECT 'removed',count(*) FROM (
    SELECT * FROM b03_before
    EXCEPT SELECT * FROM b03_after
) a;

-- Explain every previously connected relation that is excluded.
SELECT COALESCE(c.service_class,'NOT_IN_CURRENT_POLICY') AS reason,
       count(*)
FROM b03_before b
LEFT JOIN b03_after a USING(topic_id,concept_id)
LEFT JOIN b03_checked c
    ON c.topic_id=b.topic_id
   AND c.canonical_concept_id=b.concept_id
WHERE a.topic_id IS NULL
GROUP BY 1
ORDER BY 2 DESC;

DO $$
BEGIN
    IF (SELECT count(*) FROM b03_checked)
       <> (SELECT count(*) FROM serving_v1.topic_concept)
    THEN
        RAISE EXCEPTION 'Unexpected relation multiplication';
    END IF;
END $$;

CREATE OR REPLACE VIEW serving_integration_v1.topic_concept_link AS
SELECT * FROM serving_integration_v1.:"target";

SELECT count(*) AS final_service_links
FROM serving_integration_v1.topic_concept_link;


-- Validate final graph policy before commit.
CREATE TEMP TABLE b03_graph_after AS
SELECT *
FROM serving_v2.edge
WHERE edge_group IN ('CONTENT_CONCEPT','TOPIC_CONCEPT');

CREATE UNIQUE INDEX ON b03_graph_after(
    edge_group,source_key,target_key
);

ANALYZE b03_graph_after;

SELECT edge_group,count(*) AS total,
       count(*) FILTER (
           WHERE general_semantic_eligible
       ) AS semantic,
       count(*) FILTER (
           WHERE graph_export_eligible
       ) AS exported
FROM b03_graph_after
GROUP BY 1;

CREATE TEMP TABLE b03_final_checks AS
SELECT 'TOPIC_CONCEPT_SEMANTIC_BYPASS' AS check_name,
       count(*) AS violations
FROM b03_graph_after
WHERE edge_group='TOPIC_CONCEPT'
  AND general_semantic_eligible IS TRUE

UNION ALL

SELECT 'BROAD_POLICY_BYPASS',count(*)
FROM b03_graph_after
WHERE edge_group='CONTENT_CONCEPT'
  AND properties->>'book_broad_restricted'='true'
  AND (
      usage_scope IS DISTINCT FROM 'EVIDENCE'
      OR candidate_tier IS DISTINCT FROM 'NONE'
      OR graph_export_eligible IS DISTINCT FROM true
      OR general_semantic_eligible
      OR explicit_exploration_eligible
      OR traversal_eligible
      OR next_hop_eligible
      OR filter_eligible
      OR rag_eligible
      OR semantic_expansion_eligible
      OR temporal_traversal_eligible
      OR topic_candidate_eligible
  )

UNION ALL

SELECT 'EXPLICIT_POLICY_BYPASS',count(*)
FROM b03_graph_after e
WHERE e.edge_group='CONTENT_CONCEPT'
  AND EXISTS (
      SELECT 1 FROM b03_access a
      WHERE e.target_key='concept:'||a.concept_id
        AND a.action='EXPLICIT_ONLY'
  )
  AND (
      e.general_semantic_eligible
      OR e.next_hop_eligible
      OR e.filter_eligible
      OR e.rag_eligible
      OR e.semantic_expansion_eligible
      OR e.temporal_traversal_eligible
      OR e.topic_candidate_eligible
  )

UNION ALL

SELECT 'NEW_TOPIC_CONCEPT_MISSING',count(*)
FROM b03_after a
WHERE NOT EXISTS (
    SELECT 1 FROM b03_before b
    WHERE b.topic_id=a.topic_id
      AND b.concept_id=a.concept_id
)
AND NOT EXISTS (
    SELECT 1 FROM b03_graph_after e
    WHERE e.edge_group='TOPIC_CONCEPT'
      AND e.source_key='topic:'||a.topic_id
      AND e.target_key='concept:'||a.concept_id
      AND e.graph_export_eligible IS TRUE
)

UNION ALL

SELECT 'UNEXPECTED_EXISTING_SEMANTIC_LOSS',count(*)
FROM graph_store_v1.edge e
WHERE e.edge_group='CONTENT_CONCEPT'
  AND e.general_semantic_eligible IS TRUE
  AND NOT EXISTS (
      SELECT 1 FROM b03_graph_after a
      WHERE a.edge_group=e.edge_group
        AND a.source_key=e.source_key
        AND a.target_key=e.target_key
        AND a.general_semantic_eligible IS TRUE
  )
  AND NOT (
      e.properties->>'membership_origin'
          IS NOT DISTINCT FROM 'B03_ONLY'
      AND EXISTS (
          SELECT 1 FROM b03_checked c
          WHERE e.source_key='content:'||c.content_id
            AND e.target_key=c.canonical_target_key
            AND c.service_class IN (
                'INELIGIBLE_CONTENT','HISTORY_CONFLICT'
            )
      )
      AND NOT EXISTS (
          SELECT 1
          FROM serving_integration_v1.topic_concept_link b
          WHERE e.source_key='content:'||b.content_id
            AND e.target_key=b.target_key
      )
  )
  -- Re-extracted work: its previous release was replaced, so the topics
  -- behind a B03-only edge are no longer active. The new topics' links
  -- are checked by NEW_TOPIC_CONCEPT_MISSING.
  AND NOT (
      e.properties->>'membership_origin'
          IS NOT DISTINCT FROM 'B03_ONLY'
      AND EXISTS (
          SELECT 1 FROM enrichment.content_release r
          WHERE e.source_key='content:'||r.content_id
            AND NOT r.is_current
      )
      AND NOT EXISTS (
          SELECT 1
          FROM b03_before b
          JOIN enrichment.active_topics t USING (topic_id)
          WHERE e.source_key='content:'||t.content_id
      )
  );

TABLE b03_final_checks;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM b03_final_checks
        WHERE violations<>0
    ) THEN
        RAISE EXCEPTION 'B03 final graph validation failed';
    END IF;
END $$;

\if :apply
    COMMIT;
\else
    ROLLBACK;
    \echo === B03 SERVICE DRY RUN PASS ===
\endif
