BEGIN ISOLATION LEVEL REPEATABLE READ;

SET LOCAL statement_timeout = '900s';
SET LOCAL lock_timeout = '10s';

\timing on


-- ==================================================
-- 1. 검증용 임시 노드 및 엣지 생성
-- ==================================================

CREATE TEMP TABLE check_nodes
ON COMMIT DROP AS

SELECT
    node_key,
    node_type,
    node_subtype,
    display_label
FROM serving_v2.node;


CREATE UNIQUE INDEX
ON check_nodes (node_key);


CREATE TEMP TABLE check_edges
ON COMMIT DROP AS

SELECT
    edge_key,
    canonical_pair_key,
    edge_group,
    source_key,
    target_key,
    relation_type,
    direction_mode,
    candidate_tier,
    graph_export_eligible,
    general_semantic_eligible,
    explicit_exploration_eligible,
    traversal_eligible,
    next_hop_eligible,
    filter_eligible,
    rag_eligible,
    review_id,
    review_decision,
    semantic_expansion_eligible,
    temporal_traversal_eligible,
    topic_candidate_eligible,

    CASE
        WHEN edge_group = 'CONTENT_ERA'
        THEN properties
        ELSE NULL::jsonb
    END AS era_properties,

    CASE
        WHEN edge_group = 'CONCEPT_RELATION'
        THEN COALESCE(
            (properties ->> 'block_direct_temporal_hop')::BOOLEAN,
            FALSE
        )
        ELSE FALSE
    END AS temporal_blocked

FROM serving_v2.edge;


CREATE UNIQUE INDEX
ON check_edges (edge_key);

CREATE INDEX
ON check_edges (source_key);

CREATE INDEX
ON check_edges (target_key);

CREATE INDEX
ON check_edges (edge_group);

CREATE INDEX
ON check_edges (review_id);

ANALYZE check_nodes;
ANALYZE check_edges;


-- ==================================================
-- 2. 관계 엔드포인트 검증
-- ==================================================

CREATE TEMP TABLE check_endpoints
ON COMMIT DROP AS

SELECT source_key AS node_key
FROM check_edges

UNION

SELECT target_key
FROM check_edges;


CREATE UNIQUE INDEX
ON check_endpoints (node_key);


CREATE TEMP TABLE missing_endpoints
ON COMMIT DROP AS

SELECT node_key
FROM check_endpoints

EXCEPT

SELECT node_key
FROM check_nodes;


-- ==================================================
-- 3. 관계별 허용 노드 유형
-- ==================================================

CREATE TEMP TABLE expected_edge_types (
    edge_group TEXT PRIMARY KEY,
    source_type TEXT NOT NULL,
    target_type TEXT NOT NULL
) ON COMMIT DROP;


INSERT INTO expected_edge_types VALUES
    ('CONTENT_CONCEPT', 'content', 'concept'),
    ('CONCEPT_RELATION', 'concept', 'concept'),
    ('CONTENT_TOPIC', 'content', 'topic'),
    ('TOPIC_CONCEPT', 'topic', 'concept'),
    ('TOPIC_RELATION', 'topic', 'topic'),
    ('CONTENT_ENTITY', 'content', 'entity'),
    ('ENTITY_RELATION', 'entity', 'entity'),
    ('CONTENT_AUTHOR', 'content', 'author'),
    ('CONTENT_ERA', 'content', 'era'),
    ('ERA_RELATION', 'era', 'era');


CREATE TEMP TABLE invalid_edge_types
ON COMMIT DROP AS

SELECT
    e.edge_key,
    e.edge_group,
    e.source_key,
    e.target_key

FROM check_edges e

LEFT JOIN expected_edge_types t
    USING (edge_group)

WHERE t.edge_group IS NULL

   OR split_part(e.source_key, ':', 1)
      IS DISTINCT FROM t.source_type

   OR split_part(e.target_key, ':', 1)
      IS DISTINCT FROM t.target_type;


-- ==================================================
-- 4. 개념 리뷰 정책 행 단위 검증
-- ==================================================

CREATE TEMP TABLE invalid_review_policy
ON COMMIT DROP AS

SELECT
    e.edge_key,
    e.review_id,
    e.review_decision,
    r.review_decision AS stored_decision

FROM check_edges e

LEFT JOIN serving_v2.concept_relation_review_v1 r
    ON e.source_key = r.source_key
   AND e.target_key = r.target_key
   AND e.relation_type = r.relation_type

