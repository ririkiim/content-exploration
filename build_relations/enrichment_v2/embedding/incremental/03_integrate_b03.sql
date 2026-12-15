
\set ON_ERROR_STOP on

BEGIN;

SET LOCAL max_parallel_workers_per_gather = 0;
SET LOCAL work_mem = '64MB';
SET LOCAL statement_timeout = '180s';
SET LOCAL lock_timeout = '10s';

\echo === 기존 서비스 관계 보관 ===

CREATE TEMP TABLE b03_before ON COMMIT DROP AS
SELECT
    topic_id,
    concept_id,
    source_key,
    target_key
FROM serving_integration_v1.topic_concept_link;

SELECT count(*) AS before_links
FROM b03_before;

CREATE TEMP TABLE b03_edges_before ON COMMIT DROP AS
SELECT
    source_key,
    target_key,
    graph_export_eligible
FROM serving_v2.edge
WHERE relation_type = 'TOPIC_CONCEPT';

SELECT
    count(*) AS before_edges,
    count(*) FILTER (
        WHERE graph_export_eligible
    ) AS before_export
FROM b03_edges_before;

\echo === Policy 5 정합성 확인 ===

DO $$
BEGIN
    IF (
        SELECT count(*)
        FROM enrichment.concept_link_decision
        WHERE policy_id = 5
          AND status = 'ACCEPTED'
    ) <> 13280 THEN
        RAISE EXCEPTION 'Policy 5 승인 수 불일치';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM enrichment.concept_link_decision
        WHERE policy_id = 5
          AND evidence_run_id NOT IN (2, 4)
    ) THEN
        RAISE EXCEPTION '예상하지 않은 Evidence Run';
    END IF;
END $$;

\echo === serving_v1 누적 정책 연결 ===

DO $$
DECLARE
    old_def text;
    new_def text;
    pattern text :=
        'd\.policy_id\s*=\s*3\s+AND\s+d\.evidence_run_id\s*=\s*2';
BEGIN
    old_def := pg_get_viewdef(
        'serving_v1.topic_concept'::regclass, true
    );

    IF old_def ~ pattern THEN
        new_def := regexp_replace(
            old_def,
            pattern,
            'd.policy_id = 5'
        );

        EXECUTE
            'CREATE OR REPLACE VIEW serving_v1.topic_concept AS '
            || new_def;

    ELSIF old_def ~ 'd\.policy_id\s*=\s*5'
        AND old_def !~ 'd\.evidence_run_id\s*=\s*2'
    THEN
        RAISE NOTICE '이미 Policy 5 적용됨';

    ELSE
        RAISE EXCEPTION '기존 VIEW 조건 예상과 다름';
    END IF;
END $$;

\echo === 최신 개념 정책 적용 ===

CREATE OR REPLACE VIEW
serving_integration_v1.topic_concept_link AS

SELECT DISTINCT ON (b.topic_id, n.node_key)
    b.source_key,
    n.node_key AS target_key,
    b.topic_id,
    n.native_id::text AS concept_id,
    t.content_id,
    t.content_type,
    n.display_label AS concept_label,
    n.properties->>'search_role' AS search_role,
    b.relation_type,
    b.status,
    b.status_origin,
    b.traversal_eligible AS original_traversal_eligible,
    b.policy_is_active AS original_policy_is_active,
    true AS integration_traversal_eligible,
    'TOPIC_CONCEPT_LINKING'::text AS integration_source,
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

JOIN serving_v1.content w
    ON w.content_id = t.content_id

JOIN serving_v1.content_topic ct
    ON ct.target_key = t.topic_key
    AND ct.source_key = t.content_key
    AND ct.content_id = t.content_id

LEFT JOIN dictionary_quality_v1.identity_mapping m
    ON m.concept_id = b.concept_id
    AND m.release_id = 'f98c59fbcdb08092'

JOIN serving_v2.node n
    ON n.native_id::text = COALESCE(
        m.canonical_concept_id,
        b.concept_id
    )
    AND n.node_type::text = 'CONCEPT'

WHERE b.status = 'ACCEPTED'
  AND b.policy_id = 5
  AND ct.traversal_eligible IS TRUE
  AND n.properties->>'search_role' = 'TOPIC'

  AND NOT EXISTS (
      SELECT 1
      FROM dictionary_quality_v1.active_access_policy a
      WHERE a.concept_id IN (
          b.concept_id,
          n.native_id::text
      )
        AND a.action IN ('BLOCK', 'EXPLICIT_ONLY')
  )

