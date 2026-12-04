
\pset pager off
\timing on

BEGIN ISOLATION LEVEL REPEATABLE READ;

SET LOCAL lock_timeout = '5s';
SET LOCAL max_parallel_workers_per_gather = 0;
SET LOCAL work_mem = '64MB';
SET LOCAL search_path = pg_catalog, public;

-- 기존 릴리스 확인

DO $guard$
BEGIN

    IF (
        SELECT COUNT(DISTINCT release_id)
        FROM dictionary_quality_v1.active_mapping
    ) <> 1

    OR NOT EXISTS (
        SELECT 1
        FROM dictionary_quality_v1.active_mapping
        WHERE release_id = 'c2241a90dba36274'
    ) THEN

        RAISE EXCEPTION 'Parent release mismatch';

    END IF;

    IF EXISTS (
        SELECT 1
        FROM dictionary_quality_v1.release
        WHERE release_id = 'f98c59fbcdb08092'
    ) THEN

        RAISE EXCEPTION 'Release already exists';

    END IF;

END
$guard$;


-- 도서 예외 대표 ID 검증

DO $books$
BEGIN

    IF (
        SELECT COUNT(DISTINCT content_id)

        FROM public.book_service_group_v2

        WHERE content_id IN (86446,92066,86078,140916,146898,92237,86723,86404,88824,147108,93702,146763,89588,86103,87446)
          AND content_id = representative_content_id
          AND is_visible IS TRUE
    ) <> 15 THEN

        RAISE EXCEPTION
            'Book exception representatives changed';

    END IF;

    IF NOT EXISTS (

        SELECT 1

        FROM public.book_service_group_v2

        WHERE content_id = 87797
          AND representative_content_id = 86446

    ) THEN

        RAISE EXCEPTION
            'Hidden edition mapping changed';

    END IF;

END
$books$;


CREATE TEMP TABLE staged_blocks AS

SELECT *

FROM (
    VALUES
    ('concept:C_7c810f6851cbc1c6f76b0f8a92352f9b', 'concept:C_fdf33888df24995d316b983522cb918f', 'RELATED_CONCEPT', 'MILITARY_ORGANIZATION_EVENT_CONFUSION'),
('concept:C_37900f00f9abab0105c33e4ec065ad33', 'concept:C_8e5773c880503d0a6af633e5909647e6', 'RELATED_CONCEPT', 'LOCATION_INSTITUTION_CONFUSION')
) v(source_key, target_key, relation_type, reason);


CREATE TEMP TABLE staged_roles AS

SELECT *

FROM (
    VALUES
    ('C_4d0951486bddc4401190db712d5be062', '미국대학위원회 선정 sat 추천도', 'TOPIC', 'GENERIC', 'METADATA_READING_LIST'),
('C_617bae2e1eca77989697c38defbe65a2', '서울대 권장도서 100선', 'TOPIC', 'GENERIC', 'METADATA_READING_LIST'),
('C_e6dc4f4c851546d51d06abf7b7ccabee', '최신개정판', 'TOPIC', 'GENERIC', 'METADATA_EDITION')
) v(concept_id, label, old_role, new_role, reason);


-- 실제 활성 상태에 대해 적용 대상 검증

CREATE TEMP TABLE confirmed_blocks AS

SELECT
    e.edge_key,
    b.reason

FROM dictionary_quality_v1.edge_effective e

JOIN staged_blocks b
    ON b.source_key = LEAST(e.source_key, e.target_key)
    AND b.target_key = GREATEST(e.source_key, e.target_key)
    AND b.relation_type = e.relation_type

WHERE e.edge_group = 'CONCEPT_RELATION'
  AND e.direction_mode = 'UNDIRECTED'
  AND e.general_semantic_eligible
  AND e.semantic_expansion_eligible;


