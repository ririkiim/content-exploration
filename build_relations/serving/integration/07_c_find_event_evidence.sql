BEGIN;

SET LOCAL statement_timeout = '300s';

\timing on
\pset pager off


-- ==================================================
-- 1. 사건 검색 패턴
-- 자동 연결이 아닌 근거 발견용
-- ==================================================

CREATE TEMP TABLE event_patterns (
    event_name TEXT PRIMARY KEY,
    pattern TEXT NOT NULL
) ON COMMIT DROP;


INSERT INTO event_patterns VALUES

    ('정묘호란',
     '정묘[[:space:]]*호란|first manchu invasion'),

    ('정유재란',
     '정유[[:space:]]*(재란|왜란)|second japanese invasion'),

    ('동학농민운동',
     '동학[[:space:]]*(농민|혁명|운동|봉기)|donghak'),

    ('12·12군사반란',
     '12[[:space:]·.]*12[[:space:]]*(군사|사태|쿠데타|반란)|십이십이'),

    ('5·16군사정변',
     '5[[:space:]·.]*16[[:space:]]*(군사|혁명|쿠데타|정변)|may 16 coup'),

    ('십자군전쟁',
     '십자군|crusades?'),

    ('천안문사건',
     '천안문|톈안먼|tiananmen'),

    ('미국독립전쟁',
     '미국[[:space:]]*독립[[:space:]]*(전쟁|혁명)|american revolution|american war of independence'),

    ('5·18민주화운동',
     '5[[:space:]·.]*18[[:space:]]*(민주화|민주항쟁|항쟁|민중항쟁)|광주[[:space:]]*(민주항쟁|민주화|항쟁)|gwangju uprising'),

    ('6월민주항쟁',
     '6월[[:space:]]*(민주항쟁|항쟁|민주화운동)|june democratic struggle'),

    ('제주4·3사건',
     '제주[[:space:]]*4[[:space:]·.]*3|제주항쟁|제주도항쟁|jeju uprising'),

    ('임진왜란',
     '임진왜란|임진란|imjin war|japanese invasions of korea'),

    ('병자호란',
     '병자호란|second manchu invasion'),

    ('명량해전',
     '명량[[:space:]]*해전|battle of myeongryang'),

    ('계유정난',
     '계유정난|gyeyu rebellion'),

    ('냉전',
     '냉전|cold war');


-- ==================================================
-- 2. 제목, 줄거리, 도서 설명, LLM 토픽
-- ==================================================

CREATE TEMP TABLE event_text_sources
ON COMMIT DROP AS

SELECT
    content_key,
    content_type,
    title,
    'TITLE'::TEXT AS source_type,
    title AS source_text

FROM serving_v1.content

WHERE title IS NOT NULL

UNION ALL

SELECT
    content_key,
    content_type,
    title,
    'OVERVIEW'::TEXT,
    overview

FROM serving_v1.content

WHERE overview IS NOT NULL
  AND btrim(overview) <> ''

UNION ALL

SELECT
    e.source_key,
    c.content_type,
    c.title,
    'LLM_TOPIC'::TEXT,

    concat_ws(
        ' ',
        n.display_label,
        n.properties ->> 'context',
        n.properties ->> 'topic_context'
    )

FROM serving_v2.edge e

JOIN serving_v2.node n
    ON n.node_key = e.target_key

JOIN serving_v1.content c
    ON c.content_key = e.source_key

WHERE e.edge_group = 'CONTENT_TOPIC';


ANALYZE event_text_sources;


-- ==================================================
-- 3. 사건별 원본 근거 추출
-- ==================================================

CREATE TEMP TABLE event_text_hits
ON COMMIT DROP AS

SELECT

    p.event_name,
    t.content_key,
    t.content_type,
    t.title,
    t.source_type,

    (
        regexp_match(
            t.source_text,
            '(.{0,100}(?:' || p.pattern || ').{0,100})',
            'i'
        )
    )[1] AS matched_expression,

    (
        regexp_match(
            t.source_text,
            '(' || p.pattern || ')',
            'i'
        )
    )[1] AS matched_term

FROM event_text_sources t

JOIN event_patterns p

    ON t.source_text ~* p.pattern;


CREATE INDEX
ON event_text_hits (event_name, content_key);


-- ==================================================
-- 4. 사건별 근거 발견 규모
-- ==================================================

\echo === 사건별 추가 근거 발견 규모 ===

SELECT

    p.event_name,

    COUNT(DISTINCT h.content_key)
        AS content_count,

    COUNT(DISTINCT h.content_key) FILTER (
        WHERE h.content_type = 'movie'
    ) AS movies,

    COUNT(DISTINCT h.content_key) FILTER (
        WHERE h.content_type = 'tv'
    ) AS tv,

    COUNT(DISTINCT h.content_key) FILTER (
        WHERE h.content_type = 'book'
    ) AS books,

    COUNT(DISTINCT h.content_key) FILTER (
        WHERE h.source_type = 'TITLE'
    ) AS title_hits,

    COUNT(DISTINCT h.content_key) FILTER (
        WHERE h.source_type = 'OVERVIEW'
    ) AS overview_hits,

    COUNT(DISTINCT h.content_key) FILTER (
        WHERE h.source_type = 'LLM_TOPIC'
    ) AS topic_hits

FROM event_patterns p

LEFT JOIN event_text_hits h
    USING (event_name)

GROUP BY p.event_name

ORDER BY content_count DESC, p.event_name;


-- ==================================================
-- 5. 실제 작품 및 발견 근거
-- ==================================================

\echo === 사건별 콘텐츠 근거 예시 ===

WITH deduplicated AS (

    SELECT DISTINCT ON (
        event_name,
        content_key,
        source_type
    )

        event_name,
        content_key,
        content_type,
        title,
        source_type,
        matched_term,
        matched_expression

    FROM event_text_hits

    ORDER BY
        event_name,
        content_key,
        source_type,
        matched_term,
        matched_expression

),

numbered AS (

    SELECT *,

        ROW_NUMBER() OVER (

            PARTITION BY
                event_name,
                content_type

            ORDER BY
                CASE source_type
                    WHEN 'TITLE' THEN 1
                    WHEN 'LLM_TOPIC' THEN 2
                    ELSE 3
                END,
                content_key

        ) AS rn

    FROM deduplicated

)

SELECT

    event_name,
    content_key,
    content_type,
    title,
    source_type,
    matched_term,
    matched_expression

FROM numbered

WHERE rn <= 10

ORDER BY
    event_name,
    content_type,
    rn;


-- ==================================================
-- 6. 데모 주요 콘텐츠의 원본 데이터 확인
-- ==================================================

\echo === 핵심 콘텐츠 기존 설명 확인 ===

SELECT

    content_key,
    content_type,
    title,
    LEFT(overview, 1200) AS overview

FROM serving_v1.content

WHERE title IN (

    '서울의 봄',
    '택시운전사',
    '화려한 휴가',
    '1987',
    '명량',
    '남한산성',
    '봉오동 전투',
    '녹두꽃',
    '소년이 온다'

)

OR title LIKE '소년이 온다%'

ORDER BY title, content_key;


ROLLBACK;