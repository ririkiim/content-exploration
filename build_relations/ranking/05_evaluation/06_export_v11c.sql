
SELECT jsonb_build_object(

    'record_type', 'manifest',

    'snapshot',
        (SELECT payload FROM manifest),

    'mapping_at',
        transaction_timestamp(),

    'seed_count',
        (SELECT COUNT(*) FROM eval_seeds),

    'idf_cap', 0.8,

    'exact_bonus', 0.05,

    'max_exact_bonus', 0.1,

    'keyword_weight', 1.0,

    'topic_weight', 0.6,

    'rrf_k', 60,

    'topic_thresholds',
        jsonb_build_array(-2, -1),

    'topic_paths',
        (SELECT COUNT(*) FROM topic_paths),

    'eligible_book_members',
        (SELECT COUNT(*)
         FROM work_map WHERE media = 'book'),

    'eligible_book_representatives',
        (SELECT COUNT(DISTINCT work_id)
         FROM work_map WHERE media = 'book'),

    'validation_passed', true
);


SELECT
    to_jsonb(p)
    || jsonb_build_object(
        'record_type', 'population'
    )
FROM work_population p;


-- 도서 매핑 자체도 파일에 남겨 실험 시점 추적

SELECT
    to_jsonb(w)
    || jsonb_build_object(
        'record_type', 'book_mapping'
    )

FROM work_map w

WHERE w.media = 'book';


SELECT jsonb_build_object(
    'record_type', 'seed',
    'seed_id', content_id,
    'title', title,
    'media', media
)
FROM eval_seeds;


-- 후보 0개 그룹을 포함한 커버리지

WITH groups AS (

    SELECT
        s.content_id AS seed_id,
        s.media AS source_media,
        s.title AS seed_title,
        e.experiment,
        m.target_media

    FROM eval_seeds s

    CROSS JOIN (

        VALUES
            ('V11B_KEYWORD'),
            ('V11C_KEYWORD'),
            ('V11C_RRF_P2'),
            ('V11C_RRF_P1')

    ) e(experiment)

    CROSS JOIN (

        VALUES ('movie'), ('tv'), ('book')

    ) m(target_media)
),

counts AS (

    SELECT
        experiment,
        seed_id,
        content_type,
        COUNT(*) AS candidate_count

    FROM final_experiment_ranked

    GROUP BY experiment, seed_id, content_type
)

SELECT

    to_jsonb(g)

    || jsonb_build_object(
        'record_type', 'group',
        'candidate_count',
            COALESCE(c.candidate_count, 0)
    )

FROM groups g

LEFT JOIN counts c
    ON c.experiment = g.experiment
    AND c.seed_id = g.seed_id
    AND c.content_type = g.target_media;


-- 내부 TOP 6 후보와 실제 근거

SELECT

    to_jsonb(r)

    || jsonb_build_object(
        'record_type', 'result',
        'seed_title', s.title,
        'source_media', s.media,
        'title', c.title
    )

FROM final_experiment_ranked r

JOIN content s
    ON s.content_id = r.seed_id

JOIN content c
    ON c.content_id = r.content_id

WHERE r.rank <= 6

ORDER BY
    r.seed_id,
    r.experiment,
    r.content_type,
    r.rank;

ROLLBACK;

