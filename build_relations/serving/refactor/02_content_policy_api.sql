
BEGIN;
SET LOCAL statement_timeout='120s';

CREATE UNIQUE INDEX content_policy_single_active_idx
ON content_policy_v1.release(status)
WHERE status='ACTIVE';

CREATE FUNCTION content_policy_v1.is_eligible_at(
    p_content_id bigint,
    p_purpose text,
    p_policy_version text
)
RETURNS boolean
LANGUAGE sql
STABLE
AS $$
    SELECT COALESCE((
        SELECT e.eligible
        FROM content_policy_v1.content_eligibility e
        WHERE e.content_id=p_content_id
          AND e.purpose=p_purpose
          AND e.policy_version=p_policy_version
    ),false);
$$;

CREATE FUNCTION content_policy_v1.is_eligible(
    p_content_id bigint,
    p_purpose text
)
RETURNS boolean
LANGUAGE sql
STABLE
AS $$
    SELECT COALESCE((
        SELECT content_policy_v1.is_eligible_at(
            p_content_id,
            p_purpose,
            r.policy_version
        )
        FROM content_policy_v1.release r
        WHERE r.status='ACTIVE'
    ),false);
$$;

\echo === 공통 함수 자격 분포 ===

SELECT i.content_type,
       content_policy_v1.is_eligible_at(
           i.content_id,
           'enrichment',
           'content-eligibility-v1'
       ) AS eligible,
       count(*)
FROM content_policy_v1.content_identity i
GROUP BY 1,2 ORDER BY 1,2;

\echo === 준비 큐 차단 대상 ===

SELECT count(*) AS blocked_pending
FROM enrichment.preparation_job j
WHERE j.status IN ('PENDING','RETRY')
AND NOT content_policy_v1.is_eligible_at(
    j.content_id,'enrichment','content-eligibility-v1'
);

\echo === 추출 큐 차단 대상 ===

SELECT count(*) AS blocked_pending
FROM enrichment.extraction_job j
JOIN enrichment.content_input i
    ON i.input_id=j.input_id
WHERE j.status IN ('PENDING','RETRY')
AND NOT content_policy_v1.is_eligible_at(
    i.content_id,'enrichment','content-eligibility-v1'
);

\echo === 안전성 검사 ===

CREATE TEMP TABLE api_checks AS

SELECT 'POLICY_MISMATCH' AS check_name,count(*) AS violations
FROM content_policy_v1.content_eligibility e
WHERE content_policy_v1.is_eligible_at(
    e.content_id,e.purpose,e.policy_version
) IS DISTINCT FROM e.eligible

UNION ALL

SELECT 'UNKNOWN_CONTENT_ALLOWED',
       content_policy_v1.is_eligible_at(
           -1,'enrichment','content-eligibility-v1'
       )::integer

UNION ALL

SELECT 'UNKNOWN_PURPOSE_ALLOWED',
       content_policy_v1.is_eligible_at(
           (SELECT min(content_id)
            FROM content_policy_v1.content_identity),
           'UNKNOWN_PURPOSE',
           'content-eligibility-v1'
       )::integer

UNION ALL

SELECT 'UNKNOWN_VERSION_ALLOWED',
       content_policy_v1.is_eligible_at(
           (SELECT min(content_id)
            FROM content_policy_v1.content_identity),
           'enrichment','UNKNOWN_VERSION'
       )::integer

UNION ALL

SELECT 'INACTIVE_POLICY_ALLOWED',
       content_policy_v1.is_eligible(
           (SELECT min(content_id)
            FROM content_policy_v1.content_identity),
           'enrichment'
       )::integer;

TABLE api_checks;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM api_checks WHERE violations<>0
    ) THEN
        RAISE EXCEPTION 'Content policy API validation failed';
    END IF;
END $$;

COMMIT;

\echo === R06-E-2 POLICY API PASS ===