WHERE e.edge_group = 'CONCEPT_RELATION'

AND (

    e.review_id IS DISTINCT FROM r.review_id

    OR e.review_decision
       IS DISTINCT FROM r.review_decision

    OR e.semantic_expansion_eligible
       IS DISTINCT FROM COALESCE(
           r.semantic_expansion_eligible,
           FALSE
       )

    OR e.graph_export_eligible
       IS DISTINCT FROM e.semantic_expansion_eligible

    OR e.general_semantic_eligible
       IS DISTINCT FROM e.semantic_expansion_eligible

    OR e.traversal_eligible
       IS DISTINCT FROM e.semantic_expansion_eligible

    OR e.next_hop_eligible

    OR (
        e.temporal_traversal_eligible
        AND NOT e.semantic_expansion_eligible
    )

);


-- ==================================================
-- 5. B04 토픽 관계 정책 검증
-- ==================================================

CREATE TEMP TABLE invalid_topic_policy
ON COMMIT DROP AS

SELECT *
FROM check_edges

WHERE edge_group = 'TOPIC_RELATION'

AND (

    direction_mode <> 'DIRECTED'

    OR general_semantic_eligible

    OR traversal_eligible

    OR next_hop_eligible

    OR topic_candidate_eligible
       IS DISTINCT FROM (
           candidate_tier IN ('PRIMARY', 'EXPANSION')
       )

    OR graph_export_eligible
       IS DISTINCT FROM topic_candidate_eligible

);


-- ==================================================
-- 6. 내보내기 대상 노드 범위 계산
-- ==================================================

CREATE TEMP TABLE export_node_keys
ON COMMIT DROP AS

-- 모든 콘텐츠는 검색 및 상세 조회 가능하도록 유지

SELECT node_key

FROM check_nodes

WHERE split_part(node_key, ':', 1) = 'content'

UNION

-- 실제 그래프 관계의 출발 노드

SELECT source_key

FROM check_edges

WHERE graph_export_eligible

UNION

-- 실제 그래프 관계의 도착 노드

SELECT target_key

FROM check_edges

WHERE graph_export_eligible;


CREATE UNIQUE INDEX
ON export_node_keys (node_key);


-- ==================================================
-- 7. 검증 실패 시 즉시 중단
-- ==================================================


CREATE TEMP TABLE check_era_pairs
ON COMMIT DROP AS

SELECT *
FROM serving_integration_v1.content_era_pair_v3;

CREATE UNIQUE INDEX
ON check_era_pairs (source_key, target_key);

ANALYZE check_era_pairs;

DO $validation$
DECLARE
    node_count BIGINT;
    edge_count BIGINT;
    export_edge_count BIGINT;
    export_node_count BIGINT;
