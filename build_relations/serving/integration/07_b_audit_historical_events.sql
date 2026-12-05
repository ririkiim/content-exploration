BEGIN;

SET LOCAL statement_timeout = '300s';

\timing on
\pset pager off


-- ==================================================
-- 1. 전체 노드 및 엣지 임시 구성
-- ==================================================

CREATE TEMP TABLE audit_nodes
ON COMMIT DROP AS

SELECT

    node_key,
    node_type,
    node_subtype,
    display_label,

    regexp_replace(
        lower(display_label),
        '[[:space:][:punct:]·ㆍ・]',
        '',
        'g'
    ) AS normalized_label

FROM serving_v2.node;


CREATE UNIQUE INDEX
ON audit_nodes (node_key);


CREATE TEMP TABLE audit_edges
ON COMMIT DROP AS

SELECT

    edge_group,
    source_key,
    target_key,
    relation_type,
    usage_scope,
    review_decision,
    graph_export_eligible,
    general_semantic_eligible,
    temporal_traversal_eligible,
    explicit_exploration_eligible,
    filter_eligible

FROM serving_v2.edge;


CREATE INDEX ON audit_edges (source_key);
CREATE INDEX ON audit_edges (target_key);
CREATE INDEX ON audit_edges (edge_group);

ANALYZE audit_nodes;
ANALYZE audit_edges;


-- ==================================================
-- 2. 기존 ERA 사건 사전 확인
-- ==================================================

\echo === 기존 ERA EVENT 전체 ===

SELECT

    node_key,
    display_label,

    properties ->> 'start_year'
        AS start_year,

    properties ->> 'end_year_exclusive'
        AS end_year_exclusive,

    properties ->> 'precision'
        AS precision,

    properties ->> 'parent_era_code'
        AS parent_era_code,

    properties ->> 'year_range_filterable'
        AS year_range_filterable

FROM serving_v2.node

WHERE node_type = 'ERA'
  AND node_subtype = 'EVENT'

ORDER BY display_label;


-- ==================================================
-- 3. 주요 역사적 사건 점검 목록
-- 후보 검색용이며 자동 통합 규칙이 아님
-- ==================================================

CREATE TEMP TABLE audit_event_patterns (

    event_name TEXT PRIMARY KEY,
    label_pattern TEXT NOT NULL

) ON COMMIT DROP;


INSERT INTO audit_event_patterns VALUES

    -- 한국사

    ('임진왜란',
     '임진왜란|imjinwar|japaneseinvasionsofkorea'),

    ('정유재란',
     '정유재란|정유왜란'),

    ('병자호란',
     '병자호란|secondmanchuinvasionofkorea'),

    ('정묘호란',
     '정묘호란|firstmanchuinvasionofkorea'),

    ('동학농민운동',
     '동학농민|동학혁명|동학봉기|donghak'),

    ('갑신정변',
     '갑신정변|gapsincoup'),

    ('갑오개혁',
     '갑오개혁|gabo reform|gaboreform'),

    ('3·1운동',
     '31운동|삼일운동|marchfirstmovement'),

    ('한국전쟁',
     '한국전쟁|625전쟁|6.25사변|koreanwar'),

    ('제주4·3사건',
     '제주43|jejuuprising'),

    ('4·19혁명',
     '419혁명|419의거|aprilrevolution'),

    ('5·16군사정변',
     '516군사|516쿠데타|516혁명|may16coup'),

    ('12·12군사반란',
     '1212군사|1212사태|1212쿠데타'),

    ('5·18민주화운동',
     '518민주화|518항쟁|광주항쟁|광주민주화|gwangjuuprising'),

    ('6월민주항쟁',
     '6월항쟁|6월민주항쟁|junedemocraticstruggle'),

    ('화성연쇄살인사건',
     '화성연쇄살인|hwaseongserialmurders'),

    -- 세계사

    ('제1차세계대전',
     '제?1차세계대전|일차세계대전|worldwari$|worldwar1|firstworldwar|ww1$|wwi$'),

    ('제2차세계대전',
     '제?2차세계대전|이차세계대전|worldwarii$|worldwar2|secondworldwar|ww2$|wwii$'),

    ('프랑스혁명',
     '프랑스혁명|frenchrevolution'),

    ('러시아혁명',
     '러시아혁명|볼셰비키혁명|russianrevolution'),

    ('미국독립전쟁',
     '미국독립전쟁|미국독립혁명|americanrevolution'),

    ('미국남북전쟁',
     '남북전쟁|americancivilwar'),

    ('베트남전쟁',
     '베트남전쟁|월남전쟁|vietnamwar'),

    ('태평양전쟁',
     '태평양전쟁|pacificwar'),

    ('중일전쟁',
     '중일전쟁|sinojapanesewar'),

    ('아편전쟁',
     '아편전쟁|opiumwar'),

    ('십자군전쟁',
     '십자군전쟁|crusade'),

    ('홀로코스트',
     '홀로코스트|holocaust'),

    ('대공황',
     '대공황|greatdepression'),

    ('문화대혁명',
     '문화대혁명|문화혁명|culturalrevolution'),

    ('천안문사건',
     '천안문사건|천안문항쟁|tiananmen'),

    ('냉전',
     '^냉전$|^coldwar$'),

    ('베를린장벽붕괴',
     '베를린장벽|berlinwall'),

    ('1980년대',
     '^1980년대$|^1980s$');