DO $targets$
BEGIN

    IF (
        SELECT COUNT(*)
        FROM confirmed_blocks
    ) <> 2 THEN

        RAISE EXCEPTION 'Relation target mismatch';

    END IF;

    IF (
        SELECT COUNT(*)

        FROM staged_roles r

        JOIN dictionary_quality_v1.node_effective n

            ON n.node_key =
                'concept:' || r.concept_id

        WHERE n.node_subtype = r.old_role
    ) <> 3 THEN

        RAISE EXCEPTION 'Role target mismatch';

    END IF;

    -- 추가 별칭이 있는 경우 임의로 정책을 확장하지 않음

    IF EXISTS (

        SELECT 1

        FROM staged_roles r

        JOIN dictionary_quality_v1.active_mapping m

            ON m.canonical_concept_id = r.concept_id

        WHERE m.concept_id <> r.concept_id

    ) THEN

        RAISE EXCEPTION
            'Metadata target has additional aliases';

    END IF;

END
$targets$;


-- 적용 전 관계 상태 보존

CREATE TEMP TABLE before_edges AS

SELECT
    edge_key,
    edge_group,
    source_key,
    target_key,
    score,
    general_semantic_eligible,
    semantic_expansion_eligible,
    graph_export_eligible

FROM dictionary_quality_v1.edge_effective;

CREATE UNIQUE INDEX ON before_edges (edge_key);


-- 자식 릴리스 생성
-- 기존 매핑·역할·예외·접근 정책 유지

INSERT INTO dictionary_quality_v1.release
    (release_id, policy_version, payload)

SELECT
    'f98c59fbcdb08092',
    'runtime-exceptions-v1',

    payload || jsonb_build_object(
        'parent_release_id', 'c2241a90dba36274',
        'policy_version', 'runtime-exceptions-v1',
        'runtime_exception_policy', '{"policy_version": "runtime-exceptions-v1", "parent_release_id": "c2241a90dba36274", "relation_blocks": [{"concept_a": "C_7c810f6851cbc1c6f76b0f8a92352f9b", "concept_b": "C_fdf33888df24995d316b983522cb918f", "label_a": "korean army", "label_b": "한국전쟁", "relation_type": "RELATED_CONCEPT", "direction_mode": "UNDIRECTED", "observed_weight": 0.95, "reason": "MILITARY_ORGANIZATION_EVENT_CONFUSION", "observed_in": "D.P. ranking evaluation"}, {"concept_a": "C_37900f00f9abab0105c33e4ec065ad33", "concept_b": "C_8e5773c880503d0a6af633e5909647e6", "label_a": "seoul, south korea", "label_b": "서울대", "relation_type": "RELATED_CONCEPT", "direction_mode": "UNDIRECTED", "observed_weight": 0.7, "reason": "LOCATION_INSTITUTION_CONFUSION", "observed_in": "기생충 ranking evaluation"}], "role_overrides": [{"concept_id": "C_4d0951486bddc4401190db712d5be062", "label": "미국대학위원회 선정 sat 추천도", "old_role": "TOPIC", "new_role": "GENERIC", "reason": "METADATA_READING_LIST"}, {"concept_id": "C_617bae2e1eca77989697c38defbe65a2", "label": "서울대 권장도서 100선", "old_role": "TOPIC", "new_role": "GENERIC", "reason": "METADATA_READING_LIST"}, {"concept_id": "C_e6dc4f4c851546d51d06abf7b7ccabee", "label": "최신개정판", "old_role": "TOPIC", "new_role": "GENERIC", "reason": "METADATA_EDITION"}], "policy_sha256": "f98c59fbcdb080923d1f7ea493ad7c41c218719ec5d48102d99a40c4d3facf3d", "status": "STAGED"}'::jsonb
    )

FROM dictionary_quality_v1.release

WHERE release_id = 'c2241a90dba36274';


INSERT INTO dictionary_quality_v1.identity_mapping

    (release_id, concept_id, canonical_concept_id,
     display_label, basis, source)

SELECT
    'f98c59fbcdb08092', concept_id, canonical_concept_id,
    display_label, basis, source

FROM dictionary_quality_v1.identity_mapping
WHERE release_id = 'c2241a90dba36274';


INSERT INTO dictionary_quality_v1.role_override

    (release_id, concept_id, old_role, new_role, reason)

SELECT
    'f98c59fbcdb08092', concept_id, old_role, new_role, reason

FROM dictionary_quality_v1.role_override
WHERE release_id = 'c2241a90dba36274';


