
\pset pager off
\timing on

BEGIN ISOLATION LEVEL REPEATABLE READ;

SET LOCAL max_parallel_workers_per_gather = 0;
SET LOCAL statement_timeout = 0;
SET LOCAL work_mem = '64MB';

-- 1. 통합 전후 관계 스냅샷

\echo '=== 관계 스냅샷 생성 ==='

CREATE TEMP TABLE edges AS
SELECT
    'BEFORE'::text AS phase,
    edge_group, source_key, target_key,
    relation_type, score,
    general_semantic_eligible AS semantic,
    semantic_expansion_eligible AS expansion,
    graph_export_eligible AS exported,
    false AS review_veto
FROM dictionary_quality_v1.edge_before_identity

UNION ALL

SELECT
    'AFTER',
    edge_group, source_key, target_key,
    relation_type, score,
    general_semantic_eligible,
    semantic_expansion_eligible,
    graph_export_eligible,
    COALESCE(
        (properties->>'canonical_review_veto')::boolean,
        false
    )
FROM dictionary_quality_v1.edge_effective;


-- 2. 활성 작품-개념 연결

CREATE TEMP TABLE membership AS
SELECT DISTINCT
    e.phase,
    c.content_id,
    LOWER(c.content_type::text) AS media,
    SUBSTRING(e.target_key FROM 9) AS concept_id
FROM edges e
JOIN public.content c
    ON e.source_key = 'content:' || c.content_id::text
WHERE e.edge_group = 'CONTENT_CONCEPT'
  AND e.semantic;

CREATE UNIQUE INDEX ON membership(
    phase, content_id, concept_id
);

CREATE INDEX ON membership(
    phase, concept_id, content_id
);

ANALYZE membership;


-- 3. 매체별 DF 계산

CREATE TEMP TABLE df AS
SELECT
    phase,
    concept_id,
    COUNT(*) FILTER (WHERE media = 'movie') AS movie_df,
    COUNT(*) FILTER (WHERE media = 'tv') AS tv_df,
    COUNT(*) FILTER (WHERE media = 'book') AS book_df,
    COUNT(*) AS total_df
FROM membership
GROUP BY phase, concept_id;


-- 4. 개념 관계 연결 차수

CREATE TEMP TABLE degree AS
WITH relations AS (
    SELECT phase, source_key AS s, target_key AS t
    FROM edges
    WHERE edge_group = 'CONCEPT_RELATION'
      AND expansion

    UNION ALL

    SELECT phase, target_key, source_key
    FROM edges
    WHERE edge_group = 'CONCEPT_RELATION'
      AND expansion
)
SELECT
    phase,
    SUBSTRING(s FROM 9) AS concept_id,
    COUNT(DISTINCT t) AS degree
FROM relations
GROUP BY 1, 2;


-- 5. 전체 키워드 사전 전수 검사

