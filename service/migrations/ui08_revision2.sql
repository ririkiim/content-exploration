-- UI08 revision 2 schema change.

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
DO $$ BEGIN
 IF current_database() <> 'content_exploration_r09' THEN
   RAISE EXCEPTION 'Wrong database';
 END IF;
END $$;
CREATE OR REPLACE VIEW service_api_v1.topic_concept_fallback
WITH (security_barrier=true) AS
SELECT e.edge_key, e.source_key, e.target_key, e.edge_group,
       'TOPIC_CONCEPT_FALLBACK'::text AS relation_type,
       e.score, e.usage_scope
FROM service_api_v1.eligible_edge e
WHERE e.edge_group='TOPIC_CONCEPT' AND e.usage_scope='EVIDENCE';
REVOKE ALL ON service_api_v1.topic_concept_fallback FROM PUBLIC;
GRANT SELECT ON service_api_v1.topic_concept_fallback TO service_read;
COMMIT;
