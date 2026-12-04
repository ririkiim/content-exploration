
\pset pager off
\timing on

BEGIN ISOLATION LEVEL REPEATABLE READ;

SET LOCAL statement_timeout = 0;
SET LOCAL lock_timeout = '5s';
SET LOCAL max_parallel_workers_per_gather = 0;
SET LOCAL work_mem = '64MB';
SET LOCAL search_path = pg_catalog, public;


-- ============================================================
-- 1. 기존 서비스 뷰 보존
-- ============================================================

DO $$
BEGIN
    IF to_regclass(
        'dictionary_quality_v1.node_before_identity'
    ) IS NULL THEN

        EXECUTE format(
            'CREATE VIEW dictionary_quality_v1.node_before_identity AS %s',
            pg_get_viewdef('serving_v2.node'::regclass, true)
        );

    END IF;

    IF to_regclass(
        'dictionary_quality_v1.edge_before_identity'
    ) IS NULL THEN

        EXECUTE format(
            'CREATE VIEW dictionary_quality_v1.edge_before_identity AS %s',
            pg_get_viewdef('serving_v2.edge'::regclass, true)
        );

    END IF;
END $$;


-- ============================================================
-- 2. 적용할 릴리스 지정
-- ============================================================

CREATE OR REPLACE VIEW dictionary_quality_v1.active_mapping AS
SELECT *
FROM dictionary_quality_v1.identity_mapping
WHERE release_id = '6e297fa368bc213d';


CREATE OR REPLACE VIEW dictionary_quality_v1.active_role_override AS
SELECT *
FROM dictionary_quality_v1.role_override
WHERE release_id = '6e297fa368bc213d';


CREATE OR REPLACE VIEW dictionary_quality_v1.active_exception AS
SELECT *
FROM dictionary_quality_v1.content_identity_exception
WHERE release_id = '6e297fa368bc213d';


-- ============================================================
-- 3. 대표 개념 노드 생성
-- ============================================================

CREATE OR REPLACE VIEW dictionary_quality_v1.node_effective AS

WITH groups AS (
    SELECT
        m.canonical_concept_id,
        jsonb_agg(
            m.concept_id ORDER BY m.concept_id
        ) AS member_ids,
        jsonb_agg(
            c.concept_label ORDER BY c.concept_label
        ) AS aliases
    FROM dictionary_quality_v1.active_mapping m
    JOIN dictionary_v2.concept c USING (concept_id)
    GROUP BY m.canonical_concept_id
)

SELECT
    n.node_key,
    n.node_type,

    COALESCE(o.new_role, n.node_subtype) AS node_subtype,

    n.native_id,

    COALESCE(m.display_label, n.display_label)
        AS display_label,

    CASE
        WHEN m.concept_id IS NOT NULL THEN
            n.properties || jsonb_build_object(
                'canonical_concept_id', m.canonical_concept_id,
                'member_concept_ids', g.member_ids,
                'aliases', g.aliases,
                'dictionary_release_id', m.release_id
            )

        WHEN o.concept_id IS NOT NULL THEN
            n.properties || jsonb_build_object(
                'search_role', o.new_role,
                'original_search_role', o.old_role,
                'role_override_reason', o.reason,
                'dictionary_release_id', o.release_id
            )

        ELSE n.properties
    END AS properties,

    n.source_view,

    CASE
        WHEN m.concept_id IS NOT NULL THEN false
        ELSE n.label_fallback_used
    END AS label_fallback_used

FROM dictionary_quality_v1.node_before_identity n

LEFT JOIN dictionary_quality_v1.active_mapping m
    ON n.node_type = 'CONCEPT'
   AND n.native_id = m.concept_id

LEFT JOIN dictionary_quality_v1.active_role_override o
    ON n.node_type = 'CONCEPT'
   AND n.native_id = o.concept_id

LEFT JOIN groups g
    ON g.canonical_concept_id = m.canonical_concept_id

WHERE m.concept_id IS NULL
   OR m.concept_id = m.canonical_concept_id;


-- ============================================================
-- 4. 최종 관계에 대표 개념 적용
-- 기존 관계 리뷰 이후의 edge를 사용
-- ============================================================

CREATE OR REPLACE VIEW dictionary_quality_v1.edge_effective AS

