BEGIN;

SET LOCAL statement_timeout='300s';
SET LOCAL max_parallel_workers_per_gather=0;

CREATE VIEW content_policy_v1.embedding_topics AS
SELECT t.*
FROM enrichment.active_topics t
JOIN content_policy_v1.topic_owner o
  ON o.topic_id=t.topic_id
 AND o.content_id=t.content_id
 AND o.release_id=t.release_id
WHERE content_policy_v1.is_eligible(
    t.content_id,'embedding'
);

CREATE VIEW content_policy_v1.relation_topics AS
SELECT t.*
FROM enrichment.active_topics t
JOIN content_policy_v1.topic_owner o
  ON o.topic_id=t.topic_id
 AND o.content_id=t.content_id
 AND o.release_id=t.release_id
WHERE content_policy_v1.is_eligible(
    t.content_id,'relation_build'
);

CREATE VIEW content_policy_v1.relation_contents AS
SELECT i.*
FROM content_policy_v1.content_identity i
WHERE content_policy_v1.is_eligible(
    i.content_id,'relation_build'
);

CREATE FUNCTION content_policy_v1.is_relation_pair_eligible(
    p_source bigint,
    p_target bigint
)
RETURNS boolean
LANGUAGE sql STABLE
AS $$
    SELECT COALESCE(
        content_policy_v1.is_eligible(
            p_source,'relation_build'
        )
        AND content_policy_v1.is_eligible(
            p_target,'relation_build'
        ),false
    );
$$;

\echo === 1. Embedding input scope ===

SELECT content_type,
       count(*) AS topics,
       count(DISTINCT content_id) AS contents
FROM content_policy_v1.embedding_topics
GROUP BY content_type
ORDER BY content_type;

\echo === 2. Relation input scope ===

SELECT content_type,
       count(*) AS topics,
       count(DISTINCT content_id) AS contents
FROM content_policy_v1.relation_topics
GROUP BY content_type
ORDER BY content_type;

\echo === 3. Eligible content scope ===

SELECT content_type,count(*) AS contents
FROM content_policy_v1.relation_contents
GROUP BY content_type
ORDER BY content_type;

\echo === 4. Input policy checks ===

CREATE TEMP TABLE pipeline_checks AS

SELECT 'INELIGIBLE_EMBEDDING_TOPIC' AS check_name,
       count(*) AS violations
FROM content_policy_v1.embedding_topics
WHERE NOT content_policy_v1.is_eligible(
    content_id,'embedding'
)

UNION ALL

SELECT 'INELIGIBLE_RELATION_TOPIC',count(*)
FROM content_policy_v1.relation_topics
WHERE NOT content_policy_v1.is_eligible(
    content_id,'relation_build'
)

UNION ALL

SELECT 'DUPLICATE_EMBEDDING_TOPIC',
       count(*)-count(DISTINCT topic_id)
FROM content_policy_v1.embedding_topics

UNION ALL

SELECT 'DUPLICATE_RELATION_TOPIC',
       count(*)-count(DISTINCT topic_id)
FROM content_policy_v1.relation_topics

UNION ALL

SELECT 'EMBEDDING_SCOPE_DIFF',count(*)
FROM (
    SELECT topic_id
    FROM enrichment.active_topics
    WHERE content_policy_v1.is_eligible(
        content_id,'embedding'
    )
    EXCEPT
    SELECT topic_id
    FROM content_policy_v1.embedding_topics
) d

UNION ALL

SELECT 'RELATION_SCOPE_DIFF',count(*)
FROM (
    SELECT topic_id
    FROM enrichment.active_topics
    WHERE content_policy_v1.is_eligible(
        content_id,'relation_build'
    )
    EXCEPT
    SELECT topic_id
    FROM content_policy_v1.relation_topics
) d

UNION ALL

SELECT 'UNKNOWN_PAIR_ALLOWED',
       content_policy_v1.is_relation_pair_eligible(
           -1,-2
       )::integer;

TABLE pipeline_checks;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pipeline_checks
        WHERE violations<>0
    ) THEN
        RAISE EXCEPTION 'Pipeline input policy check failed';
    END IF;
END $$;

\echo === 5. Policy filtering impact ===

SELECT
    (SELECT count(*)
     FROM enrichment.active_topics) AS original_topics,

    (SELECT count(*)
     FROM content_policy_v1.embedding_topics)
        AS embedding_eligible,

    (SELECT count(*)
     FROM content_policy_v1.relation_topics)
        AS relation_eligible;

COMMIT;

\echo === R07-G-3 PIPELINE INPUT CONTRACT PASS ===
