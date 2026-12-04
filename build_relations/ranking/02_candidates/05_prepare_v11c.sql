
BEGIN ISOLATION LEVEL REPEATABLE READ;

SET LOCAL max_parallel_workers_per_gather = 0;
SET LOCAL statement_timeout = '900s';
SET LOCAL work_mem = '64MB';

SET LOCAL search_path =
    pg_temp, ranking_snapshot_c2241a90_v1, public;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM manifest
        WHERE payload->>'dictionary_release_id'
              = 'c2241a90dba36274'
          AND payload->>'validation_passed' = 'true'
    ) THEN
        RAISE EXCEPTION 'Invalid ranking snapshot';
    END IF;
END
$$;

-- 기존 19_b 평가 시드 20개 유지


-- 매체별 10개, 토픽 보유/미보유 각 5개 목표
-- 기존 스냅샷에서 결정적으로 선정


-- 원본 콘텐츠 → 서비스 대표 작품
-- 영화와 TV는 기존 ID 유지
-- 도서는 서비스 범위 ON 및 대표 작품 정책 적용

CREATE TEMP TABLE work_map AS

SELECT
    content_id,
    content_id AS work_id,
    media

FROM content
WHERE media IN ('movie', 'tv')

UNION ALL

SELECT
    c.content_id,
    g.representative_content_id AS work_id,
    c.media

FROM content c

JOIN public.book_service_scope_v1 s
    ON s.content_id = c.content_id
    AND s.service_status = 'ON'

JOIN public.book_service_group_v2 g
    ON g.content_id = c.content_id

JOIN content representative
    ON representative.content_id =
       g.representative_content_id
    AND representative.media = 'book'

JOIN public.book_service_group_v2 rg
    ON rg.content_id = g.representative_content_id
    AND rg.representative_content_id =
        g.representative_content_id
    AND rg.is_visible IS TRUE

JOIN public.book_service_scope_v1 rs
    ON rs.content_id = g.representative_content_id
    AND rs.service_status = 'ON'

WHERE c.media = 'book';

CREATE UNIQUE INDEX ON work_map (content_id);
CREATE INDEX ON work_map (work_id);


-- 대표 작품 유효성 검사

DO $$
BEGIN

    IF EXISTS (

        SELECT 1

        FROM work_map m

        LEFT JOIN work_map r
            ON r.content_id = m.work_id
            AND r.work_id = m.work_id

        WHERE r.content_id IS NULL

    ) THEN

        RAISE EXCEPTION
            'Invalid representative mapping';

    END IF;

END
$$;


-- 대표 작품 단위 DF 계산
-- 여러 판본이 같은 개념을 보유해도 1회만 집계

CREATE TEMP TABLE work_membership AS

SELECT DISTINCT
    w.work_id,
    w.media,
    m.concept_id

FROM membership m

JOIN work_map w
    ON w.content_id = m.content_id;

CREATE UNIQUE INDEX ON work_membership
    (work_id, concept_id);

CREATE INDEX ON work_membership
    (media, concept_id);


CREATE TEMP TABLE work_population AS

SELECT
    media,
    COUNT(DISTINCT work_id) AS n

FROM work_membership

GROUP BY media;

CREATE UNIQUE INDEX ON work_population (media);


CREATE TEMP TABLE stratified_pool AS

WITH topic_members AS MATERIALIZED (

    SELECT DISTINCT
        c.content_id,
        c.media,
        e.target_key AS topic_key

    FROM content c

    JOIN edge e
        ON e.source_key = c.content_key

    WHERE e.edge_group = 'CONTENT_TOPIC'
      AND e.general_semantic_eligible
      AND e.graph_export_eligible
),

topic_counts AS (

    SELECT
        content_id,
        COUNT(*) AS topic_count
    FROM topic_members
    GROUP BY content_id
),

cross_topic_sources AS (

    SELECT DISTINCT
        a.content_id

    FROM topic_members a

    JOIN edge e
        ON e.source_key = a.topic_key

    JOIN topic_members b
        ON b.topic_key = e.target_key

    WHERE e.edge_group = 'TOPIC_RELATION'
      AND e.topic_candidate_eligible
      AND e.graph_export_eligible
      AND e.direction_mode = 'DIRECTED'
      AND e.candidate_tier IN (
          'PRIMARY', 'EXPANSION'
      )
      AND e.score IS NOT NULL
      AND a.media <> b.media
      AND a.content_id <> b.content_id
),

keyword_counts AS (

    SELECT
        content_id,
        COUNT(*) AS keyword_count
    FROM membership
    GROUP BY content_id
)

