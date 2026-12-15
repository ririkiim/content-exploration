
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


-- 토픽 결합 효과 검증용 별도 코호트
-- 고정 스냅샷에서 결정적으로 선정

CREATE TEMP TABLE topic_cohort_pool AS

WITH tm AS MATERIALIZED (

    SELECT DISTINCT
        c.content_id,
        c.media,
        e.target_key AS topic_key

    FROM edge e

    JOIN content c
        ON c.content_key = e.source_key

    WHERE e.edge_group = 'CONTENT_TOPIC'
      AND e.general_semantic_eligible
      AND e.graph_export_eligible
),

eligible_topics AS MATERIALIZED (

    SELECT DISTINCT
        a.content_id

    FROM tm a

    JOIN edge e
        ON e.source_key = a.topic_key

    JOIN tm b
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
)

SELECT c.*

FROM content c

JOIN eligible_topics t
    USING (content_id)

WHERE EXISTS (

    SELECT 1

    FROM membership m

    WHERE m.content_id = c.content_id
);


DO $$
DECLARE
    available bigint;
BEGIN
    SELECT COUNT(*)
    INTO available
    FROM topic_cohort_pool;

    IF available < 20 THEN

        RAISE EXCEPTION
            'Topic cohort requires 20 seeds; available=%',
            available;

    END IF;
END
$$;


CREATE TEMP TABLE eval_seeds AS

WITH ranked AS (

    SELECT
        c.*,

        ROW_NUMBER() OVER (

            PARTITION BY media

            ORDER BY

                -- 기생충(2019)이 조건에 맞으면 우선 포함

                CASE
                    WHEN media = 'movie'
                     AND title = '기생충'
                     AND release_year = 2019
                    THEN 0
                    ELSE 1
                END,

                MD5(
                    'ranking-topic-cohort-v1:'
                    || content_id::text
                ),

                content_id

        ) AS media_rank

    FROM topic_cohort_pool c
)

SELECT
    content_key,
    content_id,
    media,
    title,
    original_title,
    release_year

FROM ranked

-- 매체별 1위부터 번갈아 선정
-- 특정 매체의 부족분은 다른 매체로 보완

ORDER BY media_rank, media, content_id

LIMIT 20;


DO $$
BEGIN
    IF (SELECT COUNT(*) FROM eval_seeds) <> 20 THEN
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
SELECT
    concept_id,
    media,
    n,
    df,
    idf,

    idf / LN(n + 1.0) AS normalized_idf,

    df::double precision / n AS df_ratio

FROM concept_df;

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

WHERE r.seed_id <> m.content_id
  AND ms.df > 0
  AND mt.df > 0;


CREATE INDEX ON ranking_paths
    (seed_id, content_id, src, dst, mode);

ANALYZE ranking_paths;

