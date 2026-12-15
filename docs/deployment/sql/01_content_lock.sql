-- Row-lock helper for content without update rights. Run as admin; does not change data or queues.

BEGIN;

SET LOCAL lock_timeout = '10s';

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_roles
        WHERE rolname = 'enrichment_lock_owner'
    ) THEN
        CREATE ROLE enrichment_lock_owner NOLOGIN;
    END IF;

    IF EXISTS (
        SELECT 1 FROM pg_roles
        WHERE rolname = 'enrichment_lock_owner'
          AND (rolsuper OR rolcanlogin OR rolcreatedb
               OR rolcreaterole OR rolreplication
               OR rolbypassrls)
    ) THEN
        RAISE EXCEPTION '잠금 함수 소유자 권한 확인 필요';
    END IF;
END $$;

GRANT USAGE ON SCHEMA public, enrichment
TO enrichment_lock_owner;

GRANT SELECT (content_id), UPDATE (content_id)
ON public.content
TO enrichment_lock_owner;

CREATE OR REPLACE FUNCTION enrichment.lock_content(
    p_content_id bigint
)
RETURNS TABLE(content_id bigint)
LANGUAGE sql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT c.content_id::bigint
    FROM public.content c
    WHERE c.content_id = p_content_id
    FOR UPDATE
$$;

ALTER FUNCTION enrichment.lock_content(bigint)
OWNER TO enrichment_lock_owner;

REVOKE ALL ON FUNCTION enrichment.lock_content(bigint)
FROM PUBLIC;

COMMIT;
