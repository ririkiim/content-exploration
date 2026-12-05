\pset pager off
\timing on

BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;

SET LOCAL statement_timeout = '30s';


-- 1. 기존 후보 뷰 정의

\echo '=== 원본 후보 뷰 정의 ==='

SELECT pg_get_viewdef(
    'enrichment.v_current_topic_semantic_candidates_v1'::regclass,
    true
);


-- 2. 적용된 정책과 스냅샷

\echo '=== 후보 선정 정책 ==='

SELECT
    snapshot_id,
    ranking_rule_version,
    score_band,
    selected_for_service,
    relation_accepted,
    COUNT(*) AS relations

FROM serving_v1.topic_relation

GROUP BY 1, 2, 3, 4, 5

ORDER BY 1, 2, 3, 4, 5;


-- 3. 순위별 CE 점수 분포

\echo '=== 순위별 점수 분포 ==='

SELECT
    source_topic_rank,

    COUNT(*) AS relations,

    ROUND(MIN(score)::numeric, 4)
        AS min_score,

    ROUND(
        percentile_cont(0.25)
        WITHIN GROUP (ORDER BY score)::numeric,
        4
    ) AS p25,

    ROUND(
        percentile_cont(0.5)
        WITHIN GROUP (ORDER BY score)::numeric,
        4
    ) AS median_score,

    ROUND(
        percentile_cont(0.75)
        WITHIN GROUP (ORDER BY score)::numeric,
        4
    ) AS p75,

    ROUND(MAX(score)::numeric, 4)
        AS max_score,

    COUNT(*) FILTER (
        WHERE score > 0
    ) AS positive_scores

FROM serving_v1.topic_relation

GROUP BY source_topic_rank

ORDER BY source_topic_rank;


-- 4. 선정 근거의 실제 구조

\echo '=== 후보 선정 근거 샘플 ==='

SELECT
    edge_id,
    source_title,
    target_title,
    source_topic_name,
    target_topic_name,
    score,
    source_topic_rank,
    LEFT(payload::text, 1800) AS payload_preview

FROM serving_v1.topic_relation

ORDER BY score DESC NULLS LAST, edge_id

LIMIT 5;


-- 5. 낮은 점수로 선정된 실제 후보

\echo '=== 낮은 점수 후보 샘플 ==='

SELECT
    edge_id,
    source_title,
    target_title,
    source_topic_name,
    target_topic_name,
    score,
    source_topic_rank,
    LEFT(payload::text, 1800) AS payload_preview

FROM serving_v1.topic_relation

ORDER BY score ASC NULLS LAST, edge_id

LIMIT 5;


ROLLBACK;