BEGIN

    SELECT COUNT(*)
    INTO node_count
    FROM check_nodes;

    SELECT COUNT(*)
    INTO edge_count
    FROM check_edges;

    SELECT COUNT(*)
    INTO export_edge_count
    FROM check_edges
    WHERE graph_export_eligible;

    SELECT COUNT(*)
    INTO export_node_count
    FROM export_node_keys;


    IF node_count <> 194842 THEN
        RAISE EXCEPTION
            '전체 노드 수 불일치: %',
            node_count;
    END IF;


    IF edge_count <> 744994 THEN
        RAISE EXCEPTION
            '전체 엣지 수 불일치: %',
            edge_count;
    END IF;


    IF export_edge_count <> 436517 THEN
        RAISE EXCEPTION
            '내보내기 엣지 수 불일치: %',
            export_edge_count;
    END IF;


    IF EXISTS (
        SELECT 1
        FROM check_nodes
        WHERE node_key IS NULL
           OR display_label IS NULL
           OR btrim(display_label) = ''
    ) THEN
        RAISE EXCEPTION
            '노드 식별자 또는 표시 이름 누락';
    END IF;


    IF EXISTS (
        SELECT 1
        FROM check_edges
        WHERE edge_key IS NULL
           OR source_key IS NULL
           OR target_key IS NULL
           OR btrim(source_key) = ''
           OR btrim(target_key) = ''
    ) THEN
        RAISE EXCEPTION
            '엣지 키 또는 엔드포인트 누락';
    END IF;


    IF EXISTS (
        SELECT 1
        FROM missing_endpoints
    ) THEN
        RAISE EXCEPTION
            '존재하지 않는 엔드포인트 발견';
    END IF;


    IF EXISTS (
        SELECT 1
        FROM check_edges
        WHERE source_key = target_key
    ) THEN
        RAISE EXCEPTION
            'Self-loop 발견';
    END IF;


    IF EXISTS (
        SELECT 1
        FROM invalid_edge_types
    ) THEN
        RAISE EXCEPTION
            '관계 노드 유형 불일치';
    END IF;


    IF EXISTS (
        SELECT 1
        FROM invalid_review_policy
    ) THEN
        RAISE EXCEPTION
            '개념 관계 리뷰 정책 불일치';
    END IF;


    IF EXISTS (
        SELECT 1
        FROM invalid_topic_policy
    ) THEN
        RAISE EXCEPTION
            'B04 토픽 정책 불일치';
    END IF;


    IF (
        SELECT COUNT(*)
        FROM check_edges
        WHERE temporal_blocked
    ) <> 119 THEN
        RAISE EXCEPTION
            '기존 시대 충돌 차단 수량 불일치';
    END IF;


    IF EXISTS (
        SELECT 1
        FROM check_edges
        WHERE temporal_blocked
          AND (
              graph_export_eligible
              OR general_semantic_eligible
              OR temporal_traversal_eligible
              OR traversal_eligible
          )
    ) THEN
        RAISE EXCEPTION
            '시대 충돌 관계 재활성화';
    END IF;


    IF EXISTS (
        SELECT 1
        FROM check_edges
        WHERE edge_group <> 'CONCEPT_RELATION'
          AND (
              review_id IS NOT NULL
              OR semantic_expansion_eligible
              OR temporal_traversal_eligible
          )
    ) THEN
        RAISE EXCEPTION
            '개념 리뷰 플래그 적용 범위 오류';
    END IF;


    IF EXISTS (
        SELECT 1
        FROM check_edges
        WHERE edge_group <> 'TOPIC_RELATION'
          AND topic_candidate_eligible
    ) THEN
        RAISE EXCEPTION
            '토픽 후보 플래그 적용 범위 오류';
    END IF;


    RAISE NOTICE '전체 노드: %', node_count;
    RAISE NOTICE '전체 엣지: %', edge_count;
    RAISE NOTICE '내보내기 노드: %', export_node_count;
    RAISE NOTICE '내보내기 엣지: %', export_edge_count;

    RAISE NOTICE '노드 및 엣지 키 고유성 PASS';
    RAISE NOTICE '엔드포인트 무결성 PASS';
    RAISE NOTICE '관계 노드 유형 PASS';
    RAISE NOTICE '개념 리뷰 정책 PASS';
    RAISE NOTICE 'B04 토픽 정책 PASS';
    RAISE NOTICE '시대 충돌 정책 PASS';



    -- =============================================
    -- 실제 통합 VIEW 구조 확인
    -- =============================================

    IF EXISTS (
        SELECT 1
        FROM pg_class c
        WHERE c.oid IN (
            'serving_v2.node'::regclass,
            'serving_v2.edge'::regclass,
            'serving_v2.edge_pre_review'::regclass
        )
          AND c.relkind <> 'v'
    ) THEN
        RAISE EXCEPTION '통합 객체 VIEW 구조 불일치';
    END IF;

    IF position(
        'serving_integration_v1.era_v3'
        IN pg_get_viewdef(
            'serving_v2.node'::regclass, false
        )
    ) = 0 THEN
        RAISE EXCEPTION 'node의 era_v3 참조 누락';
    END IF;

    IF position(
        'serving_integration_v1.content_era_pair_v3'
        IN pg_get_viewdef(
            'serving_v2.edge_pre_review'::regclass, false
        )
    ) = 0 THEN
        RAISE EXCEPTION 'edge_pre_review의 시대 v3 참조 누락';
    END IF;

    IF position(
        'serving_v2.edge_pre_review'
        IN pg_get_viewdef(
            'serving_v2.edge'::regclass, false
        )
    ) = 0 THEN
        RAISE EXCEPTION '최종 edge 정책 계층 불일치';
    END IF;


    -- =============================================
    -- 전체 노드 유형별 기준점 검증
    -- =============================================

    IF EXISTS (
        WITH expected(node_type, total) AS (
            VALUES
                ('CONTENT', 85395),
                ('CONCEPT', 24773),
                ('TOPIC', 9902),
                ('ENTITY', 54985),
                ('AUTHOR', 19551),
                ('ERA', 236)
        ),

        actual AS (
            SELECT node_type, count(*) AS total
            FROM check_nodes
            GROUP BY node_type
        )

        SELECT 1
        FROM expected x
        FULL JOIN actual a USING (node_type)
        WHERE x.total IS DISTINCT FROM a.total
    ) THEN
        RAISE EXCEPTION '노드 유형별 기준점 불일치';
    END IF;


    -- =============================================
    -- 전체 엣지 유형별 기준점 검증
    -- =============================================

    IF EXISTS (
        WITH expected(
            edge_group, total, exported
        ) AS (
            VALUES
                ('CONCEPT_RELATION', 44147, 32704),
                ('CONTENT_AUTHOR', 37555, 0),
                ('CONTENT_CONCEPT', 317824, 302933),
                ('CONTENT_ENTITY', 299713, 57450),
                ('CONTENT_ERA', 6330, 4399),
                ('CONTENT_TOPIC', 9902, 9902),
                ('ENTITY_RELATION', 142, 0),
                ('ERA_RELATION', 243, 20),
                ('TOPIC_CONCEPT', 4350, 4350),
                ('TOPIC_RELATION', 24788, 24759)
        ),

        actual AS (
            SELECT
                edge_group,
                count(*) AS total,
                count(*) FILTER (
                    WHERE graph_export_eligible
                ) AS exported

            FROM check_edges
            GROUP BY edge_group
        )

        SELECT 1
        FROM expected x
        FULL JOIN actual a USING (edge_group)

        WHERE x.total IS DISTINCT FROM a.total
           OR x.exported IS DISTINCT FROM a.exported
    ) THEN
        RAISE EXCEPTION '엣지 유형별 기준점 불일치';
    END IF;


    -- =============================================
    -- 실제 노드 유형 검증
    -- =============================================

    IF EXISTS (
        SELECT 1
        FROM check_nodes n
        WHERE lower(n.node_type)
            IS DISTINCT FROM
            split_part(n.node_key, ':', 1)
    ) THEN
        RAISE EXCEPTION '실제 노드 유형 불일치';
    END IF;


    -- =============================================
    -- 역사 관계 수량 및 판정 정책
    -- =============================================

    IF (
        SELECT count(*)
        FROM check_era_pairs
        WHERE era_association_filter_eligible
    ) <> 4399 THEN
        RAISE EXCEPTION '역사 연관 활성 수 불일치';
    END IF;

    IF (
        SELECT count(*)
        FROM check_era_pairs
        WHERE setting_filter_eligible
    ) <> 2303 THEN
        RAISE EXCEPTION '역사 배경 활성 수 불일치';
    END IF;

    IF (
        SELECT count(*)
        FROM serving_integration_v1.event_v1
    ) <> 4316 THEN
        RAISE EXCEPTION '역사 최종 판정 수 불일치';
    END IF;

    IF (
        SELECT count(*)
        FROM serving_integration_v1.event_node_v1
    ) <> 28 THEN
        RAISE EXCEPTION '신규 역사 노드 수 불일치';
    END IF;

    IF (
        SELECT count(*)
        FROM serving_integration_v1.event_v1
        WHERE COALESCE(
            (decision->>'soft_suppressed')::boolean,
            false
        )
    ) <> 190 THEN
        RAISE EXCEPTION '기존 관계 억제 수 불일치';
    END IF;


    -- =============================================
    -- 역사 관계 행 단위 검증
    -- =============================================

    IF EXISTS (
        SELECT 1
        FROM check_era_pairs p

        LEFT JOIN serving_integration_v1.event_v1 d
            ON p.source_key = d.source_key
           AND p.target_key = d.target_key

        WHERE
            (
                p.setting_filter_eligible
                AND NOT p.era_association_filter_eligible
            )

            OR p.graph_export_eligible
                IS DISTINCT FROM
                p.era_association_filter_eligible

            OR (
                p.graph_export_eligible
                AND p.tier IN ('HOLD', 'EXCLUDED')
            )

            OR (
                p.graph_export_eligible
                AND COALESCE(
                    (d.decision->>'soft_suppressed')::boolean,
                    false
                )
            )

            OR p.traversal_eligible
    ) THEN
        RAISE EXCEPTION '역사 관계 정책 불일치';
    END IF;


    -- =============================================
    -- 역사 원본과 최종 통합 Edge 비교
    -- =============================================

    IF EXISTS (
        SELECT 1

        FROM check_era_pairs p

        FULL JOIN (
            SELECT *
            FROM check_edges
            WHERE edge_group = 'CONTENT_ERA'
        ) e

            ON p.source_key = e.source_key
           AND p.target_key = e.target_key

        WHERE p.source_key IS NULL
           OR e.source_key IS NULL

           OR p.graph_export_eligible
                IS DISTINCT FROM
                e.graph_export_eligible

           OR (
                p.setting_filter_eligible
                OR p.era_association_filter_eligible
           ) IS DISTINCT FROM e.filter_eligible

           OR p.rag_text_eligible
                IS DISTINCT FROM e.rag_eligible

           OR p.setting_filter_eligible
                IS DISTINCT FROM (
                    e.era_properties
                    ->>'setting_filter_eligible'
                )::boolean

           OR p.era_association_filter_eligible
                IS DISTINCT FROM (
                    e.era_properties
                    ->>'era_association_filter_eligible'
                )::boolean

           OR p.tier IS DISTINCT FROM
                e.era_properties->>'tier'

           OR p.review_id IS DISTINCT FROM
                e.era_properties->>'review_id'

           OR e.review_id IS NOT NULL

           OR e.general_semantic_eligible
           OR e.explicit_exploration_eligible
           OR e.traversal_eligible
           OR e.next_hop_eligible
    ) THEN
        RAISE EXCEPTION '역사 관계 통합 플래그 불일치';
    END IF;


    -- =============================================
    -- 역사 계층 탐색 정책
    -- =============================================

    IF EXISTS (
        SELECT 1
        FROM check_edges
        WHERE edge_group = 'ERA_RELATION'
          AND (
              general_semantic_eligible
              OR explicit_exploration_eligible
              OR traversal_eligible
              OR next_hop_eligible
          )
    ) THEN
        RAISE EXCEPTION '역사 계층 탐색 정책 위반';
    END IF;


    -- =============================================
    -- 엔터티 명시적 탐색 정책
    -- =============================================

    IF EXISTS (
        SELECT 1
        FROM check_edges
        WHERE edge_group = 'CONTENT_ENTITY'
          AND (
              general_semantic_eligible

              OR graph_export_eligible
                    IS DISTINCT FROM
                    explicit_exploration_eligible

              OR traversal_eligible
                    IS DISTINCT FROM
                    explicit_exploration_eligible
          )
    ) THEN
        RAISE EXCEPTION '엔터티 탐색 정책 불일치';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM check_edges
        WHERE edge_group IN (
            'CONTENT_AUTHOR', 'ENTITY_RELATION'
        )
          AND (
              graph_export_eligible
              OR general_semantic_eligible
              OR explicit_exploration_eligible
              OR traversal_eligible
              OR next_hop_eligible
          )
    ) THEN
        RAISE EXCEPTION '미확정 저자 관계 활성화';
    END IF;

    RAISE NOTICE '통합 VIEW 의존성 PASS';
    RAISE NOTICE '노드 유형별 기준점 PASS';
    RAISE NOTICE '엣지 유형별 기준점 PASS';
    RAISE NOTICE '실제 노드 유형 PASS';
    RAISE NOTICE '역사 v3 통합 정책 PASS';
    RAISE NOTICE '역사 관계 행 단위 검증 PASS';
    RAISE NOTICE '역사 관계 플래그 일치 PASS';
    RAISE NOTICE '엔터티 명시적 탐색 정책 PASS';
    RAISE NOTICE '미확정 저자 탐색 제한 PASS';

    RAISE NOTICE 'FINAL GRAPH VALIDATION PASS';