WITH topic_exceptions AS (
    SELECT DISTINCT
        t.topic_key,
        'concept:' || x.concept_id AS concept_key
    FROM serving_v1.topic t
    JOIN dictionary_quality_v1.active_exception x
        USING (content_id)
),

mapped AS MATERIALIZED (

    SELECT
        e AS original,
        e.*,

        COALESCE(
            'concept:' || sm.canonical_concept_id,
            e.source_key
        ) AS mapped_source,

        COALESCE(
            'concept:' || tm.canonical_concept_id,
            e.target_key
        ) AS mapped_target,

        (
            sm.concept_id IS NOT NULL
            OR tm.concept_id IS NOT NULL
            OR sr.concept_id IS NOT NULL
            OR tr.concept_id IS NOT NULL
        ) AS touched,

        (
            sr.concept_id IS NOT NULL
            OR tr.concept_id IS NOT NULL
        ) AS genre_override,

        (
            ex.concept_id IS NOT NULL
            OR tx.concept_key IS NOT NULL
        ) AS excluded_exception

    FROM dictionary_quality_v1.edge_before_identity e

    LEFT JOIN dictionary_quality_v1.active_mapping sm
        ON e.source_key = 'concept:' || sm.concept_id

    LEFT JOIN dictionary_quality_v1.active_mapping tm
        ON e.target_key = 'concept:' || tm.concept_id

    LEFT JOIN dictionary_quality_v1.active_role_override sr
        ON e.source_key = 'concept:' || sr.concept_id

    LEFT JOIN dictionary_quality_v1.active_role_override tr
        ON e.target_key = 'concept:' || tr.concept_id

    LEFT JOIN dictionary_quality_v1.active_exception ex
        ON e.edge_group = 'CONTENT_CONCEPT'
       AND e.source_key = 'content:' || ex.content_id::text
       AND e.target_key = 'concept:' || ex.concept_id

    LEFT JOIN topic_exceptions tx
        ON e.edge_group = 'TOPIC_CONCEPT'
       AND e.source_key = tx.topic_key
       AND e.target_key = tx.concept_key
),

normalized AS (

    SELECT
        m.*,

        CASE
            WHEN edge_group = 'CONCEPT_RELATION'
             AND direction_mode = 'UNDIRECTED'
            THEN LEAST(mapped_source, mapped_target)
            ELSE mapped_source
        END AS s,

        CASE
            WHEN edge_group = 'CONCEPT_RELATION'
             AND direction_mode = 'UNDIRECTED'
            THEN GREATEST(mapped_source, mapped_target)
            ELSE mapped_target
        END AS t

    FROM mapped m
    WHERE touched
      AND NOT excluded_exception
      AND mapped_source <> mapped_target
),

-- 기존 관계 리뷰의 제외 판정을 통합으로 우회하지 않음

pair_veto AS (
    SELECT
        LEAST(s, t) AS a,
        GREATEST(s, t) AS b,

        BOOL_OR(
            COALESCE(review_decision <> 'KEEP', false)
            OR COALESCE(
                (properties->>'block_direct_temporal_hop')::boolean,
                false
            )
        ) AS veto

    FROM normalized
    WHERE edge_group = 'CONCEPT_RELATION'
    GROUP BY 1, 2
),

-- 중복 관계의 근거 보존 및 정책 통합

aggregated AS (

    SELECT
        edge_group, s, t, relation_type, direction_mode,

        BOOL_OR(genre_override) AS genre,

        BOOL_OR(COALESCE(general_semantic_eligible, false))
            AS any_general,

        BOOL_AND(COALESCE(general_semantic_eligible, false))
            AS all_general,

        BOOL_OR(COALESCE(graph_export_eligible, false))
            AS any_graph,

        BOOL_AND(COALESCE(graph_export_eligible, false))
            AS all_graph,

        BOOL_OR(COALESCE(explicit_exploration_eligible, false))
            AS any_explicit,

        BOOL_OR(COALESCE(next_hop_eligible, false))
            AS any_next,

        BOOL_OR(COALESCE(filter_eligible, false))
            AS any_filter,

        BOOL_OR(COALESCE(rag_eligible, false))
            AS any_rag,

        BOOL_AND(COALESCE(semantic_expansion_eligible, false))
            AS all_expansion,

        BOOL_AND(COALESCE(temporal_traversal_eligible, false))
            AS all_temporal,

        BOOL_OR(COALESCE(topic_candidate_eligible, false))
            AS any_topic,

        SUM(evidence_count)::bigint AS total_evidence,

        COUNT(*) AS original_edge_count,

        jsonb_agg(
            jsonb_build_object(
                'edge_key', edge_key,
                'source_key', source_key,
                'target_key', target_key,
                'score', score,
                'review_id', review_id,
                'review_decision', review_decision,
                'properties', properties
            )
            ORDER BY edge_key
        ) AS original_evidence

    FROM normalized

    GROUP BY
        edge_group, s, t, relation_type, direction_mode
),