-- ==================================================
-- 4. 주요 사건의 기존 노드 매칭
-- ==================================================

CREATE TEMP TABLE audit_named_matches
ON COMMIT DROP AS

SELECT

    p.event_name,
    n.node_key,
    n.node_type,
    n.node_subtype,
    n.display_label

FROM audit_event_patterns p

JOIN audit_nodes n

    ON n.normalized_label ~ p.label_pattern

WHERE n.node_type IN (
    'CONCEPT',
    'ENTITY',
    'ERA'
);


CREATE INDEX
ON audit_named_matches (node_key);


-- ==================================================
-- 5. 기존 사전 전체에서 추가 사건 후보 발견
-- ==================================================

CREATE TEMP TABLE audit_event_candidates
ON COMMIT DROP AS

SELECT DISTINCT

    node_key,
    node_type,
    node_subtype,
    display_label

FROM audit_nodes

WHERE

    node_type IN (
        'CONCEPT',
        'ENTITY',
        'ERA'
    )

AND (

    node_subtype = 'EVENT'

    OR normalized_label ~

        '전쟁|왜란|호란|항쟁|혁명|정변|반란|봉기|사변|학살|쿠데타|민주화운동|독립운동|대공황|조약|전투|war$|revolution$|uprising$|rebellion$|massacre$|battleof'

    OR node_key IN (

        SELECT node_key
        FROM audit_named_matches

    )

);


CREATE UNIQUE INDEX
ON audit_event_candidates (node_key);


-- ==================================================
-- 6. 사건 후보별 콘텐츠 연결 관계
-- ==================================================

CREATE TEMP TABLE audit_event_memberships
ON COMMIT DROP AS

SELECT DISTINCT

    e.target_key AS event_node_key,
    e.source_key AS content_key,
    c.node_subtype AS content_type,
    c.display_label AS content_title,

    e.edge_group,
    e.relation_type,

    e.graph_export_eligible,
    e.general_semantic_eligible,
    e.explicit_exploration_eligible,
    e.filter_eligible

FROM audit_edges e

JOIN audit_event_candidates a
    ON a.node_key = e.target_key

JOIN audit_nodes c
    ON c.node_key = e.source_key

WHERE c.node_type = 'CONTENT'

AND e.edge_group IN (

    'CONTENT_CONCEPT',
    'CONTENT_ENTITY',
    'CONTENT_ERA'

);


CREATE INDEX
ON audit_event_memberships (event_node_key);


-- ==================================================
-- 7. 주요 사건별 누락 및 중복 현황
-- ==================================================

\echo === 주요 사건별 기존 노드 존재 여부 ===

SELECT

    p.event_name,

    COUNT(m.node_key) FILTER (
        WHERE m.node_type = 'CONCEPT'
    ) AS concept_nodes,

    COUNT(m.node_key) FILTER (
        WHERE m.node_type = 'ENTITY'
    ) AS entity_nodes,

    COUNT(m.node_key) FILTER (
        WHERE m.node_type = 'ERA'
    ) AS era_nodes,

    COALESCE(

        string_agg(
            DISTINCT m.display_label,
            ' | '
        ),

        'NO_MATCH'

    ) AS matched_labels

FROM audit_event_patterns p

LEFT JOIN audit_named_matches m
    USING (event_name)

GROUP BY p.event_name

ORDER BY p.event_name;


-- ==================================================
-- 8. 주요 사건별 매체 커버리지
-- ==================================================

\echo === 주요 사건별 콘텐츠 연결 규모 ===