END;
$validation$;


-- ==================================================
-- 8. 최종 노드 내보내기 규모
-- ==================================================

\echo === 노드 유형별 내보내기 범위 ===

SELECT
    n.node_type,
    COUNT(*) AS total_nodes,

    COUNT(*) FILTER (
        WHERE x.node_key IS NOT NULL
    ) AS export_nodes,

    COUNT(*) FILTER (
        WHERE x.node_key IS NULL
    ) AS postgres_only_nodes

FROM check_nodes n

LEFT JOIN export_node_keys x
    USING (node_key)

GROUP BY n.node_type

ORDER BY n.node_type;


\echo === 노드 세부 유형별 내보내기 범위 ===

SELECT
    n.node_type,
    n.node_subtype,

    COUNT(*) AS total_nodes,

    COUNT(*) FILTER (
        WHERE x.node_key IS NOT NULL
    ) AS export_nodes

FROM check_nodes n

LEFT JOIN export_node_keys x
    USING (node_key)

GROUP BY
    n.node_type,
    n.node_subtype

ORDER BY 1, 2;


-- ==================================================
-- 9. 그래프 엣지 내보내기 규모
-- ==================================================

\echo === 엣지 유형별 내보내기 범위 ===

SELECT
    edge_group,
    COUNT(*) AS total_edges,

    COUNT(*) FILTER (
        WHERE graph_export_eligible
    ) AS export_edges,

    COUNT(*) FILTER (
        WHERE NOT graph_export_eligible
    ) AS postgres_only_edges

