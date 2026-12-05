CREATE OR REPLACE VIEW service_api_v1.structured_entity
WITH (security_barrier=true) AS
SELECT entity_id, entity_name, entity_type,
       canonical_entity_id, wikidata_qid
FROM public.entity e
WHERE NOT EXISTS (
    SELECT 1 FROM content_policy_v1.blocked_node b
    WHERE left(b.node_key,7)='entity:'
      AND b.node_key='entity:' || e.entity_id
)
AND NOT EXISTS (
    SELECT 1 FROM content_policy_v1.blocked_node b
    WHERE left(b.node_key,7)='entity:'
      AND b.node_key='entity:' ||
          COALESCE(e.canonical_entity_id,e.entity_id)
);