ORDER BY
    b.topic_id,
    n.node_key,
    (b.concept_id = n.native_id::text) DESC,
    b.decision_id;

\echo === 서비스 링크 반영 결과 ===

CREATE TEMP TABLE b03_after ON COMMIT DROP AS
SELECT *
FROM serving_integration_v1.topic_concept_link;

SELECT
    evidence_run_id,
    content_type,
    count(*) AS links,
    count(DISTINCT topic_id) AS topics,
    count(DISTINCT content_id) AS contents
FROM b03_after
GROUP BY 1, 2
ORDER BY 1, 2;

SELECT
    count(*) AS total_links,
    count(DISTINCT topic_id) AS linked_topics,
    count(DISTINCT content_id) AS linked_contents,
    count(*) -
        count(DISTINCT (topic_id, concept_id))
        AS duplicate_pairs,
    count(*) FILTER (
        WHERE search_role IS DISTINCT FROM 'TOPIC'
    ) AS invalid_role
FROM b03_after;

\echo === 신규 승인 누락 검증 ===

SELECT count(*) AS missing_new_accepted
FROM enrichment.concept_link_decision d
JOIN enrichment.topic_concept_candidate c
    ON c.candidate_id = d.candidate_id
WHERE d.policy_id = 5
  AND d.evidence_run_id = 4
  AND d.status = 'ACCEPTED'
  AND NOT EXISTS (
      SELECT 1
      FROM b03_after a
      WHERE a.topic_id = c.topic_id
        AND a.concept_id = c.concept_id
  );

\echo === 기존 링크 변경 확인 ===

SELECT count(*) AS old_links_not_reproduced
FROM b03_before b
WHERE NOT EXISTS (
    SELECT 1
    FROM b03_after a
    WHERE a.source_key = b.source_key
      AND a.target_key = b.target_key
);

\echo === 콘텐츠 개념 Membership ===

SELECT
    content_type,
    count(*) AS memberships,
    count(*) FILTER (
        WHERE is_new_membership
    ) AS new_memberships,
    count(*) FILTER (
        WHERE is_new_traversable_membership
    ) AS new_traversable_memberships
FROM serving_integration_v1.topic_concept_membership
GROUP BY 1
ORDER BY 1;

\echo === 최종 서비스 그래프 반영 확인 ===

CREATE TEMP TABLE b03_edges_after ON COMMIT DROP AS
SELECT
    edge_key,
    edge_group,
    source_key,
    target_key,
    graph_export_eligible,
    general_semantic_eligible,
    traversal_eligible,
    rag_eligible
FROM serving_v2.edge
WHERE relation_type = 'TOPIC_CONCEPT';

SELECT
    edge_group,
    count(*) AS total,
    count(*) FILTER (
        WHERE graph_export_eligible
    ) AS export,
    count(*) FILTER (
        WHERE general_semantic_eligible
    ) AS semantic,
    count(*) FILTER (
        WHERE traversal_eligible
    ) AS traversal,
    count(*) FILTER (
        WHERE rag_eligible
    ) AS rag
FROM b03_edges_after
GROUP BY 1;

SELECT
    count(*) -
        count(DISTINCT edge_key) AS duplicate_edge_keys
FROM b03_edges_after;

SELECT count(*) AS links_missing_in_final_graph
FROM b03_after a
WHERE NOT EXISTS (
    SELECT 1
    FROM b03_edges_after e
    WHERE e.source_key = a.source_key
      AND e.target_key = a.target_key
);

\echo === 필수 무결성 검증 ===

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM b03_after
        GROUP BY topic_id, concept_id
        HAVING count(*) > 1
    ) THEN
        RAISE EXCEPTION '중복 B03 링크';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM b03_after
        WHERE search_role IS DISTINCT FROM 'TOPIC'
    ) THEN
        RAISE EXCEPTION '잘못된 개념 역할';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM b03_after a
        JOIN dictionary_quality_v1.active_access_policy p
            ON p.concept_id = a.concept_id
        WHERE p.action IN ('BLOCK', 'EXPLICIT_ONLY')
    ) THEN
        RAISE EXCEPTION '제한 개념 노출';
    END IF;
END $$;

ROLLBACK;

\echo === B03 VIEW DRY RUN 완료 / ROLLBACK ===