CREATE TEMP TABLE inventory AS
WITH qids AS (
    SELECT
        concept_id,
        COUNT(DISTINCT qid) AS qid_count,
        STRING_AGG(DISTINCT qid, ' | ') AS qids
    FROM dictionary_v2.wikidata_concept_mapping
    GROUP BY concept_id
),
base AS (
    SELECT
        c.concept_id,
        c.concept_label,
        c.concept_status,
        r.search_role AS original_role,
        COALESCE(o.new_role, r.search_role) AS effective_role,
        COALESCE(m.canonical_concept_id, c.concept_id)
            AS effective_id,
        COALESCE(m.display_label, c.concept_label)
            AS effective_label,
        m.basis,

        COALESCE(b.movie_df, 0) AS before_movie_df,
        COALESCE(b.tv_df, 0) AS before_tv_df,
        COALESCE(b.book_df, 0) AS before_book_df,
        COALESCE(b.total_df, 0) AS before_df,

        COALESCE(a.movie_df, 0) AS after_movie_df,
        COALESCE(a.tv_df, 0) AS after_tv_df,
        COALESCE(a.book_df, 0) AS after_book_df,
        COALESCE(a.total_df, 0) AS after_df,

        COALESCE(bd.degree, 0) AS before_degree,
        COALESCE(ad.degree, 0) AS after_degree,

        COALESCE(q.qid_count, 0) AS qid_count,
        q.qids,

        COUNT(*) OVER (
            PARTITION BY LOWER(BTRIM(c.concept_label))
        ) AS normalized_label_count

    FROM dictionary_v2.concept c

    LEFT JOIN dictionary_v2.v_concept_role_catalogue_v1 r
        ON r.concept_id = c.concept_id

    LEFT JOIN dictionary_quality_v1.active_mapping m
        ON m.concept_id = c.concept_id

    LEFT JOIN dictionary_quality_v1.active_role_override o
        ON o.concept_id = c.concept_id

    LEFT JOIN df b
        ON b.phase = 'BEFORE'
       AND b.concept_id = c.concept_id

    LEFT JOIN df a
        ON a.phase = 'AFTER'
       AND a.concept_id =
           COALESCE(m.canonical_concept_id, c.concept_id)

    LEFT JOIN degree bd
        ON bd.phase = 'BEFORE'
       AND bd.concept_id = c.concept_id

    LEFT JOIN degree ad
        ON ad.phase = 'AFTER'
       AND ad.concept_id =
           COALESCE(m.canonical_concept_id, c.concept_id)

    LEFT JOIN qids q
        ON q.concept_id = c.concept_id
)
SELECT *,
    ARRAY_REMOVE(ARRAY[
        CASE WHEN NULLIF(BTRIM(concept_label), '') IS NULL
             THEN 'EMPTY_LABEL' END,
        CASE WHEN CHAR_LENGTH(BTRIM(concept_label)) = 1
             THEN 'SHORT_LABEL' END,
        CASE WHEN concept_label ~ '^[0-9[:space:][:punct:]]+$'
             THEN 'NUMERIC_OR_SYMBOL' END,
        CASE WHEN CHAR_LENGTH(concept_label) >= 40
             THEN 'LONG_LABEL' END,
        CASE WHEN effective_label !~ '[가-힣]'
             THEN 'NO_KOREAN_LABEL' END,
        CASE WHEN effective_role IS NULL
             THEN 'MISSING_ROLE' END,
        CASE WHEN normalized_label_count > 1
             THEN 'DUPLICATE_LABEL' END,
        CASE WHEN effective_role = 'TOPIC' AND after_df = 0
             THEN 'NO_ACTIVE_MEMBERSHIP' END,
        CASE WHEN effective_role = 'TOPIC' AND after_degree = 0
             THEN 'NO_EXPANSION_RELATION' END,
        CASE WHEN qid_count > 1
             THEN 'MULTIPLE_QIDS' END
    ]::text[], NULL) AS audit_flags
FROM base;


\echo '=== 전체 사전 현황 ==='

SELECT
    COUNT(*) AS raw_concepts,
    COUNT(DISTINCT effective_id) AS effective_concepts,
    COUNT(*) FILTER (
        WHERE concept_id <> effective_id
    ) AS aliases
FROM inventory;


\echo '=== 품질 검사 플래그 ==='

SELECT flag, COUNT(*) AS concepts
FROM inventory
CROSS JOIN LATERAL UNNEST(audit_flags) AS f(flag)
GROUP BY flag
ORDER BY concepts DESC;


-- 6. 개념 관계 감소 원인

