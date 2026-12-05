BEGIN ISOLATION LEVEL REPEATABLE READ;
SET LOCAL statement_timeout='600s';

CREATE TABLE content_policy_v1.refresh_log (
    refresh_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    policy_version text NOT NULL
        REFERENCES content_policy_v1.release(policy_version),
    changes jsonb NOT NULL,
    refreshed_at timestamptz NOT NULL DEFAULT now()
);

CREATE FUNCTION content_policy_v1.refresh_staged_policy(
    p_version text
)
RETURNS jsonb
LANGUAGE plpgsql
AS $$
DECLARE
    n_identity bigint;
    n_eligibility bigint;
    n_topic_upsert bigint;
    n_topic_delete bigint;
    n_block_upsert bigint;
    n_block_delete bigint;
    result jsonb;
BEGIN
    PERFORM pg_advisory_xact_lock(
        hashtextextended('content_policy_v1.refresh',0)
    );

    PERFORM 1
    FROM content_policy_v1.release
    WHERE policy_version=p_version
      AND status='STAGED'
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'Refresh requires STAGED policy';
    END IF;

    INSERT INTO content_policy_v1.content_identity AS dst
    SELECT c.content_id,c.content_type,
           COALESCE(b.representative_content_id,c.content_id),
           p_version
    FROM public.content c
    LEFT JOIN public.book_service_effective_v3 b
        ON b.content_id=c.content_id
    ON CONFLICT (content_id) DO UPDATE
    SET content_type=EXCLUDED.content_type,
        representative_content_id=
            EXCLUDED.representative_content_id,
        policy_version=EXCLUDED.policy_version
    WHERE (dst.content_type,
           dst.representative_content_id,
           dst.policy_version)
        IS DISTINCT FROM
          (EXCLUDED.content_type,
           EXCLUDED.representative_content_id,
           EXCLUDED.policy_version);

    GET DIAGNOSTICS n_identity=ROW_COUNT;

    INSERT INTO content_policy_v1.content_eligibility AS dst
    SELECT i.content_id,p.purpose,

        CASE
            WHEN p.purpose='canonicalization' THEN true
            WHEN i.content_type='book'
                THEN COALESCE(b.serving_eligible,false)
            ELSE COALESCE(old.eligible,false)
        END,

        CASE
            WHEN p.purpose='canonicalization'
                THEN ARRAY['CANONICAL_DATA_PRESERVED']
            WHEN i.content_type<>'book'
                THEN COALESCE(
                    old.reason_codes,
                    ARRAY['PENDING_SOURCE_POLICY_REVIEW']
                )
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

        p_version,now()

    FROM content_policy_v1.content_identity i
    LEFT JOIN public.book_service_effective_v3 b
        ON b.content_id=i.content_id
    CROSS JOIN (
        VALUES ('canonicalization'),('enrichment'),
               ('embedding'),('relation_build'),('serving')
    ) p(purpose)
    LEFT JOIN content_policy_v1.content_eligibility old
        ON old.content_id=i.content_id
        AND old.purpose=p.purpose
        AND old.policy_version=p_version

    ON CONFLICT (content_id,purpose,policy_version)
    DO UPDATE SET
        eligible=EXCLUDED.eligible,
        reason_codes=EXCLUDED.reason_codes,
        evaluated_at=EXCLUDED.evaluated_at
    WHERE (dst.eligible,dst.reason_codes)
        IS DISTINCT FROM
          (EXCLUDED.eligible,EXCLUDED.reason_codes);

    GET DIAGNOSTICS n_eligibility=ROW_COUNT;

    INSERT INTO content_policy_v1.topic_owner AS dst
    SELECT topic_id,content_id,release_id
    FROM enrichment.active_topics
    ON CONFLICT (topic_id) DO UPDATE
    SET content_id=EXCLUDED.content_id,
        release_id=EXCLUDED.release_id
    WHERE (dst.content_id,dst.release_id)
        IS DISTINCT FROM
          (EXCLUDED.content_id,EXCLUDED.release_id);

    GET DIAGNOSTICS n_topic_upsert=ROW_COUNT;

    DELETE FROM content_policy_v1.topic_owner o
    WHERE NOT EXISTS (
        SELECT 1 FROM enrichment.active_topics t
        WHERE t.topic_id=o.topic_id
    );

    GET DIAGNOSTICS n_topic_delete=ROW_COUNT;

    CREATE TEMP TABLE desired_blocked_nodes
    ON COMMIT DROP AS

    SELECT 'content:'||i.content_id AS node_key,
           i.content_id AS owner_content_id,
           'CONTENT'::text AS node_type
    FROM content_policy_v1.content_identity i
    WHERE NOT content_policy_v1.is_eligible_at(
        i.content_id,'serving',p_version
    )

    UNION ALL

    SELECT 'topic:'||t.topic_id,
           t.content_id,'TOPIC'::text
    FROM content_policy_v1.topic_owner t
    WHERE NOT content_policy_v1.is_eligible_at(
        t.content_id,'serving',p_version
    );

    ALTER TABLE desired_blocked_nodes
    ADD PRIMARY KEY(node_key);

    INSERT INTO content_policy_v1.blocked_node AS dst
    SELECT * FROM desired_blocked_nodes
    ON CONFLICT (node_key) DO UPDATE
    SET owner_content_id=EXCLUDED.owner_content_id,
        node_type=EXCLUDED.node_type
    WHERE (dst.owner_content_id,dst.node_type)
        IS DISTINCT FROM
          (EXCLUDED.owner_content_id,EXCLUDED.node_type);

    GET DIAGNOSTICS n_block_upsert=ROW_COUNT;

    DELETE FROM content_policy_v1.blocked_node b
    WHERE NOT EXISTS (
        SELECT 1 FROM desired_blocked_nodes d
        WHERE d.node_key=b.node_key
    );

    GET DIAGNOSTICS n_block_delete=ROW_COUNT;

    DROP TABLE desired_blocked_nodes;

    result := jsonb_build_object(
        'identity_upsert',n_identity,
        'eligibility_upsert',n_eligibility,
        'topic_upsert',n_topic_upsert,
        'topic_delete',n_topic_delete,
        'blocked_upsert',n_block_upsert,
        'blocked_delete',n_block_delete
    );

    INSERT INTO content_policy_v1.refresh_log(
        policy_version,changes
    )
    VALUES (p_version,result);

    RETURN result;