-- 대표 관계의 점수와 원래 판정 정보 선택

best AS (

    SELECT DISTINCT ON (
        edge_group, s, t, relation_type, direction_mode
    )
        *

    FROM normalized

    ORDER BY
        edge_group, s, t, relation_type, direction_mode,
        general_semantic_eligible DESC NULLS LAST,
        graph_export_eligible DESC NULLS LAST,
        score DESC NULLS LAST,
        edge_key
),

resolved AS (

    SELECT
        b.*,

        a.total_evidence,
        a.original_edge_count,
        a.original_evidence,
        a.any_filter,
        a.any_rag,
        a.any_topic,

        COALESCE(v.veto, false) AS canonical_veto,

        CASE
            WHEN b.edge_group = 'CONCEPT_RELATION'
            THEN a.all_general
                 AND NOT COALESCE(v.veto, false)
                 AND NOT a.genre

            WHEN b.edge_group = 'CONTENT_CONCEPT'
            THEN a.any_general AND NOT a.genre

            ELSE a.any_general
        END AS effective_general,

        CASE
            WHEN b.edge_group = 'CONCEPT_RELATION'
            THEN a.all_graph
                 AND NOT COALESCE(v.veto, false)
                 AND NOT a.genre

            WHEN b.edge_group = 'CONTENT_CONCEPT'
            THEN a.any_graph AND NOT a.genre

            ELSE a.any_graph
        END AS effective_graph,

        CASE
            WHEN b.edge_group IN (
                'CONTENT_CONCEPT', 'CONCEPT_RELATION'
            )
            THEN a.any_explicit
                 AND NOT a.genre
                 AND NOT COALESCE(v.veto, false)
            ELSE a.any_explicit
        END AS effective_explicit,

        CASE
            WHEN b.edge_group IN (
                'CONTENT_CONCEPT', 'CONCEPT_RELATION'
            )
            THEN a.any_next
                 AND NOT a.genre
                 AND NOT COALESCE(v.veto, false)
            ELSE a.any_next
        END AS effective_next,

        b.edge_group = 'CONCEPT_RELATION'
            AND a.all_expansion
            AND a.all_general
            AND NOT a.genre
            AND NOT COALESCE(v.veto, false)
                AS effective_expansion,

        b.edge_group = 'CONCEPT_RELATION'
            AND a.all_temporal
            AND NOT a.genre
            AND NOT COALESCE(v.veto, false)
                AS effective_temporal

    FROM best b

    JOIN aggregated a USING (
        edge_group, s, t, relation_type, direction_mode
    )

    LEFT JOIN pair_veto v
        ON b.edge_group = 'CONCEPT_RELATION'
       AND LEAST(b.s, b.t) = v.a
       AND GREATEST(b.s, b.t) = v.b
)

-- 변경 대상이 아닌 관계는 원본 그대로 유지

SELECT (original).*
FROM mapped
WHERE NOT touched
  AND NOT excluded_exception

UNION ALL

