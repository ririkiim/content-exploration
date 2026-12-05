CREATE VIEW service_api_v1.book_broad_concept
WITH (security_barrier=true) AS
SELECT 'concept:' || concept_id AS node_key
FROM dictionary_v2.book_broad_effective_v1;

REVOKE ALL ON service_api_v1.book_broad_concept FROM PUBLIC;
GRANT SELECT ON service_api_v1.book_broad_concept TO service_read;
