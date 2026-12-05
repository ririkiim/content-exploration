
BEGIN;
SET LOCAL statement_timeout='120s';

CREATE FUNCTION content_policy_v1.guard_queue_write()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    cid bigint;
    must_check boolean := false;
BEGIN
    IF TG_OP = 'INSERT' THEN
        must_check := true;

    ELSIF TG_OP = 'UPDATE' THEN
        must_check := (
            NEW.status = 'RUNNING'
            AND OLD.status IS DISTINCT FROM NEW.status
        );

        IF TG_TABLE_NAME = 'preparation_job' THEN
            must_check := must_check OR
                NEW.content_id IS DISTINCT FROM OLD.content_id;

        ELSIF TG_TABLE_NAME = 'extraction_job' THEN
            must_check := must_check OR
                NEW.input_id IS DISTINCT FROM OLD.input_id;
        END IF;
    END IF;

    IF NOT must_check THEN
        RETURN NEW;
    END IF;

    IF TG_TABLE_NAME = 'preparation_job' THEN
        cid := NEW.content_id;

    ELSIF TG_TABLE_NAME = 'extraction_job' THEN
        SELECT i.content_id INTO cid
        FROM enrichment.content_input i
        WHERE i.input_id = NEW.input_id;

    ELSE
        RAISE EXCEPTION 'Unsupported queue table';
    END IF;

    IF NOT content_policy_v1.is_eligible(
        cid,'enrichment'
    ) THEN
        RAISE EXCEPTION USING
            ERRCODE = '23514',
            MESSAGE = 'CONTENT_POLICY_DENIED',
            DETAIL = format(
                'content_id=%s, table=%s, operation=%s',
                cid,TG_TABLE_NAME,TG_OP
            );
    END IF;

    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_content_policy_preparation
BEFORE INSERT OR UPDATE
ON enrichment.preparation_job
FOR EACH ROW
EXECUTE FUNCTION content_policy_v1.guard_queue_write();

CREATE TRIGGER trg_content_policy_extraction
BEFORE INSERT OR UPDATE
ON enrichment.extraction_job
FOR EACH ROW
EXECUTE FUNCTION content_policy_v1.guard_queue_write();

ALTER TABLE enrichment.preparation_job
DISABLE TRIGGER trg_content_policy_preparation;

ALTER TABLE enrichment.extraction_job
DISABLE TRIGGER trg_content_policy_extraction;

\echo === Queue guard installation ===

SELECT tgrelid::regclass AS table_name,
       tgname,
       tgenabled
FROM pg_trigger
WHERE tgname IN (
    'trg_content_policy_preparation',
    'trg_content_policy_extraction'
)
ORDER BY 1,2;

DO $$
BEGIN
    IF (
        SELECT count(*)
        FROM pg_trigger
        WHERE tgname IN (
            'trg_content_policy_preparation',
            'trg_content_policy_extraction'
        )
        AND tgenabled='D'
        AND tgfoid =
            'content_policy_v1.guard_queue_write()'::regprocedure
    ) <> 2 THEN
        RAISE EXCEPTION 'Queue guard installation failed';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM content_policy_v1.release
        WHERE status='ACTIVE'
    ) THEN
        RAISE EXCEPTION 'Unexpected active policy';
    END IF;
END $$;

COMMIT;

\echo === R06-E-4 QUEUE GUARD STAGED PASS ===
