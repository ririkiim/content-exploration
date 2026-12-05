
BEGIN;
SET LOCAL statement_timeout='600s';
SET LOCAL lock_timeout='5s';

CREATE FUNCTION content_policy_v1.refresh_active_policy()
RETURNS jsonb
LANGUAGE plpgsql
AS $$
DECLARE
    active_version text;
    result jsonb;
BEGIN
    PERFORM pg_advisory_xact_lock(
        hashtextextended('content_policy_v1.refresh',0)
    );

    LOCK TABLE enrichment.preparation_job,
               enrichment.extraction_job
    IN SHARE ROW EXCLUSIVE MODE;

    IF EXISTS (
        SELECT 1
        FROM enrichment.preparation_job
        WHERE status='RUNNING'
          AND lease_until >= now()
    ) OR EXISTS (
        SELECT 1
        FROM enrichment.extraction_job
        WHERE status='RUNNING'
          AND lease_until >= now()
    ) THEN
        RAISE EXCEPTION 'Active worker lease exists';
    END IF;

    SELECT policy_version INTO STRICT active_version
    FROM content_policy_v1.release
    WHERE status='ACTIVE'
    FOR UPDATE;

    UPDATE content_policy_v1.release
    SET status='STAGED'
    WHERE policy_version=active_version;

    result := content_policy_v1.refresh_staged_policy(
        active_version
    );

    UPDATE content_policy_v1.release
    SET status='ACTIVE'
    WHERE policy_version=active_version;

    RETURN result;
END;
$$;

\echo === Maintenance function installed ===

SELECT proname
FROM pg_proc
WHERE pronamespace='content_policy_v1'::regnamespace
ORDER BY proname;

COMMIT;

\echo === Temporary active refresh test ===

BEGIN;
SET LOCAL statement_timeout='600s';
SET LOCAL lock_timeout='5s';

UPDATE content_policy_v1.release
SET status='ACTIVE'
WHERE policy_version='content-eligibility-v1'
  AND status='STAGED';

CREATE TEMP TABLE refresh_test AS
SELECT content_policy_v1.refresh_active_policy() AS result;

SELECT jsonb_pretty(result)
FROM refresh_test;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM refresh_test r
        CROSS JOIN LATERAL jsonb_each_text(r.result) c
        WHERE c.value::bigint<>0
    ) THEN
        RAISE EXCEPTION 'Unexpected policy change';
    END IF;

    IF (
        SELECT count(*)
        FROM content_policy_v1.release
        WHERE status='ACTIVE'
    )<>1 THEN
        RAISE EXCEPTION 'Active release restoration failed';
    END IF;
END $$;

ROLLBACK;

\echo === Final policy status ===

SELECT policy_version,status
FROM content_policy_v1.release;

\echo === R06-E-12 MAINTENANCE TEST PASS ===