SELECT

    jsonb_build_array(
        edge_group, s, t, relation_type
    )::text AS edge_key,

    CASE
        WHEN edge_group IN (
            'CONCEPT_RELATION', 'TOPIC_RELATION'
        )
        THEN jsonb_build_array(
            edge_group, LEAST(s, t), GREATEST(s, t)
        )::text
        ELSE NULL::text
    END AS canonical_pair_key,

    edge_group,
    s AS source_key,
    t AS target_key,
    relation_type,
    direction_mode,
    score,

    CASE
        WHEN edge_group IN (
            'CONTENT_CONCEPT', 'CONCEPT_RELATION'
        ) AND NOT effective_general
        THEN CASE
            WHEN any_filter THEN 'FILTER'
            ELSE 'INACTIVE'
        END
        ELSE usage_scope
    END AS usage_scope,

    CASE
        WHEN edge_group IN (
            'CONTENT_CONCEPT', 'CONCEPT_RELATION'
        ) AND NOT effective_general
        THEN 'NONE'
        ELSE candidate_tier
    END AS candidate_tier,

    effective_graph AS graph_export_eligible,
    effective_general AS general_semantic_eligible,
    effective_explicit AS explicit_exploration_eligible,

    (
        effective_general AND edge_group <> 'TOPIC_RELATION'
    ) OR effective_explicit AS traversal_eligible,

    CASE
        WHEN edge_group IN (
            'CONTENT_CONCEPT', 'CONCEPT_RELATION'
        )
        THEN effective_next AND effective_general
        ELSE effective_next
    END AS next_hop_eligible,

    any_filter AS filter_eligible,
    any_rag AS rag_eligible,

    total_evidence AS evidence_count,

    properties || jsonb_build_object(
        'dictionary_release_id', '6e297fa368bc213d',
        'canonical_source_key', s,
        'canonical_target_key', t,
        'canonical_review_veto', canonical_veto,
        'original_edge_count', original_edge_count,
        'canonical_source_evidence', original_evidence,
        'general_semantic_eligible', effective_general,
        'general_traversal_eligible', effective_general,
        'graph_export_eligible', effective_graph,
        'semantic_expansion_eligible', effective_expansion,
        'temporal_traversal_eligible', effective_temporal,
        'traversal_eligible',
            (
                effective_general
                AND edge_group <> 'TOPIC_RELATION'
            ) OR effective_explicit
    ) AS properties,

    'unified-edge-identity-exploration-v1.1'::text
        AS policy_version,

    review_id,
    review_decision,
    review_policy_version,

    effective_expansion AS semantic_expansion_eligible,
    effective_temporal AS temporal_traversal_eligible,
    any_topic AS topic_candidate_eligible

FROM resolved;


-- ============================================================
-- 5. 적용 전후 데이터 검증
-- ============================================================

\echo '=== 적용 전 관계 통계 ==='

CREATE TEMP TABLE dq_before ON COMMIT DROP AS
SELECT
    edge_group,
    COUNT(*) AS edges,
    COUNT(*) FILTER (
        WHERE graph_export_eligible
    ) AS exported,
    COUNT(*) FILTER (
        WHERE general_semantic_eligible
    ) AS semantic
FROM dictionary_quality_v1.edge_before_identity
GROUP BY edge_group;


CREATE TEMP TABLE dq_nodes ON COMMIT DROP AS
SELECT node_key, node_type, node_subtype
FROM dictionary_quality_v1.node_effective;

CREATE INDEX ON dq_nodes (node_key);


\echo '=== 개선된 관계 계산 ==='

CREATE TEMP TABLE dq_edges ON COMMIT DROP AS
SELECT
    edge_key,
    edge_group,
    source_key,
    target_key,
    graph_export_eligible,
    general_semantic_eligible,
    semantic_expansion_eligible,
    COALESCE(
        (properties->>'canonical_review_veto')::boolean,
        false
    ) AS review_veto
FROM dictionary_quality_v1.edge_effective;


\echo '=== 노드 감소 확인 ==='

SELECT
    (SELECT COUNT(*)
     FROM dictionary_quality_v1.node_before_identity
     WHERE node_type = 'CONCEPT') AS before_concepts,

    (SELECT COUNT(*)
     FROM dq_nodes
     WHERE node_type = 'CONCEPT') AS after_concepts;


\echo '=== 관계 적용 전후 비교 ==='

CREATE TEMP TABLE dq_after ON COMMIT DROP AS
SELECT
    edge_group,
    COUNT(*) AS edges,
    COUNT(*) FILTER (
        WHERE graph_export_eligible
    ) AS exported,
    COUNT(*) FILTER (
        WHERE general_semantic_eligible
    ) AS semantic
FROM dq_edges
GROUP BY edge_group;


SELECT
    b.edge_group,
    b.edges AS before_edges,
    a.edges AS after_edges,
    b.edges - a.edges AS removed,
    b.semantic AS before_semantic,
    a.semantic AS after_semantic,
    b.exported AS before_export,
    a.exported AS after_export
FROM dq_before b
JOIN dq_after a USING (edge_group)
ORDER BY b.edge_group;


CREATE TEMP TABLE dq_checks ON COMMIT DROP AS