SELECT
    c.*,

    k.keyword_count,

    COALESCE(t.topic_count, 0)
        AS topic_count,

    (COALESCE(t.topic_count, 0) > 0)
        AS has_topic,

    (x.content_id IS NOT NULL)
        AS has_cross_topic_path,

    CASE
        WHEN c.media = 'movie'
         AND c.title = '기생충'
         AND c.release_year = 2019
            THEN 0

        WHEN c.media = 'movie'
         AND c.title IN (
             '남한산성', '고지전',
             '택시운전사', '버닝'
         )
            THEN 1

        WHEN c.media = 'tv'
         AND c.title IN (
             '비밀의 숲',
             '오징어 게임',
             '미생',
             '나의 아저씨'
         )
            THEN 1

        WHEN c.media = 'book'
         AND c.title IN (
             '채식주의자',
             '82년생 김지영',
             '동물농장',
             '1984'
         )
            THEN 1

        ELSE 2
    END AS named_priority,

    MD5(
        'stratified-cohort-v1:'
        || c.content_id::text
    ) AS stable_hash

FROM content c

JOIN work_map wm
    ON wm.content_id = c.content_id
    AND wm.work_id = c.content_id

JOIN keyword_counts k
    ON k.content_id = c.content_id

LEFT JOIN topic_counts t
    ON t.content_id = c.content_id

LEFT JOIN cross_topic_sources x
    ON x.content_id = c.content_id;


-- 동일 제목의 복수 작품이 표본을 과도하게
-- 차지하지 않도록 제목 단위 대표 선택

CREATE TEMP TABLE eval_seeds AS

WITH title_ranked AS (

    SELECT
        p.*,

        ROW_NUMBER() OVER (
            PARTITION BY media, has_topic, title
            ORDER BY
                named_priority,
                has_cross_topic_path DESC,
                stable_hash,
                content_id
        ) AS title_rank

    FROM stratified_pool p
),

long_tail_ranked AS (

    SELECT
        p.*,

        ROW_NUMBER() OVER (
            PARTITION BY
                media,
                has_topic,
                (keyword_count <= 4)

            ORDER BY
                stable_hash,
                content_id
        ) AS tail_rank

    FROM title_ranked p
    WHERE title_rank = 1
),

stratum_ranked AS (

    SELECT
        p.*,

        ROW_NUMBER() OVER (
            PARTITION BY media, has_topic

            ORDER BY

                -- 주요 작품 우선
                named_priority,

                -- 각 층의 긴 꼬리 작품 일부 포함
                CASE
                    WHEN keyword_count <= 4
                     AND tail_rank = 1
                        THEN 0
                    ELSE 1
                END,

                -- 토픽 보유 그룹에서는
                -- 실제 토픽 경로가 있는 작품 우선
                has_cross_topic_path DESC,

                stable_hash,
                content_id

        ) AS stratum_rank

    FROM long_tail_ranked p
),

media_ranked AS (

    SELECT
        p.*,

        ROW_NUMBER() OVER (

            PARTITION BY media

            ORDER BY

                CASE
                    WHEN stratum_rank <= 5
                        THEN 0
                    ELSE 1
                END,

                stratum_rank,
                has_topic DESC,
                content_id

        ) AS media_rank

    FROM stratum_ranked p
)

SELECT
    content_key,
    content_id,
    media,
    title,
    original_title,
    release_year,
    has_cross_topic_path

FROM media_ranked

WHERE media_rank <= 10;


-- 매체별 10개 확보 검증

DO $cohort$
BEGIN

    IF EXISTS (

        SELECT m.media

        FROM (
            VALUES ('movie'), ('tv'), ('book')
        ) m(media)

        LEFT JOIN eval_seeds s
            ON s.media = m.media

        GROUP BY m.media

        HAVING COUNT(s.content_id) <> 10

    ) THEN

        RAISE EXCEPTION
            'Stratified cohort media count mismatch';

    END IF;

END
$cohort$;


DO $$
BEGIN
    IF (SELECT COUNT(*) FROM eval_seeds) <> 30 THEN
        RAISE EXCEPTION 'Missing fixed evaluation seeds';
    END IF;
END
$$;

CREATE UNIQUE INDEX ON eval_seeds (content_id);


-- 실험 파라미터

CREATE TEMP TABLE ranking_config AS
SELECT
    0.01::double precision AS hub_ratio,
    60::integer AS rrf_k,
    100::integer AS lane_limit;


-- 기존 랭킹 재현용 전체 매체 DF/IDF
-- 기존 방식과 동일하게 전체 content 수를 분모로 사용

CREATE TEMP TABLE global_idf AS
WITH population AS (
    SELECT COUNT(*) AS n
    FROM content
)
SELECT
    m.concept_id,

    COUNT(*) AS freq,

    LN(
        (p.n + 1.0)
        / (COUNT(*) + 1.0)
    )::double precision AS idf

FROM membership m
CROSS JOIN population p

GROUP BY m.concept_id, p.n;

CREATE UNIQUE INDEX ON global_idf (concept_id);


-- V1.1용 매체별 정규화 IDF


CREATE TEMP TABLE media_idf AS

WITH df AS (

    SELECT
        concept_id,
        media,
        COUNT(*) AS df

    FROM work_membership

    GROUP BY concept_id, media
)

