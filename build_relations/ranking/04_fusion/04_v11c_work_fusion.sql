
-- 키워드 후보는 판본 중 최고 점수 사용

CREATE TEMP TABLE keyword_work_ranked AS

WITH combined AS (

    SELECT
        'V11B_KEYWORD'::text AS experiment,
        b.*
    FROM v11b_keyword_ranked b

    UNION ALL

    SELECT
        'V11C_KEYWORD'::text AS experiment,
        c.*
    FROM v11c_keyword_ranked c
),

mapped AS (

    SELECT
        k.*,
        w.work_id

    FROM combined k

    JOIN work_map w
        ON w.content_id = k.content_id

    WHERE k.seed_id <> w.work_id
),

dedup AS (

    SELECT DISTINCT ON (
        experiment, seed_id, work_id
    )
        *

    FROM mapped

    ORDER BY
        experiment,
        seed_id,
        work_id,
        score DESC,
        contribution_count DESC,
        content_id
)

SELECT
    experiment,
    seed_id,
    work_id AS content_id,
    content_id AS evidence_content_id,
    content_type,
    score,
    reasons,
    contribution_count,
    exact_paths,
    semantic_paths,

    ROW_NUMBER() OVER (
        PARTITION BY
            experiment, seed_id, content_type

        ORDER BY
            score DESC,
            contribution_count DESC,
            work_id

    ) AS rank

FROM dedup;


-- 토픽 점수 하한 -2 / -1 비교
-- 대표 작품별 가장 강한 실제 경로를 유지

CREATE TEMP TABLE primary_topic_ranked AS

WITH paths AS (

    SELECT
        cfg.experiment,
        p.*,
        w.work_id

    FROM topic_paths p

    JOIN work_map w
        ON w.content_id = p.content_id

    CROSS JOIN (

        VALUES
            ('V11C_RRF_P2', -2.0),
            ('V11C_RRF_P1', -1.0)

    ) cfg(experiment, threshold)

    WHERE p.topic_score >= cfg.threshold
),

best AS (

    SELECT DISTINCT ON (
        experiment, seed_id, work_id
    )
        *

    FROM paths

    ORDER BY
        experiment,
        seed_id,
        work_id,
        topic_score DESC,
        content_id,
        src_topic,
        dst_topic
)

SELECT
    experiment,
    seed_id,
    work_id AS content_id,
    content_id AS evidence_content_id,
    content_type,

    topic_score,

    ARRAY[
        CONCAT(
            src_label,
            ' → ',
            dst_label,
            ' [PRIMARY; ',
            ROUND(topic_score::numeric, 4),
            ']'
        )
    ] AS topic_reasons,

    ROW_NUMBER() OVER (
        PARTITION BY
            experiment, seed_id, content_type

        ORDER BY topic_score DESC, work_id

    ) AS rank

FROM best;


-- 대표 작품 중복 제거 후 레인별 순위 결합

CREATE TEMP TABLE final_experiment_ranked AS

WITH kw AS (

    SELECT
        cfg.experiment AS fusion_experiment,
        k.*

    FROM keyword_work_ranked k

    CROSS JOIN (

        VALUES
            ('V11C_RRF_P2'),
            ('V11C_RRF_P1')

    ) cfg(experiment)

    WHERE k.experiment = 'V11C_KEYWORD'
      AND k.rank <= 100
),

tp AS (

    SELECT *
    FROM primary_topic_ranked
    WHERE rank <= 100
),

fusion AS (

    SELECT
        COALESCE(
            k.fusion_experiment,
            t.experiment
        ) AS experiment,

        COALESCE(
            k.seed_id, t.seed_id
        ) AS seed_id,

        COALESCE(
            k.content_id, t.content_id
        ) AS content_id,

        COALESCE(
            k.content_type, t.content_type
        ) AS content_type,

        k.evidence_content_id
            AS keyword_evidence_id,

        t.evidence_content_id
            AS topic_evidence_id,

        k.rank AS keyword_rank,
        t.rank AS topic_rank,

        k.score AS keyword_score,
        t.topic_score,

        k.reasons,
        t.topic_reasons,

        COALESCE(
            k.contribution_count, 0
        ) AS contribution_count,

        COALESCE(
            1.0 / (60 + k.rank), 0.0
        )

        + COALESCE(
            0.6 / (60 + t.rank), 0.0
        ) AS score

    FROM kw k

    FULL JOIN tp t
        ON t.experiment = k.fusion_experiment
        AND t.seed_id = k.seed_id
        AND t.content_id = k.content_id
        AND t.content_type = k.content_type
),

ranked_fusion AS (

    SELECT
        f.*,

        ROW_NUMBER() OVER (

            PARTITION BY
                experiment, seed_id, content_type

            ORDER BY

                score DESC,

                (
                    keyword_rank IS NOT NULL
                    AND topic_rank IS NOT NULL
                ) DESC,

                keyword_score DESC NULLS LAST,
                topic_score DESC NULLS LAST,
                content_id

        ) AS rank

    FROM fusion f
)

SELECT
    experiment,
    seed_id,
    content_id,
    content_type,

    evidence_content_id AS keyword_evidence_id,
    NULL::bigint AS topic_evidence_id,

    rank AS keyword_rank,
    NULL::bigint AS topic_rank,

    score AS keyword_score,
    NULL::double precision AS topic_score,

    reasons,
    NULL::text[] AS topic_reasons,

    contribution_count,
    score,
    rank

FROM keyword_work_ranked

UNION ALL

SELECT *
FROM ranked_fusion;


CREATE UNIQUE INDEX ON final_experiment_ranked
    (experiment, seed_id, content_id);


-- 최종 정책 검증

DO $$
BEGIN

    IF EXISTS (

        SELECT 1

        FROM final_experiment_ranked

        WHERE seed_id = content_id

    ) THEN

        RAISE EXCEPTION 'Self recommendation';

    END IF;


    IF EXISTS (

        SELECT 1

        FROM final_experiment_ranked r

        JOIN content s
            ON s.content_id = r.seed_id

        WHERE r.topic_rank IS NOT NULL
          AND s.media <> r.content_type

    ) THEN

        RAISE EXCEPTION 'Cross-media topic leakage';

    END IF;


    IF EXISTS (

        SELECT 1

        FROM final_experiment_ranked r

        LEFT JOIN work_map w
            ON w.content_id = r.content_id
            AND w.work_id = r.content_id

        WHERE w.content_id IS NULL

    ) THEN

        RAISE EXCEPTION
            'Nonrepresentative candidate';

    END IF;


    IF EXISTS (

        SELECT 1

        FROM v11c_keyword_ranked

        WHERE contribution_count = 1
          AND max_relation_weight < 0.85

    ) THEN

        RAISE EXCEPTION 'Weak-only candidate';

    END IF;

END
$$;

