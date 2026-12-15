\pset pager off
\timing on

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
          79301,
          44465,
          86094,
          80245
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

-- 3. 탐색 경로 생성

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

-- 5. 개념별 등장 작품 수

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

-- 6. 공통 경로 점수 계산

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

-- 7. 실험별 점수 및 유지 조건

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

    FROM scored s

    CROSS JOIN LATERAL (
        VALUES

        -- A: 기존 통합 기준
        (
            'A_COMBINED',
            s.base_score,
            true
        ),

        -- D2: 의미 확장 출발 개념만 제한
        (
            'D2_FIXED',
            s.base_score,
            (
                s.mode = 'EXACT'
                OR s.src_df <= 50
            )
        ),

        -- E: 통합 정책
        (
            'E_COMBINED',

            s.both_idf_score
            *
            CASE
                WHEN s.mode = 'SEMANTIC'
                 AND s.content_type IN ('movie', 'tv')
                THEN 0.5
                ELSE 1.0
            END,

            (
                s.mode = 'EXACT'
                OR s.src_df <= 50
            )
        )

    ) AS v(
        experiment,
        path_score,
        keep_path
    )

    WHERE v.keep_path IS TRUE
),

-- 8. 도착 개념별 중복 제거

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

        -- 점수가 같으면 정확 일치 우선
        CASE
            WHEN mode = 'EXACT' THEN 0
            ELSE 1
        END,

        src,
        evidence
),

-- 9. 작품별 점수 집계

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
                    ']'
                )
                ORDER BY
                    path_score DESC NULLS LAST,
                    evidence
            )
        )[1:5] AS reasons

    FROM dedup_dst

    GROUP BY
        experiment,
        seed_id,
        content_id,
        content_type
),

-- 10. E 정책의 도서 대상 필터
-- 실제 점수에 반영된 경로가 정확 일치뿐이면
-- 서로 다른 정확 일치 개념 최소 2개 요구

filtered AS MATERIALIZED (
    SELECT *
    FROM aggregated

    WHERE NOT (
        experiment = 'E_COMBINED'
        AND content_type = 'book'
        AND semantic_paths = 0
        AND exact_concept_count < 2
    )
),

-- 11. 콘텐츠 유형별 랭킹

ranked AS (
    SELECT
        f.*,
        s.title AS seed_title,
        c.title,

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

    JOIN serving_v1.content c
        ON c.content_id = f.content_id

    JOIN serving_v1.content s
        ON s.content_id = f.seed_id
)

-- 12. 비교 결과

SELECT
    seed_title,
    content_type,
    experiment,
    candidate_count,
    rank,
    content_id,
    title,
    src_count,
    dst_count,
    exact_paths,
    semantic_paths,

    round(score::numeric, 2) AS score,

    array_to_string(
        reasons,
        ' | '
    ) AS evidence

FROM ranked

WHERE rank <= 5

ORDER BY
    seed_title,
    content_type,
    experiment,
    rank;

ROLLBACK;