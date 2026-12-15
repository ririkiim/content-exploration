
-- 비교 결과 스키마 통일

CREATE TEMP TABLE evaluation_results AS

SELECT
    experiment,
    seed_id,
    content_id,
    content_type,
    rank,
    candidate_count,
    src_count,
    dst_count,
    exact_paths,
    semantic_paths,
    contribution_count,
    hub_contributions,
    hub_only,
    score,
    reasons,
    NULL::text[] AS topic_reasons,
    NULL::bigint AS keyword_rank,
    NULL::bigint AS topic_rank

FROM baseline_ranked

UNION ALL

SELECT
    'V11_KEYWORD',
    seed_id,
    content_id,
    content_type,
    rank,
    candidate_count,
    src_count,
    dst_count,
    exact_paths,
    semantic_paths,
    contribution_count,
    hub_contributions,
    hub_only,
    score,
    reasons,
    NULL::text[],
    rank,
    NULL::bigint

FROM v11_keyword_ranked

UNION ALL

SELECT
    'V11_RRF',
    seed_id,
    content_id,
    content_type,
    rank,
    candidate_count,
    src_count,
    dst_count,
    exact_paths,
    semantic_paths,
    contribution_count,
    hub_contributions,
    hub_only,
    score,
    reasons,
    topic_reasons,
    keyword_rank,
    topic_rank

FROM fused_ranked;


-- 실험 무결성 확인

DO $$
BEGIN

    IF EXISTS (
        SELECT 1
        FROM v11_contributions
        GROUP BY seed_id, content_id, src
        HAVING COUNT(*) > 1
    ) THEN
        RAISE EXCEPTION 'Duplicate source contribution';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM v11_contributions
        GROUP BY seed_id, content_id, dst
        HAVING COUNT(*) > 1
    ) THEN
        RAISE EXCEPTION 'Duplicate target contribution';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM evaluation_results
        WHERE seed_id = content_id
    ) THEN
        RAISE EXCEPTION 'Self recommendation';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM evaluation_results
        GROUP BY experiment, seed_id, content_id
        HAVING COUNT(*) > 1
    ) THEN
        RAISE EXCEPTION 'Duplicate recommendation';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM v11_keyword_ranked
        WHERE hub_only
    ) THEN
        RAISE EXCEPTION 'Hub-only recommendation';
    END IF;

END
$$;


-- 실험 manifest

SELECT jsonb_build_object(
    'record_type', 'manifest',
    'snapshot', (SELECT payload FROM manifest),
    'config', (SELECT to_jsonb(c) FROM ranking_config c),
    'seed_count', (SELECT COUNT(*) FROM eval_seeds),
    'keyword_paths', (SELECT COUNT(*) FROM ranking_paths),
    'topic_paths', (SELECT COUNT(*) FROM topic_paths),
    'validation_passed', true
);


-- 평가 시드

SELECT jsonb_build_object(
    'record_type', 'seed',
    'seed_id', s.content_id,
    'title', s.title,
    'media', s.media,

    'keyword_count', (
        SELECT COUNT(*)
        FROM seed_concepts c
        WHERE c.seed_id = s.content_id
    ),

    'topic_count', (
        SELECT COUNT(*)
        FROM topic_membership t
        WHERE t.content_id = s.content_id
    )
)

FROM eval_seeds s
ORDER BY s.content_id;


-- 후보가 0개인 매체도 평가에 포함

WITH expected AS (

    SELECT
        s.content_id AS seed_id,
        s.media AS source_media,
        s.title AS seed_title,
        e.experiment,
        m.content_type

    FROM eval_seeds s

    CROSS JOIN (
        VALUES
            ('A_COMBINED'),
            ('V1_CANDIDATE'),
            ('V11_KEYWORD'),
            ('V11_RRF')
    ) e(experiment)

    CROSS JOIN (
        VALUES
            ('movie'),
            ('tv'),
            ('book')
    ) m(content_type)
)

SELECT jsonb_build_object(
    'record_type', 'group',
    'seed_id', g.seed_id,
    'seed_title', g.seed_title,
    'source_media', g.source_media,
    'target_media', g.content_type,
    'experiment', g.experiment,
    'candidate_count', COALESCE(r.candidate_count, 0)
)

FROM expected g

LEFT JOIN evaluation_results r
    ON r.seed_id = g.seed_id
    AND r.content_type = g.content_type
    AND r.experiment = g.experiment
    AND r.rank = 1

ORDER BY
    g.seed_id, g.experiment, g.content_type;


-- TOP 20 전체 근거 저장
-- 개인화 후보군 K=4/10/20 분석에도 사용 가능

SELECT
    to_jsonb(r)
    ||
    jsonb_build_object(
        'record_type', 'result',
        'seed_title', s.title,
        'source_media', s.media,
        'title', c.title
    )

FROM evaluation_results r

JOIN eval_seeds s
    ON s.content_id = r.seed_id

JOIN content c
    ON c.content_id = r.content_id

WHERE r.rank <= 20

ORDER BY
    r.seed_id,
    r.experiment,
    r.content_type,
    r.rank;

ROLLBACK;

