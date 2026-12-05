CREATE VIEW service_api_v1.topic_concept_overlap
WITH (security_barrier=true) AS
SELECT source_key AS topic_key, target_key AS concept_key
FROM graph_store_v1.edge
WHERE edge_group='TOPIC_CONCEPT'
  AND usage_scope='EVIDENCE'
  AND source_key LIKE 'topic:%'
  AND target_key LIKE 'concept:%';

REVOKE ALL ON service_api_v1.topic_concept_overlap FROM PUBLIC;
GRANT SELECT ON service_api_v1.topic_concept_overlap TO service_read;
