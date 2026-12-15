-- Publish incremental era mappings to the serving tables (psql -v apply=on|off).

\set ON_ERROR_STOP on

BEGIN ISOLATION LEVEL REPEATABLE READ;

SET LOCAL max_parallel_workers_per_gather = 0;
SET LOCAL work_mem = '64MB';
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '180s';

\echo '=== 1. 작업 잠금 및 기존 스냅샷 ==='

DO $$
BEGIN
    IF NOT pg_try_advisory_xact_lock(
        hashtext('era-incremental-v1')
    ) THEN
        RAISE EXCEPTION 'Era Worker 실행 중';
    END IF;
END
$$;

CREATE TEMP TABLE before_era AS
SELECT *
FROM serving_integration_v1.era_v3;

CREATE TEMP TABLE before_pairs AS
SELECT *
FROM serving_integration_v1.content_era_pair_v3;

CREATE UNIQUE INDEX ON before_pairs (
    source_key, target_key
);

CREATE TEMP TABLE before_decisions AS
SELECT *
FROM serving_integration_v1.event_v1;

CREATE TEMP TABLE mapped_settings AS
SELECT *
FROM enrichment.active_era_incremental_v1
WHERE mapping_status = 'MAPPED';

\echo '=== 기존 기준점 ==='

SELECT
    (SELECT COUNT(*) FROM before_era) AS era_nodes,
    (SELECT COUNT(*) FROM before_pairs) AS era_pairs,
    (SELECT COUNT(*) FROM mapped_settings) AS mapped;

\echo '=== 2. 신규 서비스 시대 노드 적재 ==='

INSERT INTO serving_integration_v1.era_node_candidate_v2 (
    era_code,
    canonical_label,
    era_kind,
    start_year,
    end_year_exclusive,
    precision,
    parent_era_code,
    interval_basis,
    range_policy,
    original_wikidata_qid,
    wikidata_qid_candidate,
    qid_status,
    year_range_filter_candidate,
    approximate_range_filter_candidate,
    source_layer,
    base_evidence,
    historical_evidence,
    display_label_ko,
    temporal_conflict_eligible,
    service_activated
)
SELECT
    d.era_code,
    d.canonical_label,
    d.era_kind,
    d.start_year,
    d.end_year_exclusive,
    d.precision,
    d.parent_era_code,
    d.interval_basis,
    'BASE_PRESERVED',
    d.wikidata_qid,
    NULL,
    NULL,
    d.precision IN ('YEAR', 'DECADE', 'CENTURY'),
    true,
    'BASE_PRESERVED',
    to_jsonb(d) || jsonb_build_object(
        'policy_version', 'era-dictionary-v1.3',
        'incremental', true
    ),
    NULL,
    d.canonical_label,
    false,
    false
FROM enrichment.era_incremental_node_v1 n
CROSS JOIN LATERAL jsonb_populate_record(
    NULL::dictionary_v2.era_node_v1,
    n.payload
) d
LEFT JOIN before_era b
    ON b.era_code = d.era_code
WHERE b.era_code IS NULL
ON CONFLICT (era_code) DO NOTHING;

\echo '=== 3. 전체 증분 매핑 참조 검증 ==='

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM mapped_settings m
        LEFT JOIN serving_integration_v1.era_v3 e
            ON e.era_code = m.era_code
        WHERE e.era_code IS NULL
    ) THEN
        RAISE EXCEPTION '서비스 시대 노드 참조 누락';
    END IF;
END
$$;

\echo '=== 4. 신규 콘텐츠-시대 관계 준비 ==='

CREATE TEMP TABLE delta_pairs AS
SELECT
    c.content_key AS source_key,
    e.era_key AS target_key,
    m.content_id,
    c.content_type,
    m.era_code,
    COUNT(*)::bigint AS evidence_count,
    jsonb_agg(
        DISTINCT m.payload->>'evidence_source'
    ) FILTER (
        WHERE m.payload->>'evidence_source' IS NOT NULL
    ) AS evidence_sources,
    bool_or(m.role_filter_eligible) AS mapping_filter_candidate,
    jsonb_agg(
        jsonb_build_object(
            'setting_id', m.setting_id,
            'release_id', m.release_id,
            'run_id', m.run_id,
            'policy_hash', m.policy_hash,
            'content_role', m.content_role,
            'graph_relation_type', m.graph_relation_type,
            'mapping_method', m.payload->>'mapping_method',
            'mapping_assumption', m.payload->'mapping_assumption',
            'original_label', m.payload->>'original_label',
            'evidence_source', m.payload->>'evidence_source',
            'evidence_quote', m.payload->>'evidence_quote',
            'source_url', m.payload->>'source_url'
        )
        ORDER BY m.setting_id
    ) AS evidence
