
-- 작품 → 토픽 멤버십

CREATE TEMP TABLE topic_membership AS

SELECT DISTINCT
    c.content_id,
    c.media,
    e.target_key AS topic_key

FROM edge e

JOIN content c
    ON c.content_key = e.source_key

WHERE e.edge_group = 'CONTENT_TOPIC'
  AND e.general_semantic_eligible
  AND e.graph_export_eligible;

CREATE UNIQUE INDEX ON topic_membership
    (content_id, topic_key);

CREATE INDEX ON topic_membership
    (topic_key, content_id);


-- B04 방향성을 보존
-- 허용된 PRIMARY / EXPANSION 관계만 사용

CREATE TEMP TABLE topic_paths AS

SELECT
    s.content_id AS seed_id,
    t.content_id,
    t.media AS content_type,

    a.topic_key AS src_topic,
    t.topic_key AS dst_topic,

    e.score AS topic_score,

    e.candidate_tier,

    sn.display_label AS src_label,
    tn.display_label AS dst_label

FROM eval_seeds s

JOIN topic_membership a
    ON a.content_id = s.content_id

JOIN edge e
    ON e.source_key = a.topic_key
    AND e.edge_group = 'TOPIC_RELATION'
    AND e.topic_candidate_eligible
    AND e.graph_export_eligible
    AND e.direction_mode = 'DIRECTED'
    AND e.candidate_tier IN ('PRIMARY', 'EXPANSION')

JOIN topic_membership t
    ON t.topic_key = e.target_key

JOIN node sn
    ON sn.node_key = a.topic_key

JOIN node tn
    ON tn.node_key = t.topic_key

WHERE s.content_id <> t.content_id
  AND e.score IS NOT NULL;


-- B04 레인 초기 점수:
-- 가장 강한 토픽 경로를 대표 근거로 활용

CREATE TEMP TABLE topic_ranked AS

WITH aggregated AS (

    SELECT
        seed_id,
        content_id,
        content_type,

        MAX(topic_score) AS score,

        COUNT(DISTINCT src_topic)
            AS source_topic_count,

        COUNT(DISTINCT dst_topic)
            AS target_topic_count,

        (
            ARRAY_AGG(
                CONCAT(
                    src_label,
                    ' → ',
                    dst_label,
                    ' [',
                    candidate_tier,
                    '; ',
                    ROUND(topic_score::numeric, 4),
                    ']'
                )
                ORDER BY
                    topic_score DESC,
                    src_topic,
                    dst_topic
            )
        )[1:3] AS topic_reasons

    FROM topic_paths

    GROUP BY
        seed_id, content_id, content_type
)

SELECT
    a.*,

    COUNT(*) OVER (
        PARTITION BY seed_id, content_type
    ) AS candidate_count,

    ROW_NUMBER() OVER (
        PARTITION BY seed_id, content_type
        ORDER BY
            score DESC,
            source_topic_count DESC,
            target_topic_count DESC,
            content_id
    ) AS rank

FROM aggregated a;

CREATE INDEX ON topic_ranked
    (seed_id, content_type, rank);


-- 매체별 Reciprocal Rank Fusion

CREATE TEMP TABLE fused_ranked AS

WITH keyword_lane AS (

    SELECT k.*
    FROM v11_keyword_ranked k
    CROSS JOIN ranking_config cfg
    WHERE k.rank <= cfg.lane_limit
),

topic_lane AS (

    SELECT t.*
    FROM topic_ranked t
    CROSS JOIN ranking_config cfg
    WHERE t.rank <= cfg.lane_limit
),

combined AS (

    SELECT
        COALESCE(k.seed_id, t.seed_id)
            AS seed_id,

        COALESCE(k.content_id, t.content_id)
            AS content_id,

        COALESCE(k.content_type, t.content_type)
            AS content_type,

        k.rank AS keyword_rank,
        t.rank AS topic_rank,

        k.score AS keyword_score,
        t.score AS topic_score,

        COALESCE(k.src_count, 0) AS src_count,
        COALESCE(k.dst_count, 0) AS dst_count,

        COALESCE(k.exact_paths, 0) AS exact_paths,
        COALESCE(k.semantic_paths, 0) AS semantic_paths,

        COALESCE(k.contribution_count, 0)
            AS contribution_count,

        COALESCE(k.hub_contributions, 0)
            AS hub_contributions,

        (
            COALESCE(k.hub_only, false)
            AND t.rank IS NULL
        ) AS hub_only,

        k.reasons,
        t.topic_reasons,

        COALESCE(
            1.0 / (cfg.rrf_k + k.rank),
            0.0
        )
        +
        COALESCE(
            1.0 / (cfg.rrf_k + t.rank),
            0.0
        ) AS score

    FROM keyword_lane k

    FULL JOIN topic_lane t
        USING (seed_id, content_id, content_type)

    CROSS JOIN ranking_config cfg
)

SELECT
    c.*,

    COUNT(*) OVER (
        PARTITION BY seed_id, content_type
    ) AS candidate_count,

    ROW_NUMBER() OVER (
        PARTITION BY seed_id, content_type
        ORDER BY
            score DESC,
            content_id
    ) AS rank

FROM combined c;