INSERT INTO dictionary_quality_v1.role_override

    (release_id, concept_id, old_role, new_role, reason)

SELECT
    'f98c59fbcdb08092', concept_id, old_role, new_role, reason

FROM staged_roles;


INSERT INTO dictionary_quality_v1.content_identity_exception

    (release_id, content_id, concept_id, reason)

SELECT
    'f98c59fbcdb08092', content_id, concept_id, reason

FROM dictionary_quality_v1.content_identity_exception
WHERE release_id = 'c2241a90dba36274';


INSERT INTO dictionary_quality_v1.concept_access_policy

    (release_id, concept_id, action, reason, label)

SELECT
    'f98c59fbcdb08092', concept_id, action, reason, label

FROM dictionary_quality_v1.concept_access_policy
WHERE release_id = 'c2241a90dba36274';


CREATE TABLE IF NOT EXISTS

dictionary_quality_v1.relation_block (

    release_id text NOT NULL
        REFERENCES dictionary_quality_v1.release(release_id),

    edge_key text NOT NULL,

    reason text NOT NULL,

    PRIMARY KEY (release_id, edge_key)
);


INSERT INTO dictionary_quality_v1.relation_block

    (release_id, edge_key, reason)

SELECT
    'f98c59fbcdb08092', edge_key, reason

FROM confirmed_blocks;


-- payload에 신규 릴리스의 실제 정책 행 반영

UPDATE dictionary_quality_v1.release

SET payload = payload || jsonb_build_object(

    'identity_mapping', (

        SELECT jsonb_agg(to_jsonb(m) ORDER BY concept_id)

        FROM dictionary_quality_v1.identity_mapping m

        WHERE release_id = 'f98c59fbcdb08092'
    ),

    'role_overrides', (

        SELECT jsonb_agg(to_jsonb(r) ORDER BY concept_id)

        FROM dictionary_quality_v1.role_override r

        WHERE release_id = 'f98c59fbcdb08092'
    ),

    'content_identity_exceptions', (

        SELECT jsonb_agg(
            to_jsonb(x) ORDER BY content_id, concept_id
        )

        FROM dictionary_quality_v1.content_identity_exception x

        WHERE release_id = 'f98c59fbcdb08092'
    ),

    'access_policy', (

        SELECT jsonb_agg(to_jsonb(a) ORDER BY concept_id)

        FROM dictionary_quality_v1.concept_access_policy a

        WHERE release_id = 'f98c59fbcdb08092'
    ),

    'relation_blocks', (

        SELECT jsonb_agg(to_jsonb(b) ORDER BY edge_key)

        FROM dictionary_quality_v1.relation_block b

        WHERE release_id = 'f98c59fbcdb08092'
    )
)

WHERE release_id = 'f98c59fbcdb08092';


-- 활성 정책 전환

CREATE OR REPLACE VIEW dictionary_quality_v1.active_mapping AS
SELECT *
FROM dictionary_quality_v1.identity_mapping
WHERE release_id = 'f98c59fbcdb08092';

CREATE OR REPLACE VIEW dictionary_quality_v1.active_role_override AS
SELECT *
FROM dictionary_quality_v1.role_override
WHERE release_id = 'f98c59fbcdb08092';

CREATE OR REPLACE VIEW dictionary_quality_v1.active_exception AS
SELECT *
FROM dictionary_quality_v1.content_identity_exception
WHERE release_id = 'f98c59fbcdb08092';

CREATE OR REPLACE VIEW
dictionary_quality_v1.active_access_policy AS
SELECT *
FROM dictionary_quality_v1.concept_access_policy
WHERE release_id = 'f98c59fbcdb08092';


CREATE OR REPLACE VIEW
dictionary_quality_v1.active_relation_block AS

SELECT *

FROM dictionary_quality_v1.relation_block

WHERE release_id = 'f98c59fbcdb08092';


CREATE OR REPLACE VIEW dictionary_quality_v1.edge_identity_core AS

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
        'dictionary_release_id', 'f98c59fbcdb08092',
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

CREATE OR REPLACE VIEW
dictionary_quality_v1.edge_effective AS

