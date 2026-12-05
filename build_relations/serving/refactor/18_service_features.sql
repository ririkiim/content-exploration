CREATE VIEW service_api_v1.feature_concept
WITH (security_barrier=true) AS
SELECT e.source_key AS content_key,
       substring(e.source_key FROM 9)::bigint AS content_id,
       n.display_label AS concept_label
FROM service_api_v1.eligible_edge e
JOIN graph_store_v1.node n
  ON n.node_key COLLATE "C" = e.target_key
WHERE e.edge_group='CONTENT_CONCEPT'
  AND e.general_semantic_eligible
  AND e.traversal_eligible;

CREATE VIEW service_api_v1.feature_topic
WITH (security_barrier=true) AS
SELECT e.source_key AS content_key,
       substring(e.source_key FROM 9)::bigint AS content_id,
       n.display_label AS topic_label,
       n.properties->>'confidence' AS confidence,
       n.properties->>'evidence_level' AS evidence_level
FROM service_api_v1.eligible_edge e
JOIN graph_store_v1.node n
  ON n.node_key COLLATE "C" = e.target_key
WHERE e.edge_group='CONTENT_TOPIC';

REVOKE ALL ON
    service_api_v1.feature_concept,
    service_api_v1.feature_topic
FROM PUBLIC;

GRANT SELECT ON
    service_api_v1.feature_concept,
    service_api_v1.feature_topic
TO service_read;