FROM mapped_settings m
JOIN serving_v1.content c
    ON c.content_id = m.content_id
JOIN serving_integration_v1.era_v3 e
    ON e.era_code = m.era_code
LEFT JOIN before_pairs b
    ON b.content_id = m.content_id
   AND b.era_code = m.era_code
LEFT JOIN before_decisions d
    ON d.source_key = c.content_key
   AND d.target_key = e.era_key
WHERE b.source_key IS NULL
  AND d.source_key IS NULL
  AND content_policy_v1.is_eligible(m.content_id, 'serving')
GROUP BY
    c.content_key,
    e.era_key,
    m.content_id,
    c.content_type,
    m.era_code;

SELECT
    content_type,
    COUNT(*) AS new_pairs,
    SUM(evidence_count) AS settings
FROM delta_pairs
GROUP BY 1
ORDER BY 1;

\echo '=== 5. 기존 판정 및 서비스 제외 대상 ==='

WITH pairs AS (
    SELECT DISTINCT content_id, era_code
    FROM mapped_settings
)
SELECT
    COUNT(*) AS mapped_pairs,
    COUNT(*) FILTER (
        WHERE b.source_key IS NOT NULL
    ) AS existing_pairs,
    COUNT(*) FILTER (
        WHERE b.source_key IS NULL
          AND p.source_key IS NOT NULL
    ) AS new_service_pairs,
    COUNT(*) FILTER (
        WHERE b.source_key IS NULL
          AND p.source_key IS NULL
    ) AS held_or_unavailable
FROM pairs m
LEFT JOIN before_pairs b
    ON b.content_id = m.content_id
   AND b.era_code = m.era_code
LEFT JOIN delta_pairs p
    ON p.content_id = m.content_id
   AND p.era_code = m.era_code;

\echo '=== 6. SECONDARY 관계 적재 ==='

INSERT INTO serving_integration_v1.event_v1 (
    review_id,
    source_key,
    target_key,
    era_code,
    tier,
    setting_status,
    decision_source,
    existing_pair,
    era_association_filter_eligible,
    setting_filter_eligible,
    graph_export_eligible,
    rag_text_eligible,
    traversal_eligible,
    evidence_count,
    evidence_sources,
    decision
)
SELECT
    'ERA-INC-' || md5(
        p.source_key || '|' || p.target_key
    ),
    p.source_key,
    p.target_key,
    p.era_code,
    'SECONDARY',
    'HOLD',
    'INCREMENTAL_RULE_V13',
    false,
    true,
    false,
    true,
    true,
    false,
    p.evidence_count,
    COALESCE(p.evidence_sources, '[]'::jsonb),
    jsonb_build_object(
        'policy_version', 'era-dictionary-v1.3',
        'build_id', 'era-serving-v13-20261203-01',
        'tier', 'SECONDARY',
        'setting_status', 'HOLD',
        'decision_source', 'INCREMENTAL_RULE_V13',
        'existing_pair', false,
        'association', 'PROVISIONAL',
        'mapping_filter_candidate',
            p.mapping_filter_candidate,
        'era_association_filter_eligible', true,
        'setting_filter_eligible', false,
        'graph_export_eligible', true,
        'rag_text_eligible', true,
        'traversal_eligible', false,
        'soft_suppressed', false,
        'reason', 'Rule-mapped incremental era evidence',
        'evidence', p.evidence
    )
FROM delta_pairs p
ON CONFLICT (source_key, target_key) DO NOTHING;

\echo '=== 7. 서비스 결과 스냅샷 ==='

CREATE TEMP TABLE after_era AS
SELECT *
FROM serving_integration_v1.era_v3;

CREATE TEMP TABLE after_pairs AS
SELECT *
FROM serving_integration_v1.content_era_pair_v3;

CREATE UNIQUE INDEX ON after_pairs (
    source_key, target_key
);

