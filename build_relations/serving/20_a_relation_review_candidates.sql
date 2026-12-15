\pset pager off
\timing off

BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;

SET LOCAL statement_timeout = '300s';

-- 1. 시작 작품 개념

WITH seeds AS MATERIALIZED (
    SELECT DISTINCT
        content_id AS seed_id,
        target_key AS src,
        concept_label AS src_label
    FROM serving_v1.content_concept
    WHERE traversal_eligible IS TRUE
      AND content_id IN (
        51565, 57586, 48332, 63765,
        52854, 66544, 52740, 54003,
        57598, 54147, 59886, 48835,
        45785, 52512, 53439, 52562,
        50332, 45201, 45895, 55451
      )
),

-- 2. 양방향 개념 관계

links AS MATERIALIZED (
    SELECT source_key, target_key, weight
    FROM serving_v1.concept_relation
    WHERE traversal_eligible IS TRUE

    UNION

    SELECT target_key, source_key, weight
    FROM serving_v1.concept_relation
    WHERE traversal_eligible IS TRUE
),

-- 3. 동일 개념 및 의미 확장 경로

routes AS MATERIALIZED (
    SELECT
        seed_id,
        'EXACT' AS mode,
        src,
        src AS dst,
        src_label,
        1.0::double precision AS weight
    FROM seeds

    UNION ALL

    SELECT
        s.seed_id,
        'SEMANTIC',
        s.src,
        l.target_key,
        s.src_label,
        l.weight::double precision
    FROM seeds s
    JOIN links l
        ON l.source_key = s.src
),

-- 4. 필요한 개념만 조회

target_keys AS (
    SELECT DISTINCT dst
    FROM routes
),

memberships AS MATERIALIZED (
    SELECT DISTINCT
        cc.content_id,
        cc.target_key,
        cc.concept_label
    FROM serving_v1.content_concept cc
    JOIN target_keys k
        ON k.dst = cc.target_key
    WHERE cc.traversal_eligible IS TRUE
),

-- 5. DF 및 IDF 계산

df AS MATERIALIZED (
    SELECT
        target_key,
        count(DISTINCT content_id) AS freq
    FROM memberships
    GROUP BY target_key
),

corpus AS (
    SELECT count(*) AS n
    FROM serving_v1.content
),

idf AS MATERIALIZED (
    SELECT
        df.target_key,
        df.freq,
        ln(
            (corpus.n + 1.0)
            / (df.freq + 1.0)
        )::double precision AS idf
    FROM df
    CROSS JOIN corpus
),

-- 6. 경로별 특징 계산

scored AS MATERIALIZED (
    SELECT
        r.seed_id,
        r.mode,
        m.content_id,
        c.content_type,
        r.src,
        r.dst,

        si.freq AS src_df,
        di.freq AS dst_df,

        si.idf AS src_idf,
        di.idf AS dst_idf,

        r.weight,

        CASE
            WHEN r.mode = 'EXACT'
                THEN r.src_label
            ELSE concat(
                r.src_label,
                ' → ',
                m.concept_label
            )
        END AS evidence,

        di.idf * r.weight AS base_score,

        sqrt(si.idf * di.idf)
            * r.weight AS both_idf_score

    FROM routes r

    JOIN memberships m
        ON m.target_key = r.dst

    JOIN idf si
        ON si.target_key = r.src

    JOIN idf di
        ON di.target_key = r.dst

    JOIN serving_v1.content c
        ON c.content_id = m.content_id

    WHERE r.seed_id <> m.content_id
),

-- 7. E/F 공통 점수 계산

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
),

-- 15. 후보 0개인 그룹도 출력하기 위한 기준

expected_groups AS (
    SELECT
        s.content_id AS seed_id,
        s.title AS seed_title,
        e.experiment,
        t.content_type

    FROM serving_v1.content s

    CROSS JOIN (
        VALUES
            ('A_COMBINED'),
            ('V1_CANDIDATE')
    ) AS e(experiment)

    CROSS JOIN (
        VALUES
            ('movie'),
            ('tv'),
            ('book')
    ) AS t(content_type)

    WHERE s.content_id IN (
        51565, 57586, 48332, 63765,
        52854, 66544, 52740, 54003,
        57598, 54147, 59886, 48835,
        45785, 52512, 53439, 52562,
        50332, 45201, 45895, 55451
    )
)

-- 16. Ranking-v1 상위 결과에 기여한 의미 관계

, review_paths AS MATERIALIZED (

    SELECT
        LEAST(p.src, p.dst) AS concept_a,
        GREATEST(p.src, p.dst) AS concept_b,

        p.seed_id,
        p.content_id,
        p.content_type,
        p.evidence,
        p.path_score,
        r.rank

    FROM limited_paths p

    JOIN ranked r
        ON r.experiment = p.experiment
       AND r.seed_id = p.seed_id
       AND r.content_id = p.content_id
       AND r.content_type = p.content_type

    WHERE p.experiment = 'V1_CANDIDATE'
      AND p.mode = 'SEMANTIC'
      AND r.rank <= 5
      AND p.src <> p.dst
),

review_enriched AS MATERIALIZED (

    SELECT
        p.*,
        s.title AS seed_title,
        c.title AS target_title

    FROM review_paths p

    JOIN serving_v1.content s
        ON s.content_id = p.seed_id

    JOIN serving_v1.content c
        ON c.content_id = p.content_id
),

review_summary AS (

    SELECT
        concept_a,
        concept_b,

        array_agg(
            DISTINCT evidence
            ORDER BY evidence
        ) AS relations,

        count(DISTINCT seed_id) AS seed_count,

        count(
            DISTINCT (seed_id, content_id)
        ) AS work_pair_count,

        count(*) AS usage_count,

        round(
            max(path_score)::numeric, 4
        ) AS max_path_score,

        round(
            sum(path_score)::numeric, 4
        ) AS total_path_score,

        (
            array_agg(
                DISTINCT concat(
                    seed_title,
                    ' → ',
                    target_title
                )
                ORDER BY concat(
                    seed_title,
                    ' → ',
                    target_title
                )
            )
        )[1:5] AS examples

    FROM review_enriched

    GROUP BY
        concept_a,
        concept_b
)

SELECT jsonb_build_object(

    'review_no',
        row_number() OVER (
            ORDER BY
                seed_count DESC,
                work_pair_count DESC,
                total_path_score DESC,
                concept_a,
                concept_b
        ),

    'concept_a', concept_a,
    'concept_b', concept_b,
    'relations', relations,

    'seed_count', seed_count,
    'work_pair_count', work_pair_count,
    'usage_count', usage_count,

    'max_path_score', max_path_score,
    'total_path_score', total_path_score,

    'examples', examples
)

FROM review_summary

ORDER BY
    seed_count DESC,
    work_pair_count DESC,
    total_path_score DESC,
    concept_a,
    concept_b;

ROLLBACK;