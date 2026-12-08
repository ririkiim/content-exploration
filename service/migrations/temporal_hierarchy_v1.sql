BEGIN;

SET LOCAL jit=off;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='60s';

CREATE OR REPLACE VIEW service_api_v1.temporal_hierarchy_edge
WITH (security_barrier=true) AS
SELECT e.edge_key,
       e.source_key,
       e.target_key,
       e.relation_type,
       n.node_subtype AS era_kind,
       n.display_label AS era_label,
       'SECONDARY'::text AS era_tier
FROM graph_store_v1.edge e
JOIN serving_integration_v1.era_relation_v2 r
  ON r.source_key=e.source_key
 AND r.target_key=e.target_key
 AND r.relation_type=e.relation_type
JOIN service_api_v1.node s
  ON s.node_key=e.source_key
JOIN service_api_v1.node n
  ON n.node_key=e.target_key
JOIN serving_integration_v1.era_v3 a
  ON a.era_key=e.source_key
JOIN serving_integration_v1.era_v3 b
  ON b.era_key=e.target_key
WHERE e.edge_group='ERA_RELATION'
  AND s.node_type='ERA'
  AND n.node_type='ERA'
  AND (
      (
          r.relation_type='PARENT_ERA'
          AND r.hierarchy_filter_eligible
      )
      OR (
          r.relation_type='TEMPORAL_WITHIN'
          AND e.source_key ~ '^era:YEAR_[0-9]+$'
          AND e.target_key ~ '^era:(DECADE|CENTURY)_[0-9]+$'
          AND a.effective_start_year >= b.effective_start_year
          AND a.effective_end_year_exclusive
              <= b.effective_end_year_exclusive
      )
  );

CREATE OR REPLACE VIEW service_api_v1.temporal_exploration_edge
WITH (security_barrier=true) AS

SELECT t.*, 'PRIMARY'::text AS era_tier
FROM service_api_v1.temporal_candidate_edge t

UNION ALL

SELECT f.edge_key,
       f.source_key,
       f.target_key,
       'ERA_CONTEXT_ASSOCIATION'::text,
       n.node_subtype,
       n.display_label,
       'SECONDARY'::text
FROM service_api_v1.filter_edge f
JOIN graph_store_v1.edge e USING (edge_key)
JOIN graph_store_v1.node n
  ON n.node_key=e.target_key
WHERE f.edge_group='CONTENT_ERA'
  AND n.node_type='ERA'
  AND e.properties->>'tier'='SECONDARY'
  AND e.properties->>'era_association_filter_eligible'='true'
  AND e.properties->>'graph_export_eligible'='true'
  AND e.properties->>'rag_text_eligible'='true'
  AND e.properties->>'bibliographic_noise_only'='false'

UNION ALL

SELECT *
FROM service_api_v1.temporal_hierarchy_edge;

REVOKE ALL ON service_api_v1.temporal_hierarchy_edge FROM PUBLIC;
REVOKE ALL ON service_api_v1.temporal_exploration_edge FROM PUBLIC;

GRANT SELECT ON service_api_v1.temporal_exploration_edge TO service_read;

SELECT relation_type, COUNT(*)
FROM service_api_v1.temporal_hierarchy_edge
GROUP BY 1;

COMMIT;