\echo '=== 8. 기존 데이터 및 신규 관계 검증 ==='

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM before_era b
        LEFT JOIN after_era a
            ON a.era_code = b.era_code
        WHERE to_jsonb(a) IS DISTINCT FROM to_jsonb(b)
    ) THEN
        RAISE EXCEPTION '기존 서비스 시대 노드 변경';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM before_pairs b
        LEFT JOIN after_pairs a
            ON a.source_key = b.source_key
           AND a.target_key = b.target_key
        WHERE to_jsonb(a) IS DISTINCT FROM to_jsonb(b)
    ) THEN
        RAISE EXCEPTION '기존 시대 관계 변경';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM before_decisions b
        LEFT JOIN serving_integration_v1.event_v1 a
            ON a.source_key = b.source_key
           AND a.target_key = b.target_key
        WHERE to_jsonb(a) IS DISTINCT FROM to_jsonb(b)
    ) THEN
        RAISE EXCEPTION '기존 판정 변경';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM delta_pairs p
        LEFT JOIN after_pairs a
            ON a.source_key = p.source_key
           AND a.target_key = p.target_key
        WHERE a.source_key IS NULL
           OR a.tier IS DISTINCT FROM 'SECONDARY'
           OR a.setting_filter_eligible IS DISTINCT FROM false
           OR a.traversal_eligible IS DISTINCT FROM false
           OR a.graph_export_eligible IS DISTINCT FROM true
           OR a.rag_text_eligible IS DISTINCT FROM true
    ) THEN
        RAISE EXCEPTION '신규 관계 적재 또는 정책 오류';
    END IF;

    IF (
        SELECT COUNT(*) FROM after_pairs
    ) <> (
        SELECT COUNT(*) FROM before_pairs
    ) + (
        SELECT COUNT(*) FROM delta_pairs
    ) THEN
        RAISE EXCEPTION '시대 관계 증가량 불일치';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM after_pairs p
        LEFT JOIN after_era e
            ON e.era_code = p.era_code
        WHERE e.era_code IS NULL
    ) THEN
        RAISE EXCEPTION '시대 관계 대상 노드 누락';
    END IF;
END
$$;

\echo '=== 9. 최종 결과 ==='

SELECT
    'ERA_NODE' AS item,
    (SELECT COUNT(*) FROM before_era) AS before,
    (SELECT COUNT(*) FROM after_era) AS after,
    (SELECT COUNT(*) FROM after_era)
        - (SELECT COUNT(*) FROM before_era) AS added

UNION ALL

SELECT
    'CONTENT_ERA',
    (SELECT COUNT(*) FROM before_pairs),
    (SELECT COUNT(*) FROM after_pairs),
    (SELECT COUNT(*) FROM after_pairs)
        - (SELECT COUNT(*) FROM before_pairs)

UNION ALL

SELECT
    'EXPORT_ELIGIBLE',
    (SELECT COUNT(*) FROM before_pairs
        WHERE graph_export_eligible),
    (SELECT COUNT(*) FROM after_pairs
        WHERE graph_export_eligible),
    (SELECT COUNT(*) FROM after_pairs
        WHERE graph_export_eligible)
        - (SELECT COUNT(*) FROM before_pairs
            WHERE graph_export_eligible)

UNION ALL

SELECT
    'SETTING_FILTER',
    (SELECT COUNT(*) FROM before_pairs
        WHERE setting_filter_eligible),
    (SELECT COUNT(*) FROM after_pairs
        WHERE setting_filter_eligible),
    (SELECT COUNT(*) FROM after_pairs
        WHERE setting_filter_eligible)
        - (SELECT COUNT(*) FROM before_pairs
            WHERE setting_filter_eligible);

\echo '=== 10. 신규 관계 등급 ==='

SELECT
    a.content_type,
    a.tier,
    COUNT(*) AS pairs
FROM after_pairs a
JOIN delta_pairs p
    ON p.source_key = a.source_key
   AND p.target_key = a.target_key
GROUP BY 1, 2
ORDER BY 1, 2;

\echo '=== 11. 기존 보존 검증 PASS ==='

\if :apply
COMMIT;
\echo '=== ERA SERVING COMMIT ==='
\else
ROLLBACK;
\echo '=== ERA SERVING DRY RUN ROLLBACK ==='
\endif