END;
$$;

\echo === First refresh ===

SELECT jsonb_pretty(
    content_policy_v1.refresh_staged_policy(
        'content-eligibility-v1'
    )
);

\echo === Second refresh / idempotency ===

SELECT jsonb_pretty(
    content_policy_v1.refresh_staged_policy(
        'content-eligibility-v1'
    )
);

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM content_policy_v1.refresh_log l
        CROSS JOIN LATERAL jsonb_each_text(l.changes) c
        WHERE c.value::bigint<>0
    ) THEN
        RAISE EXCEPTION 'Unexpected change from frozen baseline';
    END IF;

    IF EXISTS (
        SELECT 1 FROM content_policy_v1.release
        WHERE status='ACTIVE'
    ) THEN
        RAISE EXCEPTION 'Unexpected policy activation';
    END IF;
END $$;

\echo === Final counts ===

SELECT 'identity' AS item,count(*)
FROM content_policy_v1.content_identity
UNION ALL
SELECT 'eligibility',count(*)
FROM content_policy_v1.content_eligibility
UNION ALL
SELECT 'topic_owner',count(*)
FROM content_policy_v1.topic_owner
UNION ALL
SELECT 'blocked_node',count(*)
FROM content_policy_v1.blocked_node
UNION ALL
SELECT 'refresh_log',count(*)
FROM content_policy_v1.refresh_log;

COMMIT;

\echo === R06-E-6 STAGED REFRESH PASS ===
