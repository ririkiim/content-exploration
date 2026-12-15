-- Flat serving view bodies for service_api_v1 (AF05_SERVING_MODE=flat).
-- Same names, columns, types and results as the source views; they read serving_lite_v1 tables.
-- eligible_edge.properties still comes from the frozen graph_store_v1.edge (decision 2026-12-13).
-- Each body is applied as CREATE OR REPLACE VIEW with the live view options kept.

-- view: service_api_v1.eligible_node
SELECT f.node_key, f.node_type, f.node_subtype, f.native_id, f.display_label,
       g.properties, f.source_view, f.label_fallback_used
FROM serving_lite_v1.node_flat f
LEFT JOIN graph_store_v1.node g ON g.node_key = f.node_key;

-- view: service_api_v1.eligible_edge
SELECT f.edge_key, f.canonical_pair_key, f.edge_group, f.source_key, f.target_key, f.relation_type,
       f.direction_mode, f.score, f.usage_scope, f.candidate_tier, f.graph_export_eligible,
       f.general_semantic_eligible, f.explicit_exploration_eligible, f.traversal_eligible,
       f.next_hop_eligible, f.filter_eligible, f.rag_eligible, f.evidence_count,
       g.properties,
       f.policy_version, f.review_id, f.review_decision, f.review_policy_version,
       f.semantic_expansion_eligible, f.temporal_traversal_eligible, f.topic_candidate_eligible
FROM serving_lite_v1.edge_flat f
LEFT JOIN graph_store_v1.edge g ON g.edge_key = f.edge_key
WHERE f.is_eligible;

-- view: service_api_v1.explicit_edge
SELECT edge_key, canonical_pair_key, edge_group, source_key, target_key, relation_type, direction_mode,
       score, usage_scope, candidate_tier, next_hop_eligible
FROM serving_lite_v1.edge_flat
WHERE is_eligible AND explicit_exploration_eligible AND traversal_eligible;

-- view: service_api_v1.filter_edge
SELECT edge_key, edge_group, source_key, target_key, relation_type, direction_mode, usage_scope
FROM serving_lite_v1.edge_flat
WHERE is_eligible AND filter_eligible;

-- view: service_api_v1.semantic_edge
SELECT edge_key, canonical_pair_key, edge_group, source_key, target_key, relation_type, direction_mode,
       score, usage_scope, candidate_tier, next_hop_eligible, semantic_expansion_eligible
FROM serving_lite_v1.edge_flat
WHERE is_eligible AND general_semantic_eligible AND traversal_eligible;

-- view: service_api_v1.topic_candidate_edge
SELECT edge_key, source_key, target_key, relation_type, direction_mode, score, candidate_tier, usage_scope
FROM serving_lite_v1.edge_flat
WHERE is_eligible AND topic_candidate_eligible AND edge_group = 'TOPIC_RELATION'
  AND candidate_tier = ANY (ARRAY['PRIMARY'::text, 'EXPANSION'::text]);

-- view: service_api_v1.topic_concept_fallback
SELECT edge_key, source_key, target_key, edge_group, 'TOPIC_CONCEPT_FALLBACK'::text AS relation_type,
       score, usage_scope
FROM serving_lite_v1.edge_flat
WHERE is_eligible AND edge_group = 'TOPIC_CONCEPT' AND usage_scope = 'EVIDENCE';

-- view: service_api_v1.topic_concept_overlap
SELECT source_key AS topic_key, target_key AS concept_key
FROM serving_lite_v1.edge_flat
WHERE edge_group = 'TOPIC_CONCEPT' AND usage_scope = 'EVIDENCE'
  AND source_key ~~ 'topic:%' AND target_key ~~ 'concept:%';

-- view: service_api_v1.node
SELECT node_key, node_type, node_subtype, native_id, display_label
FROM serving_lite_v1.node_flat
WHERE in_node_view;

-- view: service_api_v1.contextual_signal
SELECT edge_key,
       membership_origin AS origin,
       source_topic_rank AS source_rank,
       CASE WHEN edge_group = 'CONTENT_TOPIC' THEN target_confidence END AS confidence,
       CASE WHEN edge_group = 'CONTENT_TOPIC' THEN target_evidence_level END AS evidence_level
FROM serving_lite_v1.edge_flat
WHERE is_eligible AND general_semantic_eligible AND traversal_eligible
  AND edge_group = ANY (ARRAY['CONTENT_CONCEPT'::text, 'CONTENT_TOPIC'::text]);

-- view: service_api_v1.feature_concept
SELECT source_key AS content_key,
       SUBSTRING(source_key FROM 9)::bigint AS content_id,
       target_display_label AS concept_label
FROM serving_lite_v1.edge_flat
WHERE is_eligible AND target_node_type IS NOT NULL
  AND edge_group = 'CONTENT_CONCEPT' AND general_semantic_eligible AND traversal_eligible;

-- view: service_api_v1.feature_topic
SELECT source_key AS content_key,
       SUBSTRING(source_key FROM 9)::bigint AS content_id,
       target_display_label AS topic_label,
       target_confidence AS confidence,
       target_evidence_level AS evidence_level
FROM serving_lite_v1.edge_flat
WHERE is_eligible AND target_node_type IS NOT NULL AND edge_group = 'CONTENT_TOPIC';

-- view: service_api_v1.temporal_candidate_edge
SELECT edge_key, source_key, target_key, relation_type,
       target_node_subtype AS era_kind, target_display_label AS era_label
FROM serving_lite_v1.edge_flat
WHERE is_eligible AND filter_eligible AND edge_group = 'CONTENT_ERA' AND target_node_type = 'ERA'
  AND era_tier_prop = 'PRIMARY' AND setting_status = 'ACTIVE' AND setting_filter_eligible = 'true';

-- view: service_api_v1.temporal_hierarchy_edge
SELECT edge_key, source_key, target_key, relation_type,
       target_node_subtype AS era_kind, target_display_label AS era_label, 'SECONDARY'::text AS era_tier
FROM serving_lite_v1.edge_flat
WHERE is_temporal_hierarchy;

-- view: service_api_v1.temporal_exploration_edge
SELECT t.edge_key, t.source_key, t.target_key, t.relation_type, t.era_kind, t.era_label, 'PRIMARY'::text AS era_tier
FROM service_api_v1.temporal_candidate_edge t
UNION ALL
SELECT edge_key, source_key, target_key, 'ERA_CONTEXT_ASSOCIATION'::text AS relation_type,
       target_node_subtype AS era_kind, target_display_label AS era_label, 'SECONDARY'::text AS era_tier
FROM serving_lite_v1.edge_flat
WHERE is_eligible AND filter_eligible AND edge_group = 'CONTENT_ERA' AND target_node_type = 'ERA'
  AND era_tier_prop = 'SECONDARY' AND era_association_filter_eligible = 'true'
  AND prop_graph_export_eligible = 'true' AND rag_text_eligible = 'true' AND bibliographic_noise_only = 'false'
UNION ALL
SELECT edge_key, source_key, target_key, relation_type, era_kind, era_label, era_tier
FROM service_api_v1.temporal_hierarchy_edge;
