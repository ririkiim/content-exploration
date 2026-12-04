CREATE TEMP TABLE v11b_keyword_ranked AS

WITH aggregated AS (

    SELECT
        seed_id,
        content_id,
        content_type,

        COUNT(DISTINCT src) AS src_count,
        COUNT(DISTINCT dst) AS dst_count,

        COUNT(*) FILTER (
            WHERE mode = 'EXACT'
        ) AS exact_paths,

        COUNT(*) FILTER (
            WHERE mode = 'SEMANTIC'
        ) AS semantic_paths,

        COUNT(*) AS contribution_count,

        COUNT(*) FILTER (
            WHERE is_hub
        ) AS hub_contributions,

        (
            COUNT(*) = 1
            AND BOOL_OR(is_hub)
        ) AS hub_only,

        MAX(weight) AS max_relation_weight,

        SUM(v11_score) AS score,

        (
            ARRAY_AGG(
                CONCAT(
                    evidence,
                    ' [w=', ROUND(weight::numeric, 3),
                    '; IDF=',
                    ROUND(v11_score::numeric, 4),
                    '; srcDF=', source_media_df,
                    '; dstDF=', target_media_df,
                    ']'
                )
                ORDER BY v11_score DESC, src, dst
            )
        )[1:5] AS reasons

    FROM v11_contributions

    GROUP BY
        seed_id, content_id, content_type
),

filtered AS (

    SELECT *
    FROM aggregated

    -- 허브 하나만 공유하는 경우 제외
    -- 희귀한 단일 개념은 제거하지 않음

    WHERE NOT hub_only

      -- 0.85 미만 의미 관계 하나만으로는
      -- 독립적인 추천 후보를 생성하지 않음

      AND NOT (
          contribution_count = 1
          AND max_relation_weight < 0.85
      )
)

SELECT
    f.*,

    COUNT(*) OVER (
        PARTITION BY seed_id, content_type
    ) AS candidate_count,

    ROW_NUMBER() OVER (
        PARTITION BY seed_id, content_type
        ORDER BY score DESC, content_id
    ) AS rank

FROM filtered f;

CREATE INDEX ON v11b_keyword_ranked
    (seed_id, content_type, rank);

