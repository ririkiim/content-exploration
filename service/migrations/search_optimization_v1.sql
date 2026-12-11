-- R09 search optimization
-- Run as service_deploy_um after restoring the R09 database.
-- Requires service_api_v1, content_policy_v1 and service_read_login.
-- Search performance also depends on the existing title indexes.

BEGIN;

SET LOCAL ROLE service_deploy_um;

CREATE OR REPLACE FUNCTION service_api_v1.search_content_ids_um_v1(
    p_query text,
    p_content_type text,
    p_limit integer,
    p_offset integer
)
RETURNS TABLE(content_id bigint, match_rank integer)
LANGUAGE sql
STABLE SECURITY DEFINER
SET search_path TO 'pg_catalog'
AS $function$
    WITH pattern AS (
        SELECT replace(
            replace(
                replace(p_query, '!', '!!'),
                '%', '!%'
            ),
            '_', '!_'
        ) AS escaped
    ),
    candidates AS MATERIALIZED (
        SELECT
            c.content_id,
            CASE
                WHEN lower(c.title) = lower(p_query)
                    THEN 0
                WHEN lower(c.original_title) = lower(p_query)
                    THEN 1
                WHEN c.title ILIKE p.escaped || '%' ESCAPE '!'
                    THEN 2
                ELSE 3
            END AS match_rank
        FROM public.content c
        CROSS JOIN pattern p
        WHERE c.merge_status = 'ACTIVE'
          AND c.content_type IN ('movie', 'tv', 'book')
          AND (
              p_content_type IS NULL
              OR c.content_type = p_content_type
          )
          AND (
              c.title ILIKE '%' || p.escaped || '%' ESCAPE '!'
              OR c.original_title ILIKE '%' || p.escaped || '%' ESCAPE '!'
          )
          AND char_length(trim(p_query)) BETWEEN 1 AND 100
    )
    SELECT
        c.content_id,
        c.match_rank
    FROM candidates c
    JOIN LATERAL (
        SELECT 1
        FROM content_policy_v1.content_eligibility e
        JOIN content_policy_v1.release r
          ON r.policy_version = e.policy_version
        WHERE e.content_id = c.content_id
          AND e.eligible
          AND e.purpose = 'serving'
          AND r.status = 'ACTIVE'
        LIMIT 1
    ) eligible ON TRUE
    ORDER BY c.match_rank, c.content_id
    LIMIT greatest(1, least(coalesce(p_limit, 21), 51))
    OFFSET greatest(0, least(coalesce(p_offset, 0), 10000));
$function$;

REVOKE ALL ON FUNCTION
    service_api_v1.search_content_ids_um_v1(text, text, integer, integer)
FROM PUBLIC;

GRANT EXECUTE ON FUNCTION
    service_api_v1.search_content_ids_um_v1(text, text, integer, integer)
TO service_read_login;

COMMIT;
