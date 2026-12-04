
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;

SET LOCAL max_parallel_workers_per_gather = 0;
SET LOCAL statement_timeout = 0;

COPY (
    WITH edges AS (
        SELECT
            'BEFORE'::text AS phase,
            source_key,
            target_key
        FROM dictionary_quality_v1.edge_before_identity
        WHERE edge_group = 'CONTENT_CONCEPT'
          AND general_semantic_eligible

        UNION ALL

        SELECT
            'AFTER',
            source_key,
            target_key
        FROM dictionary_quality_v1.edge_effective
        WHERE edge_group = 'CONTENT_CONCEPT'
          AND general_semantic_eligible
    )
    SELECT DISTINCT
        e.phase,
        c.content_id,
        LOWER(c.content_type::text) AS media,
        SUBSTRING(e.target_key FROM 9) AS concept_id
    FROM edges e
    JOIN public.content c
        ON e.source_key = 'content:' || c.content_id::text
) TO STDOUT WITH CSV HEADER;

COMMIT;

