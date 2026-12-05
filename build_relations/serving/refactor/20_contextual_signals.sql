CREATE VIEW service_api_v1.contextual_signal
WITH (security_barrier=true) AS
SELECT s.edge_key,
       e.properties->>'membership_origin' AS origin,
       e.properties #>> '{source_evidence,base,topic_rank}' AS source_rank,
       n.properties->>'confidence' AS confidence,
       n.properties->>'evidence_level' AS evidence_level
FROM service_api_v1.semantic_edge s
JOIN graph_store_v1.edge e USING (edge_key)
LEFT JOIN graph_store_v1.node n
  ON n.node_key=e.target_key AND s.edge_group='CONTENT_TOPIC'
WHERE s.edge_group IN ('CONTENT_CONCEPT','CONTENT_TOPIC');

REVOKE ALL ON service_api_v1.contextual_signal FROM PUBLIC;
GRANT SELECT ON service_api_v1.contextual_signal TO service_read;