WITH policy AS MATERIALIZED (
    SELECT
        e AS original,
        e.*,

        CASE
            
    WHEN EXISTS (
        SELECT 1
        FROM dictionary_quality_v1.active_relation_block b
        WHERE b.edge_key = e.edge_key
    )
        THEN 'BLOCK'

    WHEN s.action = 'BLOCK'
    
              OR t.action = 'BLOCK'
                THEN 'BLOCK'

            WHEN s.action = 'EXPLICIT_ONLY'
              OR t.action = 'EXPLICIT_ONLY'
                THEN 'EXPLICIT_ONLY'
        END AS access_action

    FROM dictionary_quality_v1.edge_identity_core e

    LEFT JOIN dictionary_quality_v1.active_access_policy s
        ON e.source_key = 'concept:' || s.concept_id

    LEFT JOIN dictionary_quality_v1.active_access_policy t
        ON e.target_key = 'concept:' || t.concept_id
),

resolved AS (
    SELECT
        p.*,

        (
            access_action = 'EXPLICIT_ONLY'
            AND edge_group = 'CONTENT_CONCEPT'
            AND (
                COALESCE(general_semantic_eligible, false)
                OR COALESCE(explicit_exploration_eligible, false)
            )
        ) AS allow_explicit

    FROM policy p
    WHERE access_action IS NOT NULL
),

flags AS (
    SELECT
        r.*,

        (
            allow_explicit
            OR (
                access_action = 'EXPLICIT_ONLY'
                AND edge_group = 'TOPIC_CONCEPT'
                AND COALESCE(graph_export_eligible, false)
            )
        ) AS allow_export

    FROM resolved r
)

SELECT (original).*
FROM policy
WHERE access_action IS NULL

UNION ALL

SELECT
    edge_key,
    canonical_pair_key,
    edge_group,
    source_key,
    target_key,
    relation_type,
    direction_mode,
    score,

    CASE
        WHEN allow_explicit THEN 'EXPLICIT'
        WHEN allow_export THEN 'EVIDENCE'
        ELSE 'INACTIVE'
    END AS usage_scope,

    'NONE'::text AS candidate_tier,

    allow_export AS graph_export_eligible,
    false AS general_semantic_eligible,
    allow_explicit AS explicit_exploration_eligible,
    allow_explicit AS traversal_eligible,
    false AS next_hop_eligible,
    false AS filter_eligible,
    false AS rag_eligible,

    evidence_count,

    properties || jsonb_build_object(
        
    'concept_access_policy', access_action,

    'runtime_relation_block', EXISTS (
        SELECT 1
        FROM dictionary_quality_v1.active_relation_block b
        WHERE b.edge_key = flags.edge_key
    ),
    
        'graph_export_eligible', allow_export,
        'general_semantic_eligible', false,
        'general_traversal_eligible', false,
        'semantic_expansion_eligible', false,
        'explicit_exploration_eligible', allow_explicit,
        'traversal_eligible', allow_explicit,
        'next_hop_eligible', false,
        'filter_eligible', false,
        'rag_eligible', false,
        'temporal_traversal_eligible', false,
        'topic_candidate_eligible', false
    ) AS properties,

    'dictionary-rule-freeze-v1'::text AS policy_version,

    review_id,
    review_decision,
    review_policy_version,

    false AS semantic_expansion_eligible,
    false AS temporal_traversal_eligible,
    false AS topic_candidate_eligible

FROM flags;


-- 적용 후 관계 검증

CREATE TEMP TABLE after_edges AS

SELECT
    edge_key,
    edge_group,
    source_key,
    target_key,
    score,
    general_semantic_eligible,
    semantic_expansion_eligible,
    graph_export_eligible

FROM dictionary_quality_v1.edge_effective;

CREATE UNIQUE INDEX ON after_edges (edge_key);


CREATE TEMP TABLE after_nodes AS

SELECT
    node_key,
    node_type,
    node_subtype

FROM dictionary_quality_v1.node_effective;

CREATE UNIQUE INDEX ON after_nodes (node_key);


CREATE TEMP TABLE checks AS

SELECT
    'BLOCKED_RELATION_LEAK' AS check_name,
    COUNT(*) AS violations

FROM after_edges e

JOIN confirmed_blocks b USING (edge_key)

