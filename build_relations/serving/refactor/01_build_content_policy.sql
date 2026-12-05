
BEGIN ISOLATION LEVEL REPEATABLE READ;
SET LOCAL statement_timeout='600s';
SET LOCAL max_parallel_workers_per_gather=0;

CREATE SCHEMA content_policy_v1;

CREATE TABLE content_policy_v1.release (
    policy_version text PRIMARY KEY,
    status text NOT NULL CHECK (
        status IN ('STAGED','ACTIVE','RETIRED')
    ),
    source_policy text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

INSERT INTO content_policy_v1.release
VALUES (
    'content-eligibility-v1',
    'STAGED',
    'frozen-v4 / book-service-v3-final-v1',
    now()
);

CREATE TABLE content_policy_v1.content_identity (
    content_id bigint PRIMARY KEY
        REFERENCES public.content(content_id),
    content_type text NOT NULL,
    representative_content_id bigint NOT NULL
        REFERENCES public.content(content_id),
    policy_version text NOT NULL
        REFERENCES content_policy_v1.release(policy_version)
);

INSERT INTO content_policy_v1.content_identity
SELECT c.content_id,c.content_type,
       COALESCE(b.representative_content_id,c.content_id),
       'content-eligibility-v1'
FROM public.content c
LEFT JOIN public.book_service_effective_v3 b
    ON b.content_id=c.content_id;

CREATE TABLE content_policy_v1.content_eligibility (
    content_id bigint NOT NULL
        REFERENCES content_policy_v1.content_identity(content_id),
    purpose text NOT NULL CHECK (
        purpose IN (
            'canonicalization','enrichment',
            'embedding','relation_build','serving'
        )
    ),
    eligible boolean NOT NULL,
    reason_codes text[] NOT NULL,
    policy_version text NOT NULL
        REFERENCES content_policy_v1.release(policy_version),
    evaluated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(content_id,purpose,policy_version)
);

INSERT INTO content_policy_v1.content_eligibility
SELECT c.content_id,p.purpose,
       CASE
           WHEN p.purpose='canonicalization' THEN true
           WHEN c.content_type='book'
               THEN COALESCE(b.serving_eligible,false)
           WHEN c.content_type IN ('movie','tv') THEN true
           ELSE false
       END,
       CASE
           WHEN p.purpose='canonicalization'
               THEN ARRAY['CANONICAL_DATA_PRESERVED']
           WHEN c.content_type IN ('movie','tv')
               THEN ARRAY['FROZEN_V4_EXISTING_CONTENT']
           WHEN b.product_excluded
               THEN ARRAY['NON_SERVICE_PRODUCT']
           WHEN b.service_status='OFF'
               THEN ARRAY['OUT_OF_SERVICE_SCOPE']
           WHEN b.service_status='REVIEW'
               THEN ARRAY['REVIEW_REQUIRED']
           WHEN b.service_status='ON' AND NOT b.is_visible
               THEN ARRAY['NON_REPRESENTATIVE']
           WHEN b.serving_eligible
               THEN ARRAY['ELIGIBLE']
           ELSE ARRAY['UNRESOLVED_ELIGIBILITY']
       END,
       'content-eligibility-v1',
       now()
FROM public.content c
LEFT JOIN public.book_service_effective_v3 b
    ON b.content_id=c.content_id
CROSS JOIN (
    VALUES ('canonicalization'),('enrichment'),
           ('embedding'),('relation_build'),('serving')
) p(purpose);

CREATE INDEX content_eligibility_lookup_idx
ON content_policy_v1.content_eligibility
    (purpose,eligible,content_id);

CREATE TABLE content_policy_v1.topic_owner (
    topic_id bigint PRIMARY KEY
        REFERENCES enrichment.topic_candidate(topic_id),
    content_id bigint NOT NULL
        REFERENCES public.content(content_id),
    release_id bigint NOT NULL
        REFERENCES enrichment.content_release(release_id)
);

INSERT INTO content_policy_v1.topic_owner
SELECT DISTINCT topic_id,content_id,release_id
FROM serving_v1.content_topic;

CREATE INDEX topic_owner_content_idx
ON content_policy_v1.topic_owner(content_id);

CREATE TABLE content_policy_v1.blocked_node (
    node_key text PRIMARY KEY,
    owner_content_id bigint NOT NULL
        REFERENCES public.content(content_id),
    node_type text NOT NULL CHECK (
        node_type IN ('CONTENT','TOPIC')
    )
);

INSERT INTO content_policy_v1.blocked_node
SELECT 'content:'||content_id,content_id,'CONTENT'
FROM content_policy_v1.content_eligibility
WHERE purpose='serving' AND NOT eligible
UNION ALL
SELECT 'topic:'||t.topic_id,t.content_id,'TOPIC'
FROM content_policy_v1.topic_owner t
JOIN content_policy_v1.content_eligibility e
    ON e.content_id=t.content_id
WHERE e.purpose='serving' AND NOT e.eligible;

ANALYZE content_policy_v1.content_identity;
ANALYZE content_policy_v1.content_eligibility;
ANALYZE content_policy_v1.topic_owner;
ANALYZE content_policy_v1.blocked_node;

\echo === 콘텐츠 자격 분포 ===

SELECT i.content_type,e.purpose,e.eligible,count(*)
FROM content_policy_v1.content_eligibility e
JOIN content_policy_v1.content_identity i USING(content_id)
GROUP BY 1,2,3 ORDER BY 1,2,3;

\echo === 토픽 소유 및 차단 노드 ===

SELECT 'TOPIC_OWNER' AS item,count(*)
FROM content_policy_v1.topic_owner
UNION ALL
SELECT node_type,count(*)
FROM content_policy_v1.blocked_node
GROUP BY node_type;

\echo === 기존 정책과 신규 정책 비교 ===

CREATE TEMP TABLE policy_diff AS
SELECT 'BOOK_ELIGIBILITY_DIFF' AS check_name,count(*) AS violations
FROM public.book_service_effective_v3 b
LEFT JOIN content_policy_v1.content_eligibility e
    ON e.content_id=b.content_id
    AND e.purpose='serving'
WHERE e.eligible IS DISTINCT FROM b.serving_eligible

UNION ALL

SELECT 'REPRESENTATIVE_DIFF',count(*)
FROM public.book_service_effective_v3 b
LEFT JOIN content_policy_v1.content_identity i
    ON i.content_id=b.content_id
WHERE i.representative_content_id IS DISTINCT FROM
      COALESCE(b.representative_content_id,b.content_id)

UNION ALL

SELECT 'BLOCKED_NODE_ADDED',count(*)
FROM (
    SELECT node_key FROM content_policy_v1.blocked_node
    EXCEPT
    SELECT node_key
    FROM serving_integration_v1.book_blocked_node_v3
) d

UNION ALL

SELECT 'BLOCKED_NODE_REMOVED',count(*)
FROM (
    SELECT node_key
    FROM serving_integration_v1.book_blocked_node_v3
    EXCEPT
    SELECT node_key FROM content_policy_v1.blocked_node
) d

UNION ALL

SELECT 'SERVING_CONTENT_DIFF',count(*)
FROM (
    (
        SELECT content_id
        FROM content_policy_v1.content_eligibility
        WHERE purpose='serving' AND eligible
        EXCEPT
        SELECT native_id::bigint
        FROM serving_v2.node WHERE node_type='CONTENT'
    )
    UNION ALL
    (
        SELECT native_id::bigint
        FROM serving_v2.node WHERE node_type='CONTENT'
        EXCEPT
        SELECT content_id
        FROM content_policy_v1.content_eligibility
        WHERE purpose='serving' AND eligible
    )
) d;

TABLE policy_diff;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM policy_diff WHERE violations<>0
    ) THEN
        RAISE EXCEPTION 'R06 policy regression failed';
    END IF;

    IF (SELECT count(*) FROM content_policy_v1.content_identity)
        <> (SELECT count(*) FROM public.content)
    THEN
        RAISE EXCEPTION 'Content identity coverage failed';
    END IF;

    IF (SELECT count(*) FROM content_policy_v1.content_eligibility)
        <> 5*(SELECT count(*) FROM public.content)
    THEN
        RAISE EXCEPTION 'Eligibility coverage failed';
    END IF;
END $$;

COMMIT;

\echo === R06-A-D STAGED POLICY PASS ===
