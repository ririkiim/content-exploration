\pset pager off
\timing on

BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;

SET LOCAL statement_timeout = '300s';

WITH seeds AS MATERIALIZED (
    SELECT DISTINCT
        content_id AS seed_id,
        target_key AS src,
        concept_label AS src_label
    FROM serving_v1.content_concept
    WHERE traversal_eligible IS TRUE
      AND content_id IN (79301, 44465, 86094)
),
links AS MATERIALIZED (
    SELECT source_key, target_key, weight
    FROM serving_v1.concept_relation
    WHERE traversal_eligible IS TRUE

    UNION

    SELECT target_key, source_key, weight
    FROM serving_v1.concept_relation
    WHERE traversal_eligible IS TRUE
),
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
    JOIN links l ON l.source_key = s.src
),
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
df AS (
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
scored AS MATERIALIZED (
    SELECT
        r.seed_id,
        r.mode,
        m.content_id,
        r.src,
        r.dst,
        CASE
            WHEN r.mode = 'EXACT'
                THEN r.src_label
            ELSE concat(
                r.src_label,
                ' → ',
                m.concept_label
            )
        END AS evidence,
        ln(
            (corpus.n + 1.0)
            / (df.freq + 1.0)
        ) * r.weight AS path_score
    FROM routes r
    JOIN memberships m
        ON m.target_key = r.dst
    JOIN df
        ON df.target_key = r.dst
    CROSS JOIN corpus
    WHERE r.seed_id <> m.content_id
),
dedup_dst AS MATERIALIZED (
    SELECT DISTINCT ON (
        seed_id, mode, content_id, dst
    )
        *
    FROM scored
    ORDER BY
        seed_id, mode, content_id, dst,
        path_score DESC NULLS LAST,
        src, evidence
),
dedup_both AS MATERIALIZED (
    SELECT DISTINCT ON (
        seed_id, mode, content_id, src
    )
        *
    FROM dedup_dst
    ORDER BY
        seed_id, mode, content_id, src,
        path_score DESC NULLS LAST,
        dst, evidence
),
experiment_paths AS (
    SELECT 'A_BASELINE' AS experiment, *
    FROM dedup_dst

    UNION ALL

    SELECT 'B_DEDUP_BOTH', *
    FROM dedup_both
),
aggregated AS MATERIALIZED (
    SELECT
        experiment,
        seed_id,
        mode,
        content_id,
        count(DISTINCT src) AS src_count,
        count(DISTINCT dst) AS dst_count,
        sum(path_score) AS score,
        (
            array_agg(
                evidence
                ORDER BY path_score DESC NULLS LAST,
                         evidence
            )
        )[1:3] AS reasons
    FROM experiment_paths
    GROUP BY
        experiment, seed_id, mode, content_id
),
variants AS (
    SELECT *
    FROM aggregated

    UNION ALL

    SELECT
        'C_MIN_2',
        seed_id,
        mode,
        content_id,
        src_count,
        dst_count,
        score,
        reasons
    FROM aggregated
    WHERE experiment = 'B_DEDUP_BOTH'
      AND src_count >= 2
),
ranked AS (
    SELECT
        v.*,
        s.title AS seed_title,
        c.title,
        c.content_type,
        row_number() OVER (
            PARTITION BY
                experiment,
                seed_id,
                mode,
                c.content_type
            ORDER BY
                score DESC NULLS LAST,
                v.content_id
        ) AS rank
    FROM variants v
    JOIN serving_v1.content c
        ON c.content_id = v.content_id
    JOIN serving_v1.content s
        ON s.content_id = v.seed_id
)
SELECT
    seed_title,
    mode,
    content_type,
    experiment,
    rank,
    title,
    src_count,
    dst_count,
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

COMMIT;