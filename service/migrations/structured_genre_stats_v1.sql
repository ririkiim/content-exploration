-- Precomputed genre statistics for structured exploration.
-- Run as service_deploy_um after restoring R09.
-- Refresh after changes to genre edges or content eligibility.

BEGIN;

SET LOCAL ROLE service_deploy_um;

CREATE MATERIALIZED VIEW service_api_v1.structured_genre_stats AS
SELECT
    ce.content_type,
    ce.root_id,
    COUNT(DISTINCT ce.content_id) AS df
FROM service_api_v1.structured_edge_detail ce
WHERE ce.link_role = 'genre'
GROUP BY GROUPING SETS (
    (ce.content_type, ce.root_id),
    (ce.content_type)
);

REVOKE ALL ON service_api_v1.structured_genre_stats FROM PUBLIC;

GRANT SELECT
ON service_api_v1.structured_genre_stats
TO service_read_login;

COMMIT;

-- Maintenance:
-- REFRESH MATERIALIZED VIEW service_api_v1.structured_genre_stats;
