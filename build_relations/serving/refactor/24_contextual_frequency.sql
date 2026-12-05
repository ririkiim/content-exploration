
CREATE MATERIALIZED VIEW serving_integration_v1.concept_frequency_v1 AS
WITH links AS MATERIALIZED (
    SELECT DISTINCT c.content_type,e.source_key,e.target_key
    FROM service_api_v1.semantic_edge e
    JOIN service_api_v1.content c ON c.content_key=e.source_key
    WHERE e.edge_group='CONTENT_CONCEPT'
), totals AS (
    SELECT content_type,count(DISTINCT source_key) AS n
    FROM links GROUP BY content_type
)
SELECT l.content_type,l.target_key AS concept_key,
       count(*) AS df,t.n,
       count(*)::double precision/t.n AS df_ratio
FROM links l JOIN totals t USING(content_type)
GROUP BY l.content_type,l.target_key,t.n;

CREATE UNIQUE INDEX concept_frequency_v1_idx
ON serving_integration_v1.concept_frequency_v1(content_type,concept_key);

CREATE VIEW service_api_v1.contextual_frequency
WITH (security_barrier=true) AS
SELECT f.*,b.node_key IS NOT NULL AS broad
FROM serving_integration_v1.concept_frequency_v1 f
LEFT JOIN service_api_v1.book_broad_concept b ON b.node_key=f.concept_key;

REVOKE ALL ON service_api_v1.contextual_frequency FROM PUBLIC;
GRANT SELECT ON service_api_v1.contextual_frequency TO service_read;
ANALYZE serving_integration_v1.concept_frequency_v1;
