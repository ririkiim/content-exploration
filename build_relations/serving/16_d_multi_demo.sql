\pset pager off
\timing on

BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;

SET LOCAL statement_timeout = '300s';

WITH memberships AS MATERIALIZED (
    SELECT DISTINCT
        content_id,
        target_key,
        concept_label
    FROM serving_v1.content_concept
    WHERE traversal_eligible IS TRUE
),
seeds AS (
    SELECT
        content_id AS seed_id,
        target_key,
        concept_label
    FROM memberships
    WHERE content_id IN (
        79301,  -- 기생충
        44465,  -- 미생
        86094   -- 재능 있는 리플리
    )
),
df AS (
    SELECT target_key, count(DISTINCT content_id) AS freq
    FROM memberships
    GROUP BY target_key
),
links AS (
    SELECT source_key, target_key, weight
    FROM serving_v1.concept_relation
    WHERE traversal_eligible IS TRUE

    UNION

    SELECT target_key, source_key, weight
    FROM serving_v1.concept_relation
    WHERE traversal_eligible IS TRUE
),
paths AS (
    SELECT
        s.seed_id,
        'EXACT' AS mode,
        m.content_id,
        m.target_key AS dst,
        s.concept_label AS evidence,
        1.0::double precision AS weight
    FROM seeds s
    JOIN memberships m
        ON m.target_key = s.target_key

    UNION ALL

    SELECT
        s.seed_id,
        'SEMANTIC',
        m.content_id,
        m.target_key,
        concat(s.concept_label, ' → ', m.concept_label),
        l.weight::double precision
    FROM seeds s
    JOIN links l ON l.source_key = s.target_key
    JOIN memberships m ON m.target_key = l.target_key
),
scored AS (
    SELECT
        p.*,
        ln(
            ((SELECT count(*) FROM serving_v1.content) + 1.0)
            / (df.freq + 1.0)
        ) * p.weight AS path_score
    FROM paths p
    JOIN df ON df.target_key = p.dst
    WHERE p.seed_id <> p.content_id
),
dedup AS (
    SELECT DISTINCT ON (seed_id, mode, content_id, dst)
        *
    FROM scored
    ORDER BY
        seed_id, mode, content_id, dst,
        path_score DESC NULLS LAST, evidence
),
aggregated AS (
    SELECT
        seed_id,
        mode,
        content_id,
        count(*) AS matched_concepts,
        sum(path_score) AS score,
        (
            array_agg(
                evidence ORDER BY path_score DESC NULLS LAST, evidence
            )
        )[1:3] AS reasons
    FROM dedup
    GROUP BY seed_id, mode, content_id
),
ranked AS (
    SELECT
        s.title AS seed_title,
        a.*,
        c.title,
        c.content_type,
        row_number() OVER (
            PARTITION BY seed_id, mode, c.content_type
            ORDER BY score DESC NULLS LAST, a.content_id
        ) AS rank
    FROM aggregated a
    JOIN serving_v1.content c USING (content_id)
    JOIN serving_v1.content s ON s.content_id = a.seed_id
)
SELECT
    seed_title,
    mode,
    content_type,
    rank,
    content_id,
    title,
    matched_concepts,
    round(score::numeric, 2) AS score,
    array_to_string(reasons, ' | ') AS evidence
FROM ranked
WHERE rank <= 3
ORDER BY seed_title, mode, content_type, rank;

COMMIT;