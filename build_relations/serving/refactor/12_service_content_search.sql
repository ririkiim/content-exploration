-- R09: Lightweight content search.
-- Apply active serving eligibility before ranking
-- and pagination. Preserve original search fields.

CREATE VIEW service_api_v1.content_search
WITH (security_barrier = true)
AS
SELECT
    c.content_id,
    c.title,
    c.original_title,
    c.content_type,
    c.merge_status
FROM public.content c
WHERE EXISTS (
    SELECT 1
    FROM content_policy_v1.content_eligibility e
    JOIN content_policy_v1.release r
      USING (policy_version)
    WHERE r.status = 'ACTIVE'
      AND e.purpose = 'serving'
      AND e.eligible
      AND e.content_id = c.content_id
);

REVOKE ALL ON service_api_v1.content_search
FROM PUBLIC;

GRANT SELECT ON service_api_v1.content_search
TO service_read;
