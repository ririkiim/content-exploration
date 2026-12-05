-- R09-B-3: service content access
-- Preserve existing content contract.
-- Apply active serving eligibility.

CREATE VIEW service_api_v1.content
WITH (security_barrier = true)
AS
SELECT
    c.content_id,
    c.content_key,
    c.content_type,
    c.title,
    c.original_title,
    c.normalized_title,
    c.release_year,
    c.merge_status,
    c.overview,
    c.genres,
    c.representative_edition_id,
    c.representative_isbn13,
    c.publisher,
    c.pub_year,
    c.contributors,
    c.description_source,
    c.poster_path,
    c.image_url,
    c.image_source,
    c.has_image,
    c.has_overview
FROM serving_v1.content c
WHERE EXISTS (
    SELECT 1
    FROM content_policy_v1.content_eligibility e
    JOIN content_policy_v1.release r
      ON r.policy_version = e.policy_version
    WHERE r.status = 'ACTIVE'
      AND e.purpose = 'serving'
      AND e.eligible
      AND e.content_id = c.content_id
);

REVOKE ALL ON service_api_v1.content FROM PUBLIC;

GRANT SELECT ON service_api_v1.content
TO service_read;
