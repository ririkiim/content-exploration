-- serving_lite_v1: full build of the flat serving tables (C + D + E), local source database only.
-- Reads graph_store_v1.* and the current service_api_v1 policy views; writes only schema serving_lite_v1.
-- graph_store_v1.edge/node (with run metadata) stay untouched: they are the history and rollback source (D).
BEGIN;
SET LOCAL lock_timeout = '5s';
DROP SCHEMA IF EXISTS serving_lite_v1 CASCADE;
CREATE SCHEMA serving_lite_v1;

-- C: node eligibility precomputed once per build (was: CASE + regex + content_eligibility subplans per row per request).
CREATE TABLE serving_lite_v1.node_flat AS
SELECT n.node_key, n.node_type, n.node_subtype, n.native_id, n.display_label,
       n.source_view, n.label_fallback_used,
       g.properties ->> 'confidence'     AS confidence,       -- JSONB key 10
       g.properties ->> 'evidence_level' AS evidence_level,   -- JSONB key 11
       false AS in_node_view
FROM service_api_v1.eligible_node n
JOIN graph_store_v1.node g ON g.node_key = n.node_key;
ALTER TABLE serving_lite_v1.node_flat ADD PRIMARY KEY (node_key);

-- E: flat edge table. No JSONB; the 9 edge JSONB keys and the target node's 2 keys become text columns
-- (text keeps the exact '->>' results). D: run metadata (snapshot_id, policy_id, decision_id, run_id, ...) is not copied.
-- Rows: eligible edges, plus the two relation families that views read without eligibility
-- (ERA_RELATION hierarchy, TOPIC_CONCEPT evidence overlap).
CREATE TABLE serving_lite_v1.edge_flat AS
SELECT e.edge_key, e.canonical_pair_key, e.edge_group, e.source_key, e.target_key, e.relation_type,
       e.direction_mode, e.score, e.usage_scope, e.candidate_tier,
       e.graph_export_eligible, e.general_semantic_eligible, e.explicit_exploration_eligible,
       e.traversal_eligible, e.next_hop_eligible, e.filter_eligible, e.rag_eligible, e.evidence_count,
       e.policy_version, e.review_id, e.review_decision, e.review_policy_version,
       e.semantic_expansion_eligible, e.temporal_traversal_eligible, e.topic_candidate_eligible,
       e.properties ->> 'membership_origin'                        AS membership_origin,              -- 1
       e.properties #>> '{source_evidence,base,topic_rank}'        AS source_topic_rank,              -- 2
       e.properties ->> 'tier'                                     AS era_tier_prop,                  -- 3
       e.properties ->> 'setting_status'                           AS setting_status,                 -- 4
       e.properties ->> 'setting_filter_eligible'                  AS setting_filter_eligible,        -- 5
       e.properties ->> 'era_association_filter_eligible'          AS era_association_filter_eligible,-- 6
       e.properties ->> 'graph_export_eligible'                    AS prop_graph_export_eligible,     -- 7
       e.properties ->> 'rag_text_eligible'                        AS rag_text_eligible,              -- 8
       e.properties ->> 'bibliographic_noise_only'                 AS bibliographic_noise_only,       -- 9
       tn.node_type     AS target_node_type,
       tn.node_subtype  AS target_node_subtype,
       tn.display_label AS target_display_label,
       tn.properties ->> 'confidence'     AS target_confidence,
       tn.properties ->> 'evidence_level' AS target_evidence_level,
       coalesce(e.graph_export_eligible AND s.node_key IS NOT NULL AND t.node_key IS NOT NULL, false) AS is_eligible,
       false AS is_temporal_hierarchy
FROM graph_store_v1.edge e
LEFT JOIN serving_lite_v1.node_flat s ON s.node_key = e.source_key
LEFT JOIN serving_lite_v1.node_flat t ON t.node_key = e.target_key
LEFT JOIN graph_store_v1.node tn ON tn.node_key = e.target_key
WHERE coalesce(e.graph_export_eligible AND s.node_key IS NOT NULL AND t.node_key IS NOT NULL, false)
   OR e.edge_group = 'ERA_RELATION'
   OR (e.edge_group = 'TOPIC_CONCEPT' AND e.usage_scope = 'EVIDENCE'
       AND e.source_key LIKE 'topic:%' AND e.target_key LIKE 'concept:%');
ALTER TABLE serving_lite_v1.edge_flat ADD PRIMARY KEY (edge_key);

-- Indexes mirror the access paths of the old views.
-- Not partial: hierarchy and overlap rows are read without eligibility.
CREATE INDEX edge_flat_source_idx ON serving_lite_v1.edge_flat (source_key, edge_group);
CREATE INDEX edge_flat_target_idx ON serving_lite_v1.edge_flat (target_key, edge_group);
CREATE INDEX edge_flat_topic_candidate_idx ON serving_lite_v1.edge_flat (source_key, candidate_tier, score DESC NULLS LAST)
    WHERE is_eligible AND topic_candidate_eligible;
CREATE INDEX node_flat_key_c_idx ON serving_lite_v1.node_flat (node_key COLLATE "C");

ANALYZE serving_lite_v1.edge_flat;

-- node view membership (CONTENT, or touched by an eligible edge).
UPDATE serving_lite_v1.node_flat n SET in_node_view = true
WHERE n.node_type = 'CONTENT'
   OR EXISTS (SELECT 1 FROM serving_lite_v1.edge_flat e WHERE e.is_eligible AND e.source_key = n.node_key)
   OR EXISTS (SELECT 1 FROM serving_lite_v1.edge_flat e WHERE e.is_eligible AND e.target_key = n.node_key);

-- Era hierarchy membership: relation-type specific eligibility (era tables + both ends in node view).
UPDATE serving_lite_v1.edge_flat f SET is_temporal_hierarchy = true
FROM service_api_v1.temporal_hierarchy_edge h WHERE h.edge_key = f.edge_key;

-- Drop ERA_RELATION rows that are neither eligible nor in the hierarchy (not read by any view).
DELETE FROM serving_lite_v1.edge_flat
WHERE edge_group = 'ERA_RELATION' AND NOT is_eligible AND NOT is_temporal_hierarchy;

ANALYZE serving_lite_v1.node_flat;
ANALYZE serving_lite_v1.edge_flat;
COMMIT;