WHERE e.general_semantic_eligible
   OR e.semantic_expansion_eligible
   OR e.graph_export_eligible

UNION ALL

SELECT
    'BLOCKED_RELATION_MISSING',
    COUNT(*)

FROM confirmed_blocks b

LEFT JOIN after_edges e USING (edge_key)

WHERE e.edge_key IS NULL

UNION ALL

SELECT
    'METADATA_ROLE_MISMATCH',
    COUNT(*)

FROM staged_roles r

LEFT JOIN after_nodes n
    ON n.node_key = 'concept:' || r.concept_id

WHERE n.node_subtype IS DISTINCT FROM r.new_role

UNION ALL

SELECT
    'METADATA_SEMANTIC_LEAK',
    COUNT(*)

FROM after_edges e

JOIN staged_roles r

    ON e.source_key = 'concept:' || r.concept_id
    OR e.target_key = 'concept:' || r.concept_id

WHERE e.general_semantic_eligible
   OR e.semantic_expansion_eligible

UNION ALL

SELECT
    'SELF_LOOP',
    COUNT(*)

FROM after_edges

WHERE source_key = target_key

UNION ALL

SELECT
    'MISSING_ENDPOINT',
    COUNT(*)

FROM after_edges e

LEFT JOIN after_nodes s
    ON s.node_key = e.source_key

LEFT JOIN after_nodes t
    ON t.node_key = e.target_key

WHERE s.node_key IS NULL
   OR t.node_key IS NULL

UNION ALL

SELECT
    'ALIAS_NODE_REMAINING',
    COUNT(*)

FROM after_nodes n

JOIN dictionary_quality_v1.active_mapping m
    ON n.node_key = 'concept:' || m.concept_id

WHERE m.concept_id <> m.canonical_concept_id

UNION ALL

SELECT
    'UNRELATED_EDGE_CHANGED',
    COUNT(*)

FROM before_edges b

FULL OUTER JOIN after_edges a USING (edge_key)

WHERE NOT EXISTS (

    SELECT 1

    FROM confirmed_blocks x

    WHERE x.edge_key = COALESCE(a.edge_key, b.edge_key)
)

AND NOT EXISTS (

    SELECT 1

    FROM staged_roles r

    WHERE 'concept:' || r.concept_id IN (
        a.source_key, a.target_key,
        b.source_key, b.target_key
    )
)

AND to_jsonb(a) IS DISTINCT FROM to_jsonb(b);


\echo '=== 최종 예외 검증: 모두 0 ==='

TABLE checks;


DO $validate$
BEGIN

    IF EXISTS (
        SELECT 1 FROM checks
        WHERE violations <> 0
    ) THEN

        RAISE EXCEPTION 'Runtime exception validation failed';

    END IF;

END
$validate$;


\echo '=== 차단 관계 2건 ==='

SELECT
    e.edge_key,
    e.general_semantic_eligible,
    e.semantic_expansion_eligible,
    e.graph_export_eligible

FROM after_edges e

JOIN confirmed_blocks b USING (edge_key);


\echo '=== 역할 변경 3건 ==='

SELECT
    r.label,
    r.old_role,
    n.node_subtype AS new_role

FROM staged_roles r

JOIN after_nodes n
    ON n.node_key = 'concept:' || r.concept_id;


\echo '=== 관계 수 변화 ==='

WITH before_stats AS (

    SELECT
        edge_group,
        COUNT(*) AS edges,

        COUNT(*) FILTER (
            WHERE general_semantic_eligible
        ) AS semantic

    FROM before_edges
    GROUP BY edge_group
),

after_stats AS (

    SELECT
        edge_group,
        COUNT(*) AS edges,

        COUNT(*) FILTER (
            WHERE general_semantic_eligible
        ) AS semantic

    FROM after_edges
    GROUP BY edge_group
)

SELECT
    b.edge_group,

    b.edges AS before_edges,
    a.edges AS after_edges,

    b.semantic AS before_semantic,
    a.semantic AS after_semantic

FROM before_stats b

JOIN after_stats a USING (edge_group)

ORDER BY b.edge_group;


COMMIT;

\echo '=== Runtime exception release APPLIED ==='
