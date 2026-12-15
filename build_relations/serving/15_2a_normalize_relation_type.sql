BEGIN;

CREATE OR REPLACE VIEW serving_v1.concept_relation AS

SELECT
    'concept:' || r.concept_a AS source_key,
    'concept:' || r.concept_b AS target_key,

    r.relation_status AS status,

    'dictionary_v2.concept_relation_service_v2'::text
        AS status_origin,

    r.general_traversal_eligible AS traversal_eligible,

    jsonb_strip_nulls(
        to_jsonb(r)
    ) AS evidence,

    r.concept_a,
    r.concept_b,
    r.rule_id,
    r.weight,
    r.max_similarity,
    r.has_cross,
    r.mutual_rank,
    r.role_a,
    r.role_b,
    r.role_group,
    r.usage_scope,
    r.short_term_risk,

    COALESCE(
        NULLIF(btrim(r.relation_type), ''),
        'RELATED_CONCEPT'
    ) AS relation_type,

    r.rule_version,
    r.created_at,
    r.wikidata_evidence_count,
    r.wikidata_shared_qids,
    r.wikidata_support_status,
    r.temporal_relation,
    r.block_direct_temporal_hop,
    r.temporal_traversal_eligible,
    r.general_traversal_eligible,
    r.source_layer,
    r.source,
    r.relation_status,

    r.relation_type AS original_relation_type

FROM dictionary_v2.concept_relation_service_v2 r;

COMMIT;