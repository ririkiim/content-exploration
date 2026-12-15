
CREATE TEMP TABLE baseline_ranked AS

WITH scored AS MATERIALIZED (
    SELECT *
    FROM ranking_paths
),

policy_scores AS MATERIALIZED (
    SELECT
        s.*,

        both_idf_score
        *
        CASE
            WHEN mode = 'SEMANTIC'
             AND content_type IN ('movie', 'tv')
            THEN 0.5
            ELSE 1.0
        END AS policy_score,

        (
            mode = 'EXACT'
            OR src_df <= 50
        ) AS policy_keep

    FROM scored s
),

-- 8. A/E/F 실험별 경로

experiment_paths AS MATERIALIZED (
    SELECT
        v.experiment,
        s.seed_id,
        s.content_id,
        s.content_type,
        s.mode,
        s.src,
        s.dst,
        s.src_df,
        s.dst_df,
        s.evidence,
        v.path_score

    FROM policy_scores s

    CROSS JOIN LATERAL (
        VALUES

        (
            'A_COMBINED',
            s.base_score,
            true
        ),

        (
            'E_COMBINED',
            s.policy_score,
            s.policy_keep
        ),

        (
            'V1_CANDIDATE',
            s.policy_score,
            s.policy_keep
        )

    ) AS v(
        experiment,
        path_score,
        keep_path
    )

    WHERE v.keep_path IS TRUE
    AND v.experiment IN (
        'A_COMBINED',
        'V1_CANDIDATE'
    )
),

-- 9. 도착 개념 중복 제거

dedup_dst AS MATERIALIZED (
    SELECT DISTINCT ON (
        experiment,
        seed_id,
        content_id,
        dst
    )
        *

    FROM experiment_paths

    ORDER BY
        experiment,
        seed_id,
        content_id,
        dst,
        path_score DESC NULLS LAST,

        CASE
            WHEN mode = 'EXACT' THEN 0
            ELSE 1
        END,

        src,
        evidence
),

-- 10. 동일 출발 개념별 경로 순위

source_ranked AS MATERIALIZED (
    SELECT
        *,

        row_number() OVER (
            PARTITION BY
                experiment,
                seed_id,
                content_id,
                src
            ORDER BY
                path_score DESC NULLS LAST,

                CASE
                    WHEN mode = 'EXACT' THEN 0
                    ELSE 1
                END,

                dst,
                evidence
        ) AS src_path_rank

    FROM dedup_dst
),

-- 11. F 도서 대상 경로 최대 2개 제한
-- EXACT + SEMANTIC 합쳐서 최대 2개

limited_paths AS MATERIALIZED (
    SELECT *
    FROM source_ranked

    WHERE NOT (
        experiment = 'V1_CANDIDATE'
        AND content_type = 'book'
        AND src_path_rank > 2
    )
),

-- 12. 작품별 점수 집계

aggregated AS MATERIALIZED (
    SELECT
        experiment,
        seed_id,
        content_id,
        content_type,

        count(DISTINCT src) AS src_count,
        count(DISTINCT dst) AS dst_count,

        count(DISTINCT src) FILTER (
            WHERE mode = 'EXACT'
        ) AS exact_concept_count,

        -- DF 50 이하인 정확 일치 개념 수

        count(DISTINCT src) FILTER (
            WHERE mode = 'EXACT'
              AND src_df <= 50
        ) AS qualified_exact_count,

        count(*) FILTER (
            WHERE mode = 'EXACT'
        ) AS exact_paths,

        count(*) FILTER (
            WHERE mode = 'SEMANTIC'
        ) AS semantic_paths,

        sum(path_score) AS score,

        (
            array_agg(
                concat(
                    evidence,
                    ' [',
                    round(path_score::numeric, 2),
                    '; DF=',
                    src_df,
                    ']'
                )
                ORDER BY
                    path_score DESC NULLS LAST,
                    evidence
            )
        )[1:5] AS reasons

    FROM limited_paths

    GROUP BY
        experiment,
        seed_id,
        content_id,
        content_type
),

-- 13. 정확 일치 단독 후보 필터

filtered AS MATERIALIZED (
    SELECT *
    FROM aggregated

    WHERE NOT (

        -- E: 기존 정책 유지

        (
            experiment = 'E_COMBINED'
            AND content_type = 'book'
            AND semantic_paths = 0
            AND exact_concept_count < 2
        )

        OR

        -- V1: 모든 대상 매체에 최소 2개 적용
        -- DF와 무관하게 정확 일치 개념 인정

        (
            experiment = 'V1_CANDIDATE'
            AND semantic_paths = 0
            AND exact_concept_count < 2
        )

    )
),

-- 14. 콘텐츠 유형별 순위 계산

ranked AS (
    SELECT
        f.*,

        count(*) OVER (
            PARTITION BY
                f.experiment,
                f.seed_id,
                f.content_type
        ) AS candidate_count,

        row_number() OVER (
            PARTITION BY
                f.experiment,
                f.seed_id,
                f.content_type
            ORDER BY
                f.score DESC NULLS LAST,
                f.content_id
        ) AS rank

    FROM filtered f
)
,

path_metrics AS (
    SELECT
        l.experiment,
        l.seed_id,
        l.content_id,

        COUNT(*) AS contribution_count,

        BOOL_OR(p.is_hub) AS has_hub,

        COUNT(*) FILTER (
            WHERE p.is_hub
        ) AS hub_contributions

    FROM limited_paths l

    JOIN ranking_paths p
      ON p.seed_id = l.seed_id
     AND p.content_id = l.content_id
     AND p.src = l.src
     AND p.dst = l.dst
     AND p.mode = l.mode

    GROUP BY
        l.experiment,
        l.seed_id,
        l.content_id
)

SELECT
    r.*,

    m.contribution_count,

    (
        m.contribution_count = 1
        AND m.has_hub
    ) AS hub_only,

    m.hub_contributions

FROM ranked r

JOIN path_metrics m
    USING (experiment, seed_id, content_id);

CREATE INDEX ON baseline_ranked
    (experiment, seed_id, content_type, rank);