FROM check_edges

GROUP BY edge_group

ORDER BY edge_group;


-- ==================================================
-- 10. 그래프 연결이 없는 콘텐츠 확인
-- ==================================================

\echo === 내보내기 엣지가 없는 콘텐츠 ===

WITH connected_content AS (

    SELECT source_key AS node_key

    FROM check_edges

    WHERE graph_export_eligible
      AND source_key LIKE 'content:%'

    UNION

    SELECT target_key

    FROM check_edges

    WHERE graph_export_eligible
      AND target_key LIKE 'content:%'

)

SELECT
    n.node_subtype,

    COUNT(*) AS total_content,

    COUNT(*) FILTER (
        WHERE c.node_key IS NOT NULL
    ) AS connected_content,

    COUNT(*) FILTER (
        WHERE c.node_key IS NULL
    ) AS isolated_content

FROM check_nodes n

LEFT JOIN connected_content c
    USING (node_key)

WHERE n.node_key LIKE 'content:%'

GROUP BY n.node_subtype

ORDER BY n.node_subtype;


-- ==================================================
-- 11. 리뷰 정책에 의해 제외된 시대 관계 확인
-- ==================================================

\echo === 리뷰로 제외된 기존 시대 탐색 관계 ===

SELECT
    a.display_label AS source_label,
    b.display_label AS target_label,
    r.rule_id,
    r.luna_label,
    r.luna_risk_type,
    r.review_decision,
    r.luna_reason

