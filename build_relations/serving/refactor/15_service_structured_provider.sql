CREATE VIEW service_api_v1.structured_edge_detail
WITH (security_barrier=true) AS
SELECT ce.content_entity_id, ce.content_id, ce.entity_id,
       r.entity_id AS root_id, r.entity_name, r.entity_type,
       c.content_type, c.title, ce.link_role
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
    SELECT 1 FROM content_policy_v1.content_eligibility a
    JOIN content_policy_v1.release rel USING (policy_version)
    WHERE rel.status='ACTIVE' AND a.purpose='serving'
      AND a.eligible AND a.content_id=c.content_id
)
AND NOT EXISTS (
    SELECT 1 FROM content_policy_v1.blocked_node b
    WHERE left(b.node_key,7)='entity:'
      AND b.node_key='entity:' || e.entity_id
)
AND NOT EXISTS (
    SELECT 1 FROM content_policy_v1.blocked_node b
    WHERE left(b.node_key,7)='entity:'
      AND b.node_key='entity:' || r.entity_id
);

CREATE VIEW service_api_v1.structured_billing
WITH (security_barrier=true) AS
SELECT ev.content_entity_id, ev.source_name,
       CASE WHEN (ev.evidence_location #>> '{credit,billing_order}')
                    ~ '^[0-9]{1,6}$'
            THEN (ev.evidence_location #>> '{credit,billing_order}')::integer
       END AS ord
FROM public.content_entity_evidence ev
JOIN LATERAL (
    SELECT 1
    FROM service_api_v1.structured_content_entity ce
    WHERE ce.content_entity_id=ev.content_entity_id
      AND ce.link_role='cast'
    OFFSET 0
) ce ON TRUE
WHERE ev.evidence_type='metadata'
  AND ev.source_name IN ('kmdb','tmdb')
  AND (ev.evidence_location #>> '{credit,billing_order}')
       ~ '^[0-9]{1,6}$';

CREATE VIEW service_api_v1.structured_author_support
WITH (security_barrier=true) AS
SELECT ev.content_entity_id
FROM public.content_entity_evidence ev
JOIN LATERAL (
    SELECT 1 FROM public.kmdb_credit k
    WHERE k.credit_id=CASE
        WHEN ev.source_ref ~ '^kmdb_credit:[0-9]{1,18}$'
        THEN split_part(ev.source_ref, ':', 2)::bigint END
      AND k.link_role='original_author'
      AND k.original_parse_status='parsed'
      AND NULLIF(btrim(k.original_title),'') IS NOT NULL
    OFFSET 0
) k ON TRUE
JOIN LATERAL (
    SELECT 1
    FROM service_api_v1.structured_content_entity ce
    WHERE ce.content_entity_id=ev.content_entity_id
      AND ce.link_role='original_author'
    OFFSET 0
) ce ON TRUE
WHERE ev.evidence_type='metadata'
  AND ev.source_name='kmdb'
  AND ev.source_group='original-work-v1'
  AND ev.quote_valid IS DISTINCT FROM FALSE;

REVOKE ALL ON
    service_api_v1.structured_edge_detail,
    service_api_v1.structured_billing,
    service_api_v1.structured_author_support
FROM PUBLIC;

GRANT SELECT ON
    service_api_v1.structured_edge_detail,
    service_api_v1.structured_billing,
    service_api_v1.structured_author_support
TO service_read;