CREATE TEMP TABLE relation_delta AS
WITH before_mapped AS (
    SELECT
        COALESCE(
            'concept:' || s.canonical_concept_id,
            e.source_key
        ) AS s,
        COALESCE(
            'concept:' || t.canonical_concept_id,
            e.target_key
        ) AS t,
        e.relation_type,
        e.expansion,
        e.score
    FROM edges e
    LEFT JOIN dictionary_quality_v1.active_mapping s
        ON e.source_key = 'concept:' || s.concept_id
    LEFT JOIN dictionary_quality_v1.active_mapping t
        ON e.target_key = 'concept:' || t.concept_id
    WHERE e.phase = 'BEFORE'
      AND e.edge_group = 'CONCEPT_RELATION'
),
b AS (
    SELECT
        LEAST(s,t) AS s,
        GREATEST(s,t) AS t,
        relation_type,
        COUNT(*) AS before_count,
        COUNT(*) FILTER (WHERE expansion) AS before_active,
        MAX(score) AS before_score
    FROM before_mapped
    GROUP BY 1,2,3
),
a AS (
    SELECT
        LEAST(source_key,target_key) AS s,
        GREATEST(source_key,target_key) AS t,
        relation_type,
        COUNT(*) AS after_count,
        COUNT(*) FILTER (WHERE expansion) AS after_active,
        BOOL_OR(review_veto) AS veto,
        MAX(score) AS after_score
    FROM edges
    WHERE phase = 'AFTER'
      AND edge_group = 'CONCEPT_RELATION'
    GROUP BY 1,2,3
)
SELECT
    s,t,relation_type,
    COALESCE(before_count,0) AS before_count,
    COALESCE(after_count,0) AS after_count,
    COALESCE(before_active,0) AS before_active,
    COALESCE(after_active,0) AS after_active,
    before_score,
    after_score,
    CASE
        WHEN s = t THEN 'IDENTITY_COLLAPSED'
        WHEN a.after_count IS NULL THEN 'REMOVED'
        WHEN b.before_count IS NULL THEN 'ADDED'
        WHEN before_active > 0 AND after_active = 0
         AND EXISTS (
            SELECT 1
            FROM dictionary_quality_v1.active_role_override o
            WHERE 'concept:' || o.concept_id IN (s,t)
         ) THEN 'GENRE_DISABLED'
        WHEN before_active > 0 AND after_active = 0
         AND veto THEN 'REVIEW_VETO'
        WHEN before_active > 0 AND after_active = 0
            THEN 'OTHER_DEACTIVATED'
        WHEN before_active = 0 AND after_active > 0
            THEN 'ACTIVATED'
        WHEN before_count > after_count
            THEN 'DEDUPLICATED'
        ELSE 'UNCHANGED'
    END AS change_type
FROM b
FULL JOIN a USING (s,t,relation_type);


\echo '=== 개념 관계 변화 원인 ==='

SELECT
    change_type,
    COUNT(*) AS pairs,
    SUM(before_count-after_count) AS removed_edges,
    SUM(before_active-after_active) AS removed_active
FROM relation_delta
GROUP BY change_type
ORDER BY pairs DESC;


-- 7. 허브 변화

\echo '=== 통합 후 주요 허브 TOP 30 ==='

SELECT
    i.effective_label,
    d.movie_df,
    d.tv_df,
    d.book_df,
    d.total_df,
    d.movie_df::numeric*d.tv_df
    + d.movie_df::numeric*d.book_df
    + d.tv_df::numeric*d.book_df AS cross_media_support
FROM df d
JOIN inventory i
    ON d.concept_id = i.concept_id
WHERE d.phase = 'AFTER'
ORDER BY cross_media_support DESC
LIMIT 30;


\echo '=== 전체 관계 유형별 변화 ==='

SELECT
    edge_group,
    phase,
    COUNT(*) AS total,
    COUNT(*) FILTER (WHERE semantic) AS semantic,
    COUNT(*) FILTER (WHERE exported) AS exported
FROM edges
GROUP BY 1,2
ORDER BY 1,2;


\echo '=== 개념 공유 근거 수 전후 비교 ==='

SELECT
    phase,
    SUM(movie_df::numeric*tv_df) AS movie_tv,
    SUM(movie_df::numeric*book_df) AS movie_book,
    SUM(tv_df::numeric*book_df) AS tv_book
FROM df
GROUP BY phase;


-- 8. 전체 검사 파일 저장

\copy (SELECT * FROM inventory ORDER BY before_df DESC, concept_id) TO '/tmp/dq_final_audit/concept_inventory.csv' CSV HEADER

\copy (SELECT * FROM df ORDER BY phase,total_df DESC) TO '/tmp/dq_final_audit/concept_df.csv' CSV HEADER

\copy (SELECT * FROM relation_delta ORDER BY change_type,s,t) TO '/tmp/dq_final_audit/relation_delta.csv' CSV HEADER

