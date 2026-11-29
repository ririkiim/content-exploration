CREATE UNIQUE INDEX uq_evidence_metadata_ref
ON public.content_entity_evidence (
    content_entity_id,
    source_name,
    source_group,
    source_ref
)
NULLS NOT DISTINCT
WHERE evidence_type = 'metadata';