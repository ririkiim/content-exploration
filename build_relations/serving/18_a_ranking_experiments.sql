\pset pager off
\timing on

BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;

SET LOCAL statement_timeout = '300s';

-- 1. 시작 작품의 개념

WITH seeds AS MATERIALIZED (
    SELECT DISTINCT
        content_id AS seed_id,
        target_key AS src,
        concept_label AS src_label,
        topic_rank AS src_topic_rank
    FROM serving_v1.content_concept
    WHERE traversal_eligible IS TRUE
      AND content_id IN (79301, 44465, 86094)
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
        src_topic_rank,
        1.0::double precision AS weight
    FROM seeds

    UNION ALL

    SELECT
        s.seed_id,
        'SEMANTIC',
        s.src,
        l.target_key,
        s.src_label,
        s.src_topic_rank,
        l.weight::double precision
    FROM seeds s
    JOIN links l
        ON l.source_key = s.src
),

-- 4. 탐색에 필요한 개념만 조회

target_keys AS (
    SELECT DISTINCT dst
    FROM routes
),

memberships AS MATERIALIZED (
    SELECT DISTINCT
        cc.content_id,
        cc.target_key,
        cc.concept_label,
        cc.topic_rank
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

-- 6. 출발 및 도착 개념 IDF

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

-- 7. 각 경로의 공통 특징 계산

scored AS MATERIALIZED (
    SELECT
        r.seed_id,
        r.mode,
        m.content_id,
        r.src,
        r.dst,
        r.weight,

        r.src_topic_rank,
        m.topic_rank AS dst_topic_rank,

        si.freq AS src_df,
        di.freq AS dst_df,

        si.idf AS src_idf,
        di.idf AS dst_idf,

        CASE
            WHEN r.mode = 'EXACT'
            THEN r.src_label
            ELSE concat(
                r.src_label,
                ' → ',
                m.concept_label
            )
        END AS evidence,

        di.idf * r.weight AS base_score

    FROM routes r

    JOIN memberships m
        ON m.target_key = r.dst

    JOIN idf si
        ON si.target_key = r.src

    JOIN idf di
        ON di.target_key = r.dst

    WHERE r.seed_id <> m.content_id
),

-- 8. 실험별 경로 점수 계산
-- 각 실험은 A 기준으로 독립 적용

experiment_paths AS MATERIALIZED (
    SELECT
        v.experiment,
        s.seed_id,
        v.result_mode AS mode,
        s.mode AS original_mode,
        s.content_id,
        s.src,
        s.dst,
        s.src_df,
        s.dst_df,
        s.src_topic_rank,
        s.dst_topic_rank,
        s.evidence,
        v.path_score

    FROM scored s

    CROSS JOIN LATERAL (
        VALUES

        -- A: 기존 방식
        (
            'A_BASELINE',
            s.mode,
            s.base_score,
            true
        ),

        -- D1: 출발 및 도착 IDF 기하평균
        (
            'D1_BOTH_IDF',
            s.mode,
            sqrt(s.src_idf * s.dst_idf)
                * s.weight,
            true
        ),

        -- D2: 출발 개념 DF 제한
        (
            'D2_SRC_DF50',
            s.mode,
            s.base_score,
            s.src_df <= 50
        ),

        -- D3: 이후 중복 경로 점수 감소
        (
            'D3_DECAY',
            s.mode,
            s.base_score,
            true
        ),

        -- D5: 도서 키워드 상위 5개
        -- 영화와 드라마의 NULL 순위는 유지
        (
            'D5_BOOK_TOP5',
            s.mode,
            s.base_score,
            (
                s.src_topic_rank IS NULL
                OR s.src_topic_rank <= 5
            )
            AND
            (
                s.dst_topic_rank IS NULL
                OR s.dst_topic_rank <= 5
            )
        ),

        -- D4 통합 기준
        (
            'D4_COMBINED_BASE',
            'COMBINED',
            s.base_score,
            true
        ),

        -- D4 의미 확장 50% 반영
        (
            'D4_SEM_HALF',
            'COMBINED',
            CASE
                WHEN s.mode = 'SEMANTIC'
                THEN s.base_score * 0.5
                ELSE s.base_score
            END,
            true
        )

    ) AS v(
        experiment,
        result_mode,
        path_score,
        keep_path
    )

    WHERE v.keep_path IS TRUE
),

-- 9. 실험별 도착 개념 중복 제거
-- COMBINED에서도 동일 도착 개념은 한 번만 반영

dedup_dst AS MATERIALIZED (
    SELECT DISTINCT ON (
        experiment,
        seed_id,
        mode,
        content_id,
        dst
    )
        *

    FROM experiment_paths

    ORDER BY
        experiment,
        seed_id,
        mode,
        content_id,
        dst,
        path_score DESC NULLS LAST,
        original_mode,
        src,
        evidence
),

-- 10. 동일 출발 개념 내 경로 순위

source_ranked AS (
    SELECT
        *,
        row_number() OVER (
            PARTITION BY
                experiment,
                seed_id,
                mode,
                content_id,
                src
            ORDER BY
                path_score DESC NULLS LAST,
                dst,
                evidence
        ) AS src_path_rank

    FROM dedup_dst
),

-- 11. D3 점수 감소

adjusted AS (
    SELECT
        *,
        CASE
            WHEN experiment = 'D3_DECAY'
            THEN path_score * power(
                0.5::double precision,
                (src_path_rank - 1)::double precision
            )
            ELSE path_score
        END AS final_path_score

    FROM source_ranked
),

-- 12. 작품별 경로 및 점수 집계

aggregated AS MATERIALIZED (
    SELECT
        experiment,
        seed_id,
        mode,
        content_id,

        count(DISTINCT src) AS src_count,
        count(DISTINCT dst) AS dst_count,

        count(*) FILTER (
            WHERE original_mode = 'EXACT'
        ) AS exact_paths,

        count(*) FILTER (
            WHERE original_mode = 'SEMANTIC'
        ) AS semantic_paths,

        sum(final_path_score) AS score,

        (
            array_agg(
                evidence
                ORDER BY
                    final_path_score DESC NULLS LAST,
                    evidence
            )
        )[1:3] AS reasons

    FROM adjusted

    GROUP BY
        experiment,
        seed_id,
        mode,
        content_id
),

-- 13. 콘텐츠 유형별 순위

ranked AS (
    SELECT
        a.*,
        s.title AS seed_title,
        c.title,
        c.content_type,

        row_number() OVER (
            PARTITION BY
                a.experiment,
                a.seed_id,
                a.mode,
                c.content_type
            ORDER BY
                a.score DESC NULLS LAST,
                a.content_id
        ) AS rank

    FROM aggregated a

    JOIN serving_v1.content c
        ON c.content_id = a.content_id

    JOIN serving_v1.content s
        ON s.content_id = a.seed_id
)

-- 14. 최종 비교 결과

SELECT
    seed_title,
    mode,
    content_type,
    experiment,
    rank,
    content_id,
    title,
    src_count,
    dst_count,
    exact_paths,
    semantic_paths,
    round(score::numeric, 2) AS score,
    array_to_string(reasons, ' | ') AS evidence

FROM ranked

WHERE rank <= 3

ORDER BY
    seed_title,
    mode,
    content_type,
    experiment,
    rank;

ROLLBACK;