FROM serving_v1.concept_relation old

JOIN serving_v2.concept_relation_review_v1 r
    ON old.source_key = r.source_key
   AND old.target_key = r.target_key
   AND old.relation_type = r.relation_type

JOIN check_nodes a
    ON a.node_key = r.source_key

JOIN check_nodes b
    ON b.node_key = r.target_key

WHERE old.temporal_traversal_eligible
  AND NOT r.semantic_expansion_eligible;


-- ==================================================
-- 12. EVENT / TIME_PERIOD 엔티티 확인
-- ==================================================

\echo === 시대 노드와 의미 중복 가능성이 있는 엔티티 ===

SELECT
    node_key,
    node_type,
    node_subtype,
    native_id,
    display_label,
    properties

FROM serving_v2.node

WHERE node_key LIKE 'entity:%'
  AND node_subtype IN ('EVENT', 'TIME_PERIOD')

ORDER BY node_subtype, display_label;


-- 검증용 임시 객체만 사용하였으므로 롤백



\echo === 대표 작품 역사 관계 최종 검증 ===

WITH expected(title, era_code, tier, setting) AS (
    VALUES
        ('웰컴 투 동막골', 'KOREAN_WAR', 'PRIMARY', true),
        ('포화 속으로', 'KOREAN_WAR', 'PRIMARY', true),
        ('고지전', 'KOREAN_WAR', 'PRIMARY', true),
        ('왕의 남자', 'JOSEON', 'PRIMARY', true),
        ('광해, 왕이 된 남자', 'JOSEON', 'PRIMARY', true),
        ('암살', 'JAPANESE_COLONIAL_KOREA', 'PRIMARY', true),
        ('밀정', 'JAPANESE_COLONIAL_KOREA', 'PRIMARY', true),
        ('내일은 뭐할거니', 'APRIL_REVOLUTION_KOREA',
            'SECONDARY', false)
)

SELECT
    x.title,
    x.era_code,

    EXISTS (
        SELECT 1
        FROM check_edges e

        JOIN check_nodes n
            ON n.node_key = e.source_key

        WHERE e.edge_group = 'CONTENT_ERA'
          AND n.display_label = x.title

          AND e.target_key = 'era:' || x.era_code

          AND e.graph_export_eligible

          AND e.era_properties->>'tier' = x.tier

          AND (
              e.era_properties
              ->>'era_association_filter_eligible'
          )::boolean

          AND (
              e.era_properties
              ->>'setting_filter_eligible'
          )::boolean = x.setting

    ) AS verification_pass

FROM expected x;


ROLLBACK;