BEGIN;

SET LOCAL statement_timeout='600s';
SET LOCAL lock_timeout='5s';

SELECT pg_advisory_xact_lock(
    hashtextextended('content_policy_v1.refresh',0)
);

LOCK TABLE enrichment.preparation_job,
           enrichment.extraction_job
IN SHARE ROW EXCLUSIVE MODE;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM enrichment.preparation_job
        WHERE status='RUNNING' AND lease_until>=now()
    ) OR EXISTS (
        SELECT 1 FROM enrichment.extraction_job
        WHERE status='RUNNING' AND lease_until>=now()
    ) THEN
        RAISE EXCEPTION 'Active worker lease exists';
    END IF;

    IF EXISTS (
        SELECT 1 FROM content_policy_v1.release
        WHERE status='ACTIVE'
    ) THEN
        RAISE EXCEPTION 'Unexpected active policy';
    END IF;
END $$;

CREATE TEMP TABLE activation_refresh AS
SELECT content_policy_v1.refresh_staged_policy(
    'content-eligibility-v1'
) AS result;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM activation_refresh r
        CROSS JOIN LATERAL jsonb_each_text(r.result) c
        WHERE c.value::bigint<>0
    ) THEN
        RAISE EXCEPTION 'Unexpected baseline drift';
    END IF;
END $$;

UPDATE content_policy_v1.release
SET status='ACTIVE'
WHERE policy_version='content-eligibility-v1'
  AND status='STAGED';

ALTER TABLE enrichment.preparation_job
ENABLE TRIGGER trg_content_policy_preparation;

ALTER TABLE enrichment.extraction_job
ENABLE TRIGGER trg_content_policy_extraction;

CREATE TEMP TABLE activation_checks AS

SELECT 'ACTIVE_POLICY_COUNT' AS check_name,
       abs(count(*)-1) AS violations
FROM content_policy_v1.release
WHERE status='ACTIVE'

UNION ALL

SELECT 'ENABLED_TRIGGER_COUNT',abs(count(*)-2)
FROM pg_trigger
WHERE tgname IN (
    'trg_content_policy_preparation',
    'trg_content_policy_extraction'
)
AND tgenabled='O'

UNION ALL

SELECT 'ELIGIBILITY_MISMATCH',count(*)
FROM content_policy_v1.content_eligibility e
WHERE content_policy_v1.is_eligible(
    e.content_id,e.purpose
) IS DISTINCT FROM e.eligible

UNION ALL

SELECT 'UNKNOWN_CONTENT_ALLOWED',
       content_policy_v1.is_eligible(
           -1,'enrichment'
       )::integer

UNION ALL

SELECT 'PREPARATION_BLOCKED_COUNT',abs(count(*)-62)
FROM enrichment.preparation_job
WHERE status IN ('PENDING','RETRY')
AND NOT content_policy_v1.is_eligible(
    content_id,'enrichment'
)

UNION ALL

SELECT 'EXTRACTION_BLOCKED_COUNT',abs(count(*)-142)
FROM enrichment.extraction_job j
JOIN enrichment.content_input i USING(input_id)
WHERE j.status IN ('PENDING','RETRY')
AND NOT content_policy_v1.is_eligible(
    i.content_id,'enrichment'
);

TABLE activation_checks;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM activation_checks
        WHERE violations<>0
    ) THEN
        RAISE EXCEPTION 'Policy activation checks failed';
    END IF;
END $$;

COMMIT;

\echo === Active policy ===

SELECT policy_version,status
FROM content_policy_v1.release;

\echo === Active queue guards ===

SELECT tgrelid::regclass,tgname,tgenabled
FROM pg_trigger
WHERE tgname IN (
    'trg_content_policy_preparation',
    'trg_content_policy_extraction'
)
ORDER BY 1;

\echo === R06-E-14 POLICY ACTIVATION PASS ===
