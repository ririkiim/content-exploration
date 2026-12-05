CREATE VIEW service_api_v1.structured_evidence
WITH (security_barrier=true) AS
SELECT ev.evidence_id, ev.content_entity_id, ev.evidence_type,
       ev.source_name, ev.source_ref, ev.source_group,
       ev.evidence_text, ev.evidence_location, ev.quote_valid
FROM public.content_entity_evidence ev
JOIN service_api_v1.structured_content_entity ce
USING (content_entity_id);

CREATE VIEW service_api_v1.structured_kmdb_credit
WITH (security_barrier=true) AS
SELECT k.credit_id, k.kmdb_id, k.original_type,
       k.original_title, k.original_parse_status, k.link_role
FROM public.kmdb_credit k
WHERE k.link_role='original_author'
  AND k.original_parse_status='parsed'
  AND EXISTS (
      SELECT 1
      FROM service_api_v1.structured_evidence ev
      WHERE ev.evidence_type='metadata'
        AND ev.source_name='kmdb'
        AND ev.quote_valid IS DISTINCT FROM FALSE
        AND k.credit_id=CASE
            WHEN ev.source_ref ~ '^kmdb_credit:[0-9]{1,18}$'
            THEN split_part(ev.source_ref, ':', 2)::bigint
        END
  );

CREATE VIEW service_api_v1.structured_rag_author
WITH (security_barrier=true) AS
SELECT ev.content_entity_id, k.original_type,
       ev.evidence_id, k.credit_id
FROM public.content_entity_evidence ev
JOIN LATERAL (
    SELECT k.credit_id, k.kmdb_id, k.original_type
    FROM public.kmdb_credit k
    WHERE k.credit_id=CASE
        WHEN ev.source_ref ~ '^kmdb_credit:[0-9]{1,18}$'
        THEN split_part(ev.source_ref, ':', 2)::bigint
    END
      AND k.link_role='original_author'
      AND k.original_parse_status='parsed'
      AND ev.evidence_location->>'credit_id'=k.credit_id::text
      AND ev.evidence_location->>'kmdb_id'=k.kmdb_id::text
      AND ev.evidence_location->>'original_title'=k.original_title
    OFFSET 0
) k ON TRUE
JOIN LATERAL (
    SELECT ce.content_id
    FROM service_api_v1.structured_content_entity ce
    WHERE ce.content_entity_id=ev.content_entity_id
      AND ev.evidence_location->>'content_id'=ce.content_id::text
    OFFSET 0
) ce ON TRUE
JOIN LATERAL (
    SELECT 1
    FROM public.content_source_map m
    WHERE m.content_id=ce.content_id
      AND m.source_name='kmdb_movie'
      AND m.source_id=k.kmdb_id::text
    OFFSET 0
) m ON TRUE
WHERE ev.evidence_type='metadata'
  AND ev.source_name='kmdb'
  AND ev.quote_valid IS DISTINCT FROM FALSE;

REVOKE ALL ON
    service_api_v1.structured_evidence,
    service_api_v1.structured_kmdb_credit,
    service_api_v1.structured_rag_author
FROM PUBLIC;

GRANT SELECT ON
    service_api_v1.structured_evidence,
    service_api_v1.structured_kmdb_credit,
    service_api_v1.structured_rag_author
TO service_read;