SELECT 'DUPLICATE_NODE_KEY' AS check_name, COUNT(*) AS violations
FROM (
    SELECT node_key
    FROM dq_nodes
    GROUP BY node_key
    HAVING COUNT(*) > 1
) x

UNION ALL

SELECT 'DUPLICATE_EDGE_KEY', COUNT(*)
FROM (
    SELECT edge_key
    FROM dq_edges
    GROUP BY edge_key
    HAVING COUNT(*) > 1
) x

UNION ALL

SELECT 'SELF_LOOP', COUNT(*)
FROM dq_edges
WHERE source_key = target_key

UNION ALL

SELECT 'MISSING_ENDPOINT', COUNT(*)
FROM dq_edges e
LEFT JOIN dq_nodes s ON e.source_key = s.node_key
LEFT JOIN dq_nodes t ON e.target_key = t.node_key
WHERE s.node_key IS NULL OR t.node_key IS NULL

UNION ALL

SELECT 'ALIAS_NODE_REMAINING', COUNT(*)
FROM dq_nodes n
JOIN dictionary_quality_v1.active_mapping m
    ON n.node_key = 'concept:' || m.concept_id
WHERE m.concept_id <> m.canonical_concept_id

UNION ALL

SELECT 'GENRE_SEMANTIC_LEAK', COUNT(*)
FROM dq_edges e
JOIN dictionary_quality_v1.active_role_override o
    ON e.source_key = 'concept:' || o.concept_id
    OR e.target_key = 'concept:' || o.concept_id
WHERE e.general_semantic_eligible
   OR e.semantic_expansion_eligible

UNION ALL

SELECT 'REVIEW_POLICY_BYPASS', COUNT(*)
FROM dq_edges
WHERE review_veto
  AND (
      general_semantic_eligible
      OR semantic_expansion_eligible
      OR graph_export_eligible
  )

UNION ALL

SELECT 'CLASSICAL_TEXT_EXCEPTION_LEAK', COUNT(*)
FROM dq_edges e
JOIN dictionary_quality_v1.active_exception x
    ON e.source_key = 'content:' || x.content_id::text
JOIN dictionary_quality_v1.active_mapping m
    ON m.concept_id = x.concept_id
   AND e.target_key = 'concept:' || m.canonical_concept_id
WHERE e.edge_group = 'CONTENT_CONCEPT'
  AND e.general_semantic_eligible

UNION ALL

SELECT 'UNRELATED_EDGE_GROUP_CHANGED', COUNT(*)
FROM dq_before b
FULL OUTER JOIN dq_after a USING (edge_group)
WHERE COALESCE(b.edge_group, a.edge_group) NOT IN (
    'CONTENT_CONCEPT',
    'CONCEPT_RELATION',
    'TOPIC_CONCEPT'
)
AND (
    b.edges IS DISTINCT FROM a.edges
    OR b.exported IS DISTINCT FROM a.exported
    OR b.semantic IS DISTINCT FROM a.semantic
);


\echo '=== 최종 검증: 모두 0이어야 함 ==='

TABLE dq_checks;


DO $$
BEGIN

    IF EXISTS (
        SELECT 1
        FROM dq_checks
        WHERE violations <> 0
    ) THEN
        RAISE EXCEPTION '사전 적용 검증 실패';
    END IF;

    IF (
        SELECT COUNT(*)
        FROM dictionary_quality_v1.active_mapping
    ) <> 911 THEN
        RAISE EXCEPTION '매핑 수 불일치';
    END IF;

    IF (
        SELECT COUNT(*)
        FROM dictionary_quality_v1.node_before_identity
        WHERE node_type = 'CONCEPT'
    ) - (
        SELECT COUNT(*)
        FROM dq_nodes
        WHERE node_type = 'CONCEPT'
    ) <> 471 THEN
        RAISE EXCEPTION '대표 개념 감소 수 불일치';
    END IF;

END $$;


-- ============================================================
-- 6. 실제 서비스 전환
-- 검증이 통과한 경우에만 실행
-- ============================================================

CREATE OR REPLACE VIEW serving_v2.node AS
SELECT *
FROM dictionary_quality_v1.node_effective;


CREATE OR REPLACE VIEW serving_v2.edge AS
SELECT *
FROM dictionary_quality_v1.edge_effective;


COMMIT;

\echo '=== 사전 정책 실제 서비스 적용 완료 ==='
\echo 'release_id: 6e297fa368bc213d'

