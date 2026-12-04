
\pset pager off
\timing on

BEGIN ISOLATION LEVEL REPEATABLE READ;

SET LOCAL max_parallel_workers_per_gather = 0;
SET LOCAL statement_timeout = 0;
SET LOCAL work_mem = '64MB';

-- 기존 릴리스 확인

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM dictionary_quality_v1.active_mapping
        WHERE release_id = 'c2241a90dba36274'
    )
    OR EXISTS (
        SELECT 1
        FROM dictionary_quality_v1.active_mapping
        WHERE release_id <> 'c2241a90dba36274'
    )
    THEN
        RAISE EXCEPTION 'Active release mismatch';
    END IF;
END
$$;


-- 기존 스냅샷이 있으면 덮어쓰지 않음

CREATE SCHEMA ranking_snapshot_c2241a90_v1;

SET LOCAL search_path =
    ranking_snapshot_c2241a90_v1, public;


\echo '=== 1. 릴리스 및 토픽 상태 고정 ==='

CREATE TABLE release AS
SELECT *
FROM dictionary_quality_v1.release
WHERE release_id = 'c2241a90dba36274';

CREATE TABLE identity_mapping AS
SELECT *
FROM dictionary_quality_v1.active_mapping;

CREATE TABLE role_override AS
SELECT *
FROM dictionary_quality_v1.active_role_override;

CREATE TABLE access_policy AS
SELECT *
FROM dictionary_quality_v1.active_access_policy;

CREATE TABLE topic_release AS
SELECT
    release_id,
    content_id,
    input_id,
    run_id,
    published_at
FROM enrichment.content_release
WHERE is_current;

CREATE INDEX ON topic_release (content_id);


\echo '=== 2. 서비스 그래프 스냅샷 ==='

CREATE TABLE node AS
SELECT *
FROM serving_v2.node;

CREATE UNIQUE INDEX ON node (node_key);

CREATE TABLE edge AS
SELECT *
FROM serving_v2.edge;

CREATE UNIQUE INDEX ON edge (edge_key);

CREATE INDEX ON edge
    (edge_group, source_key);

CREATE INDEX ON edge
    (edge_group, target_key);

CREATE INDEX ON edge
    (source_key, target_key);


\echo '=== 3. 작품 메타데이터 고정 ==='

CREATE TABLE content AS
SELECT
    n.node_key AS content_key,
    c.content_id,
    LOWER(c.content_type::text) AS media,
    c.title,
    c.original_title,
    c.release_year
FROM node n
JOIN public.content c
    ON n.node_key = 'content:' || c.content_id::text
WHERE LOWER(c.content_type::text)
    IN ('movie', 'tv', 'book');

CREATE UNIQUE INDEX ON content (content_id);
CREATE UNIQUE INDEX ON content (content_key);
CREATE INDEX ON content (media);


\echo '=== 4. 대표 개념 및 유효 역할 ==='

CREATE TABLE concept AS
SELECT
    n.node_key AS concept_key,
    SUBSTRING(n.node_key FROM 9) AS concept_id,
    n.display_label AS label,

    COALESCE(
        o.new_role::text,
        r.search_role::text
    ) AS search_role,

    p.action AS access_action

FROM node n

LEFT JOIN dictionary_v2.v_concept_role_catalogue_v1 r
    ON r.concept_id =
       SUBSTRING(n.node_key FROM 9)

LEFT JOIN role_override o
    ON o.concept_id =
       SUBSTRING(n.node_key FROM 9)

LEFT JOIN access_policy p
    ON p.concept_id =
       SUBSTRING(n.node_key FROM 9)

WHERE n.node_key LIKE 'concept:%';

CREATE UNIQUE INDEX ON concept (concept_id);
CREATE UNIQUE INDEX ON concept (concept_key);


\echo '=== 5. 일반 추천용 TOPIC 멤버십 ==='

CREATE TABLE membership AS
SELECT DISTINCT
    c.content_id,
    c.media,
    k.concept_id

FROM edge e

JOIN content c
    ON c.content_key = e.source_key

JOIN concept k
    ON k.concept_key = e.target_key

WHERE e.edge_group = 'CONTENT_CONCEPT'
  AND e.general_semantic_eligible
  AND k.search_role = 'TOPIC'
  AND k.access_action IS NULL;

CREATE UNIQUE INDEX ON membership
    (content_id, concept_id);

CREATE INDEX ON membership
    (media, concept_id, content_id);

CREATE INDEX ON membership
    (concept_id, content_id);


\echo '=== 6. 매체별 DF 분모 계산 ==='

CREATE TABLE media_population AS

SELECT
    c.media,

    COUNT(*) AS total_contents,

    COUNT(m.content_id) AS eligible_contents

FROM content c

LEFT JOIN (
    SELECT DISTINCT content_id
    FROM membership
) m USING (content_id)

GROUP BY c.media;

CREATE UNIQUE INDEX ON media_population (media);

TABLE media_population;


\echo '=== 7. 매체별 DF 및 IDF 계산 ==='

CREATE TABLE concept_df AS

WITH df AS (
    SELECT
        media,
        concept_id,
        COUNT(*) AS df
    FROM membership
    GROUP BY media, concept_id
)

SELECT
    k.concept_id,
    k.label,
    p.media,

    p.eligible_contents AS n,

    COALESCE(d.df, 0) AS df,

    CASE
        WHEN p.eligible_contents > 0 THEN
            LN(
                (p.eligible_contents + 1)::double precision
                /
                (COALESCE(d.df, 0) + 1)
            )
    END AS idf

FROM concept k

CROSS JOIN media_population p

LEFT JOIN df d
    ON d.concept_id = k.concept_id
    AND d.media = p.media

WHERE k.search_role = 'TOPIC'
  AND k.access_action IS NULL;

CREATE UNIQUE INDEX ON concept_df
    (concept_id, media);

CREATE INDEX ON concept_df
    (media, df DESC);


ANALYZE node;
ANALYZE edge;
ANALYZE content;
ANALYZE concept;
ANALYZE membership;
ANALYZE concept_df;

