-- R09: structured provider access layer.
-- Original provider policy: 82b2d1f6b25651a803b730ba3d8cdaab31507ff4
-- Preserve source relation IDs and canonical identity.

CREATE VIEW service_api_v1.structured_entity WITH (security_barrier=true) AS
SELECT entity_id, entity_name, entity_type, canonical_entity_id
FROM public.entity e
WHERE
NOT EXISTS (
    SELECT 1 FROM content_policy_v1.blocked_node b
    WHERE left(b.node_key,7)='entity:'
      AND b.node_key='entity:' || e.entity_id
)
AND NOT EXISTS (
    SELECT 1 FROM content_policy_v1.blocked_node b
    WHERE left(b.node_key,7)='entity:'
      AND b.node_key='entity:' ||
          COALESCE(e.canonical_entity_id,e.entity_id)
)
;

CREATE VIEW service_api_v1.structured_content_entity WITH (security_barrier=true) AS
SELECT ce.content_entity_id, ce.content_id, ce.entity_id,
       ce.link_role, ce.fact_status, ce.evidence_status,
       ce.relation_basis, ce.next_hop_eligible
FROM public.content_entity ce
JOIN public.entity e ON e.entity_id=ce.entity_id
JOIN public.entity r
  ON r.entity_id=COALESCE(e.canonical_entity_id,e.entity_id)
JOIN public.content c ON c.content_id=ce.content_id
WHERE ce.fact_status='verified' AND ce.evidence_status='checked'
 AND ce.next_hop_eligible AND ce.relation_basis='source_fact' AND c.merge_status='ACTIVE'
 AND ((c.content_type='movie' AND ce.link_role IN ('cast','director','screenwriter','original_author','original_story','genre'))
 OR (c.content_type='tv' AND ce.link_role IN ('cast','director','screenwriter','original_author','genre'))
 OR (c.content_type='book' AND ce.link_role IN ('author','represents_work')))
 AND ((ce.link_role='genre' AND r.entity_type='GENRE') OR (ce.link_role IN ('original_story','represents_work') AND r.entity_type='WORK') OR (ce.link_role IN ('cast','director','screenwriter','original_author','author') AND r.entity_type='PERSON'))
AND EXISTS (
    SELECT 1 FROM content_policy_v1.content_eligibility p
    JOIN content_policy_v1.release rel USING (policy_version)
    WHERE rel.status='ACTIVE' AND p.purpose='serving'
      AND p.eligible AND p.content_id=c.content_id
)
AND
NOT EXISTS (
    SELECT 1 FROM content_policy_v1.blocked_node b
    WHERE left(b.node_key,7)='entity:'
      AND b.node_key='entity:' || e.entity_id
)
AND NOT EXISTS (
    SELECT 1 FROM content_policy_v1.blocked_node b
    WHERE left(b.node_key,7)='entity:'
      AND b.node_key='entity:' ||
          COALESCE(e.canonical_entity_id,e.entity_id)
)
;

REVOKE ALL ON service_api_v1.structured_entity, service_api_v1.structured_content_entity FROM PUBLIC;
GRANT SELECT ON service_api_v1.structured_entity, service_api_v1.structured_content_entity TO service_read;
