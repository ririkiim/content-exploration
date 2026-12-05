CREATE VIEW service_api_v1.temporal_candidate_edge
WITH (security_barrier=true) AS
SELECT f.edge_key,
       f.source_key,
       f.target_key,
       f.relation_type,
       n.node_subtype AS era_kind,
       n.display_label AS era_label
FROM service_api_v1.filter_edge f
JOIN graph_store_v1.edge e USING (edge_key)
JOIN graph_store_v1.node n
  ON n.node_key=e.target_key
WHERE f.edge_group='CONTENT_ERA'
  AND e.properties->>'tier'='PRIMARY'
  AND e.properties->>'setting_status'='ACTIVE'
  AND e.properties->>'setting_filter_eligible'='true'
  AND n.node_type='ERA';

REVOKE ALL ON service_api_v1.temporal_candidate_edge FROM PUBLIC;
GRANT SELECT ON service_api_v1.temporal_candidate_edge TO service_read;