SELECT

    p.event_name,

    COUNT(DISTINCT e.content_key)
        AS total_content,

    COUNT(DISTINCT e.content_key) FILTER (
        WHERE e.content_type = 'movie'
    ) AS movie_count,

    COUNT(DISTINCT e.content_key) FILTER (
        WHERE e.content_type = 'tv'
    ) AS tv_count,

    COUNT(DISTINCT e.content_key) FILTER (
        WHERE e.content_type = 'book'
    ) AS book_count,

    COUNT(DISTINCT e.content_key) FILTER (
        WHERE e.graph_export_eligible
    ) AS graph_connected,

    COUNT(DISTINCT e.content_key) FILTER (
        WHERE NOT e.graph_export_eligible
    ) AS has_inactive_membership

FROM audit_event_patterns p

LEFT JOIN audit_named_matches n
    USING (event_name)

LEFT JOIN audit_event_memberships e

    ON e.event_node_key = n.node_key

GROUP BY p.event_name

ORDER BY total_content DESC, p.event_name;


-- ==================================================
-- 9. 사건별 개별 표현과 연결 상태
-- ==================================================

\echo === 주요 사건의 개별 노드와 연결 상태 ===

SELECT

    n.event_name,
    n.node_key,
    n.node_type,
    n.node_subtype,
    n.display_label,

    COUNT(DISTINCT e.content_key)
        AS content_count,

    COUNT(DISTINCT e.content_key) FILTER (
        WHERE e.graph_export_eligible
    ) AS active_content_count

FROM audit_named_matches n

LEFT JOIN audit_event_memberships e

    ON e.event_node_key = n.node_key

GROUP BY

    n.event_name,
    n.node_key,
    n.node_type,
    n.node_subtype,
    n.display_label

ORDER BY

    n.event_name,
    n.node_type,
    content_count DESC;


-- ==================================================
-- 10. 동일 사건 후보 표현 사이의 기존 개념 관계
-- ==================================================

\echo === 동일 사건 후보 표현 간 기존 개념 관계 ===

SELECT DISTINCT

    a.event_name,

    a.display_label AS source_label,
    b.display_label AS target_label,

    e.relation_type,
    e.review_decision,
    e.general_semantic_eligible,
    e.temporal_traversal_eligible

FROM audit_edges e

JOIN audit_named_matches a
    ON a.node_key = e.source_key

JOIN audit_named_matches b
    ON b.node_key = e.target_key
   AND b.event_name = a.event_name

WHERE e.edge_group = 'CONCEPT_RELATION'

ORDER BY

    a.event_name,
    source_label,
    target_label;


-- ==================================================
-- 11. 추가 사건 후보 인벤토리
-- ==================================================

\echo === 전체 사건 후보 유형별 규모 ===

SELECT

    node_type,
    node_subtype,
    COUNT(*) AS candidate_count

FROM audit_event_candidates

GROUP BY node_type, node_subtype

ORDER BY 1, 2;


\echo === 우선 점검 목록 외 추가 사건 후보 ===

SELECT

    n.node_key,
    n.node_type,
    n.node_subtype,
    n.display_label,

    COUNT(DISTINCT e.content_key)
        AS content_count,

    COUNT(DISTINCT e.content_key) FILTER (
        WHERE e.content_type = 'book'
    ) AS books,

    COUNT(DISTINCT e.content_key) FILTER (
        WHERE e.graph_export_eligible
    ) AS active_content_count

FROM audit_event_candidates n

LEFT JOIN audit_event_memberships e
    ON e.event_node_key = n.node_key

WHERE NOT EXISTS (

    SELECT 1

    FROM audit_named_matches m

    WHERE m.node_key = n.node_key

)

GROUP BY

    n.node_key,
    n.node_type,
    n.node_subtype,
    n.display_label

ORDER BY content_count DESC, n.display_label;


-- ==================================================
-- 12. 핵심 점검 사건의 실제 연결 콘텐츠 확인
-- ==================================================

\echo === 주요 한국사 및 사건별 연결 콘텐츠 ===

WITH ranked AS (

    SELECT DISTINCT

        n.event_name,
        e.content_key,
        e.content_type,
        e.content_title

    FROM audit_named_matches n

    JOIN audit_event_memberships e

        ON e.event_node_key = n.node_key

    WHERE n.event_name IN (

        '임진왜란',
        '병자호란',
        '동학농민운동',
        '5·18민주화운동',
        '6월민주항쟁',
        '화성연쇄살인사건',
        '1980년대'

    )

),

numbered AS (

    SELECT *,

        ROW_NUMBER() OVER (

            PARTITION BY
                event_name,
                content_type

            ORDER BY
                content_title,
                content_key

        ) AS rn

    FROM ranked

)

SELECT

    event_name,
    content_type,
    content_key,
    content_title

FROM numbered

WHERE rn <= 15

ORDER BY event_name, content_type, rn;


ROLLBACK;