SELECT

    d.concept_id,
    d.media,
    p.n,
    d.df,

    LN(
        (p.n + 1.0)
        / (d.df + 1.0)
    )::double precision AS idf,

    (
        LN(
            (p.n + 1.0)
            / (d.df + 1.0)
        )
        / LN(p.n + 1.0)
    )::double precision AS normalized_idf,

    d.df::double precision / p.n
        AS df_ratio

FROM df d
JOIN work_population p USING (media);

CREATE UNIQUE INDEX ON media_idf
    (concept_id, media);


-- 검증된 의미 확장 관계만 사용
-- UNDIRECTED 관계만 역방향 허용

CREATE TEMP TABLE semantic_links AS

WITH allowed AS (
    SELECT
        a.concept_id AS src,
        b.concept_id AS dst,
        e.score AS weight,
        e.direction_mode

    FROM edge e

    JOIN concept a
        ON a.concept_key = e.source_key

    JOIN concept b
        ON b.concept_key = e.target_key

    WHERE e.edge_group = 'CONCEPT_RELATION'
      AND e.semantic_expansion_eligible
      AND e.general_semantic_eligible

      AND a.search_role = 'TOPIC'
      AND b.search_role = 'TOPIC'

      AND a.access_action IS NULL
      AND b.access_action IS NULL

      AND e.score IS NOT NULL
      AND e.score > 0
),

directions AS (
    SELECT src, dst, weight
    FROM allowed

    UNION ALL

    SELECT dst, src, weight
    FROM allowed
    WHERE direction_mode = 'UNDIRECTED'
)

SELECT
    src,
    dst,
    MAX(weight) AS weight
FROM directions
WHERE src <> dst
GROUP BY src, dst;

CREATE UNIQUE INDEX ON semantic_links (src, dst);


-- 출발 작품의 대표 개념

CREATE TEMP TABLE seed_concepts AS
SELECT
    s.content_id AS seed_id,
    s.media AS source_media,
    m.concept_id AS src

FROM eval_seeds s
JOIN membership m
    ON m.content_id = s.content_id;

CREATE UNIQUE INDEX ON seed_concepts
    (seed_id, src);


-- 직접 공유 + 의미 확장 1-hop

CREATE TEMP TABLE ranking_routes AS

SELECT
    seed_id,
    source_media,
    src,
    src AS dst,
    'EXACT'::text AS mode,
    1.0::double precision AS weight

FROM seed_concepts

UNION ALL

SELECT
    s.seed_id,
    s.source_media,
    s.src,
    l.dst,
    'SEMANTIC'::text,
    l.weight

FROM seed_concepts s
JOIN semantic_links l
    ON l.src = s.src;

CREATE INDEX ON ranking_routes (dst);


-- 공통 경로 특징
-- 기존 V1 계산과 새로운 V1.1 계산에 동일 경로 사용

CREATE TEMP TABLE ranking_paths AS

SELECT
    r.seed_id,
    r.source_media,
    r.mode,

    m.content_id,
    m.media AS content_type,

    r.src,
    r.dst,
    r.weight,

    a.label AS src_label,
    b.label AS dst_label,

    -- 기존 V1용 통합 DF

    gs.freq AS src_df,
    gt.freq AS dst_df,

    gs.idf AS src_idf,
    gt.idf AS dst_idf,

    gt.idf * r.weight AS base_score,

    SQRT(gs.idf * gt.idf)
        * r.weight AS both_idf_score,

    -- V1.1용 매체별 DF/IDF

    ms.df AS source_media_df,
    mt.df AS target_media_df,

    ms.normalized_idf AS source_normalized_idf,
    mt.normalized_idf AS target_normalized_idf,

    LEAST(
        ms.normalized_idf,
        mt.normalized_idf
    ) * r.weight AS v11_score,

    (
        ms.df_ratio >= cfg.hub_ratio
        OR mt.df_ratio >= cfg.hub_ratio
    ) AS is_hub,

    CASE
        WHEN r.mode = 'EXACT'
        THEN a.label
        ELSE a.label || ' → ' || b.label
    END AS evidence

FROM ranking_routes r

JOIN membership m
    ON m.concept_id = r.dst

JOIN work_map wm
    ON wm.content_id = m.content_id

JOIN concept a
    ON a.concept_id = r.src

JOIN concept b
    ON b.concept_id = r.dst

JOIN global_idf gs
    ON gs.concept_id = r.src

JOIN global_idf gt
    ON gt.concept_id = r.dst

JOIN media_idf ms
    ON ms.concept_id = r.src
    AND ms.media = r.source_media

JOIN media_idf mt
    ON mt.concept_id = r.dst
    AND mt.media = m.media

CROSS JOIN ranking_config cfg

WHERE r.seed_id <> wm.work_id
  AND ms.df > 0
  AND mt.df > 0;


CREATE INDEX ON ranking_paths
    (seed_id, content_id, src, dst, mode);

ANALYZE ranking_paths;

