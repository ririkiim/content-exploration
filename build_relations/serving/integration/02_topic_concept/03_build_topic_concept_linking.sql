\pset pager off
\timing on

BEGIN;

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

CREATE SCHEMA IF NOT EXISTS serving_integration_v1;


-- ============================================================
-- 1. 토픽 - 개념 연결
--
-- 기존 승인 상태와 근거를 보존한다.
-- 기존 정책을 직접 활성화하지 않는다.
-- 통합 탐색용 활용 여부를 별도로 관리한다.
-- ============================================================

CREATE OR REPLACE VIEW
serving_integration_v1.topic_concept_link AS

SELECT
    b.source_key,
    b.target_key,
    b.topic_id,
    b.concept_id,

    t.content_id,
    t.content_type,

    c.concept_label,
    c.search_role,

    b.relation_type,
    b.status,
    b.status_origin,

    b.traversal_eligible
        AS original_traversal_eligible,

    b.policy_is_active
        AS original_policy_is_active,

    true AS integration_traversal_eligible,

    'TOPIC_CONCEPT_LINKING'::text
        AS integration_source,

    'topic-concept-integration-v1'::text
        AS integration_policy_version,

    b.policy_id,
    b.evidence_run_id,
    b.decision_id,
    b.candidate_id,
    b.rule_id,
    b.rule_version,
    b.snapshot_id,
    b.reason,
    b.evidence

FROM serving_v1.topic_concept b

JOIN serving_v1.topic t
    ON t.topic_key = b.source_key

JOIN serving_v1.concept c
    ON c.concept_key = b.target_key

JOIN serving_v1.content w
    ON w.content_id = t.content_id

JOIN serving_v1.content_topic ct
    ON ct.target_key = t.topic_key
   AND ct.source_key = t.content_key
   AND ct.content_id = t.content_id

WHERE b.status = 'ACCEPTED'
  AND b.policy_id = 3
  AND b.evidence_run_id = 2
  AND ct.traversal_eligible IS TRUE
  AND c.search_role = 'TOPIC';


-- ============================================================
-- 2. 작품별 확장 개념
--
-- 동일 작품의 여러 토픽이 같은 개념에 연결되더라도
-- 작품 - 개념 조합은 한 번만 생성한다.
--
-- 개별 토픽 연결 근거는 위 뷰에서 조회할 수 있다.
-- ============================================================

CREATE OR REPLACE VIEW
serving_integration_v1.topic_concept_membership AS

SELECT
    content_id,
    content_type,

    'content:' || content_id::text
        AS source_key,

    target_key,

    concept_id,
    concept_label,

    COUNT(*) AS evidence_count,

    COUNT(DISTINCT topic_id)
        AS supporting_topic_count,

    ARRAY_AGG(
        DISTINCT topic_id
        ORDER BY topic_id
    ) AS supporting_topic_ids,

    'TOPIC_CONCEPT_LINKING'::text
        AS integration_source,

    integration_policy_version

FROM serving_integration_v1.topic_concept_link

WHERE integration_traversal_eligible IS TRUE

GROUP BY
    content_id,
    content_type,
    target_key,
    concept_id,
    concept_label,
    integration_policy_version;


-- ============================================================
-- 3. 무결성 검증
--
-- 실패하면 전체 트랜잭션을 롤백한다.
-- ============================================================

DO $$
DECLARE
    source_count bigint;
    integrated_count bigint;
    duplicated_edges bigint;
    duplicated_memberships bigint;
BEGIN

    SELECT COUNT(*)
    INTO source_count
    FROM serving_v1.topic_concept
    WHERE status = 'ACCEPTED'
      AND policy_id = 3
      AND evidence_run_id = 2;

    SELECT COUNT(*)
    INTO integrated_count
    FROM serving_integration_v1.topic_concept_link;

    IF source_count <> integrated_count THEN
        RAISE EXCEPTION
            'Relation count mismatch: source %, integrated %',
            source_count,
            integrated_count;
    END IF;

    SELECT COUNT(*)
    INTO duplicated_edges
    FROM (
        SELECT source_key, target_key
        FROM serving_integration_v1.topic_concept_link
        GROUP BY source_key, target_key
        HAVING COUNT(*) > 1
    ) d;

    IF duplicated_edges > 0 THEN
        RAISE EXCEPTION
            'Duplicated topic-concept edges: %',
            duplicated_edges;
    END IF;

    SELECT COUNT(*)
    INTO duplicated_memberships
    FROM (
        SELECT content_id, concept_id
        FROM serving_integration_v1.topic_concept_membership
        GROUP BY content_id, concept_id
        HAVING COUNT(*) > 1
    ) d;

    IF duplicated_memberships > 0 THEN
        RAISE EXCEPTION
            'Duplicated memberships: %',
            duplicated_memberships;
    END IF;

    RAISE NOTICE 'Source relations: %', source_count;

    RAISE NOTICE
        'Integrated relations: %',
        integrated_count;

    RAISE NOTICE 'Integrity validation passed';

END $$;


COMMIT;