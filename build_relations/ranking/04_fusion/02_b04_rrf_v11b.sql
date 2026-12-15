CREATE TEMP TABLE fused_ranked_b AS

WITH keyword_lane AS (

    SELECT k.*
    FROM v11b_keyword_ranked k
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

