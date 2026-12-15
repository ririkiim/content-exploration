
BEGIN;

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';


-- ============================================================
-- 1. LLM 토픽 노드
-- ============================================================

CREATE VIEW serving_v1.topic AS

SELECT
    'topic:' || t.topic_id::text AS topic_key,

    'content:' || t.content_id::text AS content_key,

    t.*

FROM enrichment.active_topics t;


-- ============================================================
-- 2. 콘텐츠 - 토픽 관계
-- ============================================================

CREATE VIEW serving_v1.content_topic AS

SELECT
    'content:' || t.content_id::text AS source_key,

    'topic:' || t.topic_id::text AS target_key,

    'HAS_TOPIC'::text AS relation_type,

    'ACTIVE_RELEASE'::text AS status,

    'enrichment.active_topics'::text
        AS status_origin,

    true AS traversal_eligible,

    'active_topics'::text AS source_layer,

    t.release_version AS rule_version,

    jsonb_strip_nulls(
        jsonb_build_object(
            'release_id', t.release_id,
            'release_version', t.release_version,
            'run_id', t.run_id,
            'topic_type', t.topic_type,
            'evidence_level', t.evidence_level,
            'confidence', t.confidence,
            'semantic_review_status',
                t.semantic_review_status
        )
    ) AS evidence,

    t.content_id,
    t.content_type,
    t.topic_id,
    t.release_id,
    t.release_version,
    t.run_id,
    t.topic_type,
    t.semantic_review_status

FROM enrichment.active_topics t;


-- ============================================================
-- 3. B03 토픽 - 개념 관계
--
-- Policy 3 / Evidence Run 2
-- ACCEPTED 4,350건
-- 잠정 채택 상태 보존
-- ============================================================

CREATE VIEW serving_v1.topic_concept AS

SELECT
    'topic:' || c.topic_id::text AS source_key,

    'concept:' || c.concept_id AS target_key,

    'RELATED_TO_CONCEPT'::text AS relation_type,

    d.status,

    'enrichment.concept_link_decision'::text
        AS status_origin,

    false AS traversal_eligible,

    true AS selected_for_preview,

    'B03'::text AS source_layer,

    p.policy_version AS rule_version,

    jsonb_strip_nulls(
        jsonb_build_object(
            'decision_id', d.decision_id,
            'candidate_id', c.candidate_id,
            'policy_id', d.policy_id,
            'evidence_run_id', d.evidence_run_id,
            'snapshot_id', r.snapshot_id,
            'rule_id', d.rule_id,
            'reason', d.reason,
            'decision_payload', d.decision_payload,
            'candidate_status', c.status,
            'policy_stage', p.policy_stage,
            'role_version', p.role_version
        )
    ) AS evidence,

    c.topic_id,
    c.concept_id,
    c.candidate_id,
    c.status AS candidate_status,

    d.decision_id,
    d.policy_id,
    d.evidence_run_id,
    d.rule_id,
    d.reason,
    d.representative_candidate_id,
    d.decision_payload,

    p.policy_version,
    p.policy_stage,
    p.role_version,

    r.snapshot_id,

    EXISTS (
        SELECT 1
        FROM enrichment.concept_link_active_policy ap
        WHERE ap.policy_id = d.policy_id
    ) AS policy_is_active,

    d.created_at

FROM enrichment.concept_link_decision d

JOIN enrichment.topic_concept_candidate c
    ON c.candidate_id = d.candidate_id

JOIN enrichment.concept_link_policy p
    ON p.policy_id = d.policy_id

JOIN enrichment.concept_link_run r
    ON r.run_id = d.evidence_run_id

WHERE d.policy_id = 3
  AND d.evidence_run_id = 2
  AND d.status = 'ACCEPTED';


-- ============================================================
-- 4. B04 토픽 - 토픽 관계
--
-- selected_for_service = true
-- relation_accepted = false
-- 선정 후보 24,788건 보존
-- ============================================================

CREATE VIEW serving_v1.topic_relation AS

SELECT
    'topic:' || r.source_topic_id::text AS source_key,

    'topic:' || r.target_topic_id::text AS target_key,

    CASE
        WHEN r.relation_accepted IS TRUE
            THEN 'ACCEPTED'

        WHEN r.selected_for_service IS TRUE
            THEN 'SELECTED_CANDIDATE'

        ELSE 'CANDIDATE'
    END AS status,

    'enrichment.v_current_topic_semantic_candidates_v1'::text
        AS status_origin,

    (
        r.selected_for_service IS TRUE
        AND r.relation_accepted IS TRUE
    ) AS traversal_eligible,

    r.selected_for_service AS selected_for_preview,

    'B04'::text AS source_layer,

    r.ranking_rule_version AS rule_version,

    jsonb_strip_nulls(
        jsonb_build_object(
            'edge_id', r.edge_id,
            'snapshot_id', r.snapshot_id,
            'score', r.score,
            'score_band', r.score_band,
            'source_topic_rank', r.source_topic_rank,
            'input_sha256', r.input_sha256,
            'selected_for_service',
                r.selected_for_service,
            'relation_accepted',
                r.relation_accepted,
            'payload', r.payload
        )
    ) AS evidence,

    r.*

FROM enrichment.v_current_topic_semantic_candidates_v1 r

WHERE r.selected_for_service IS TRUE;


COMMIT;
