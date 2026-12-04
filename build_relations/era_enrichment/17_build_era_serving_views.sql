BEGIN;

SET LOCAL statement_timeout = '120s';
SET LOCAL lock_timeout = '5s';

\pset pager off
\timing on


-- ==========================================
-- 1. 시대 노드 서빙 뷰
-- ==========================================

CREATE VIEW serving_integration_v1.era_v2 AS

WITH base AS (

    SELECT

        n.*,

        COALESCE(
            n.start_year < n.end_year_exclusive,
            false
        ) AS own_range_valid,

        COALESCE(

            n.precision = 'PARENT_ONLY'

            AND p.precision IN (
                'DECADE', 'CENTURY'
            )

            AND p.start_year < p.end_year_exclusive,

            false

        ) AS parent_range_inheritable,

        p.start_year AS parent_start_year,

        p.end_year_exclusive
            AS parent_end_year_exclusive

    FROM serving_integration_v1
        .era_node_candidate_v2 n

    LEFT JOIN serving_integration_v1
        .era_node_candidate_v2 p

        ON p.era_code = n.parent_era_code

)

SELECT

    'era:' || era_code AS era_key,

    era_code,
    canonical_label,
    display_label_ko,

    era_kind,
    precision,
    range_policy,

    parent_era_code,

    start_year,
    end_year_exclusive,

    CASE

        WHEN own_range_valid
            THEN start_year

        WHEN parent_range_inheritable
            THEN parent_start_year

    END AS effective_start_year,

    CASE

        WHEN own_range_valid
            THEN end_year_exclusive

        WHEN parent_range_inheritable
            THEN parent_end_year_exclusive

    END AS effective_end_year_exclusive,

    CASE

        WHEN own_range_valid
            THEN 'OWN'

        WHEN parent_range_inheritable
            THEN 'PARENT'

        ELSE 'NONE'

    END AS effective_interval_basis,

    year_range_filter_candidate
        AND own_range_valid
        AS year_range_filterable,

    approximate_range_filter_candidate

        AND (
            own_range_valid
            OR parent_range_inheritable
        )

        AS approximate_range_filterable,

    temporal_conflict_eligible,

    original_wikidata_qid,
    wikidata_qid_candidate,
    qid_status,

    interval_basis,
    source_layer,

    base_evidence,
    historical_evidence,

    'era-integration-v2-r1'::text
        AS rule_version,

    false AS service_activated

FROM base;


-- ==========================================
-- 2. 작품 - 시대 연결 근거
-- ==========================================

CREATE VIEW serving_integration_v1
    .content_era_v2 AS

SELECT

    'content:' || e.content_id AS source_key,

    n.era_key AS target_key,

    e.content_id,
    e.content_type,

    e.concept_id,
    e.setting_id,
    e.era_code,

    n.canonical_label,
    n.display_label_ko,

    n.era_kind,
    n.precision,
    n.range_policy,

    n.parent_era_code,

    n.start_year,
    n.end_year_exclusive,

    n.effective_start_year,
    n.effective_end_year_exclusive,

    n.effective_interval_basis,

    n.year_range_filterable,
    n.approximate_range_filterable,

    e.content_role,

    e.mapping_status AS status,

    CASE

        WHEN e.source_layer =
            'era_scoped_extension'

            THEN 'SCOPED_CONTEXT_POLICY'

        WHEN e.source_layer =
            'era_global_extension'

            THEN 'CURATED_ALIAS_OR_NUMERIC_RULE'

        ELSE e.source_layer

    END AS status_origin,

    e.mapping_status,
    e.source_layer,

    e.setting_filter_eligible,

    e.era_association_filter_eligible,

    e.bibliographic_noise_risk,

    e.graph_export_eligible,
    e.rag_text_eligible,

    false AS temporal_conflict_eligible,

    false AS traversal_eligible,

    e.evidence,

    n.rule_version,

    false AS service_activated

FROM serving_integration_v1
    .content_era_candidate_v2 e

JOIN serving_integration_v1
    .era_v2 n

    ON n.era_code = e.era_code;


-- ==========================================
-- 3. 작품 - 시대 관계 중복 제거
-- ==========================================

CREATE VIEW serving_integration_v1
    .content_era_pair_v2 AS

SELECT

    content_id,
    content_type,
    era_code,

    source_key,
    target_key,

    display_label_ko,

    COUNT(*) AS evidence_count,

    ARRAY_AGG(
        DISTINCT source_layer
        ORDER BY source_layer
    ) AS evidence_sources,

    ARRAY_AGG(
        DISTINCT mapping_status
        ORDER BY mapping_status
    ) AS mapping_statuses,

    BOOL_OR(
        setting_filter_eligible
    ) AS setting_filter_eligible,

    BOOL_OR(

        era_association_filter_eligible
        AND NOT bibliographic_noise_risk

    ) AS era_association_filter_eligible,

    BOOL_AND(
        bibliographic_noise_risk
    ) AS bibliographic_noise_only,

    BOOL_OR(
        graph_export_eligible
    ) AS graph_export_eligible,

    BOOL_OR(
        rag_text_eligible
    ) AS rag_text_eligible,

    false AS traversal_eligible

FROM serving_integration_v1
    .content_era_v2

GROUP BY

    content_id,
    content_type,
    era_code,

    source_key,
    target_key,

    display_label_ko;


-- ==========================================
-- 4. 시대 간 계층 및 포함 관계
-- ==========================================

CREATE VIEW serving_integration_v1
    .era_relation_v2 AS

WITH original_relations AS (

    SELECT DISTINCT

        child_era_code,

        parent_era_code,

        relation_type,

        hierarchy_filter_eligible,

        'BASE_PRESERVED'::text
            AS source_layer

    FROM serving_v1.era_relation

),

numeric_containment AS (

    SELECT

        c.era_code AS child_era_code,

        p.era_code AS parent_era_code,

        'TEMPORAL_WITHIN'::text
            AS relation_type,

        false AS hierarchy_filter_eligible,

        'NUMERIC_CONTAINMENT'::text
            AS source_layer

    FROM serving_integration_v1.era_v2 c

    JOIN serving_integration_v1.era_v2 p

      ON c.era_code <> p.era_code

     AND c.start_year >= p.start_year

     AND c.end_year_exclusive
            <= p.end_year_exclusive

     AND (

         c.start_year > p.start_year

         OR c.end_year_exclusive
                < p.end_year_exclusive
     )

    WHERE c.precision IN (
        'YEAR', 'DECADE'
    )

      AND p.precision IN (
          'DECADE', 'CENTURY'
      )

      AND NOT EXISTS (

          SELECT 1

          FROM original_relations r

          WHERE r.child_era_code = c.era_code

            AND r.parent_era_code = p.era_code

            AND r.relation_type =
                'TEMPORAL_WITHIN'
      )

),

combined AS (

    SELECT * FROM original_relations

    UNION ALL

    SELECT * FROM numeric_containment

)

SELECT

    'era:' || child_era_code AS source_key,

    'era:' || parent_era_code AS target_key,

    child_era_code,
    parent_era_code,

    relation_type,

    hierarchy_filter_eligible,

    source_layer,

    false AS traversal_eligible,

    'era-integration-v2-r1'::text
        AS rule_version

FROM combined;


-- ==========================================
-- 5. RAG용 시대 정보
-- ==========================================

CREATE VIEW serving_integration_v1
    .era_rag_context_v2 AS

SELECT

    content_id,

    content_type,

    COUNT(*) AS era_count,

    STRING_AGG(

        display_label_ko,

        ', '

        ORDER BY era_code

    ) AS era_labels,

    JSONB_AGG(

        JSONB_BUILD_OBJECT(

            'era_code', era_code,

            'label', display_label_ko,

            'setting_filter_eligible',
                setting_filter_eligible,

            'mapping_statuses',
                mapping_statuses,

            'evidence_sources',
                evidence_sources

        )

        ORDER BY era_code

    ) AS era_context

FROM serving_integration_v1
    .content_era_pair_v2

WHERE rag_text_eligible

GROUP BY content_id, content_type;


-- ==========================================
-- 6. 최종 무결성 검증
-- ==========================================

DO $validation$

BEGIN

    IF (

        SELECT COUNT(*)

        FROM serving_integration_v1.era_v2

    ) <> 208 THEN

        RAISE EXCEPTION
            '시대 노드 수 불일치';

    END IF;


    IF (

        SELECT COUNT(*)

        FROM serving_integration_v1
            .content_era_v2

    ) <> 6632 THEN

        RAISE EXCEPTION
            '시대 연결 근거 행 수 불일치';

    END IF;


    IF (

        SELECT COUNT(*)

        FROM serving_integration_v1
            .content_era_pair_v2

        WHERE graph_export_eligible

    ) <> 3758 THEN

        RAISE EXCEPTION
            '고유 그래프 관계 수 불일치';

    END IF;


    IF EXISTS (

        SELECT 1

        FROM serving_integration_v1.era_v2

        WHERE year_range_filterable

          AND (

              start_year IS NULL

              OR end_year_exclusive IS NULL

              OR start_year >= end_year_exclusive
          )

    ) THEN

        RAISE EXCEPTION
            '잘못된 연도 필터 범위';

    END IF;


    IF EXISTS (

        SELECT 1

        FROM serving_integration_v1
            .content_era_v2

        WHERE source_layer IN (

            'era_global_extension',

            'era_scoped_extension'
        )

        AND (

            setting_filter_eligible

            OR temporal_conflict_eligible

            OR traversal_eligible
        )

    ) THEN

        RAISE EXCEPTION
            '신규 시대 관계의 자동 승격 오류';

    END IF;


    IF EXISTS (

        SELECT 1

        FROM serving_integration_v1
            .content_era_v2 e

        JOIN serving_integration_v1
            .era_suppression_audit_v2 s

          ON s.content_id = e.content_id

         AND s.concept_id = e.concept_id

         AND s.era_code = e.era_code

         AND s.source_layer = e.source_layer

    ) THEN

        RAISE EXCEPTION
            '기존 연결 제한 정책 누락';

    END IF;


    IF EXISTS (

        SELECT 1

        FROM serving_integration_v1
            .era_relation_v2 r

        LEFT JOIN serving_integration_v1
            .era_v2 a

          ON a.era_code = r.child_era_code

        LEFT JOIN serving_integration_v1
            .era_v2 b

          ON b.era_code = r.parent_era_code

        WHERE a.era_code IS NULL

           OR b.era_code IS NULL

           OR r.child_era_code = r.parent_era_code

    ) THEN

        RAISE EXCEPTION
            '시대 관계 endpoint 오류';

    END IF;


    IF (

        SELECT COUNT(*)

        FROM serving_v1.concept_relation

        WHERE block_direct_temporal_hop

    ) <> 119 THEN

        RAISE EXCEPTION
            '기존 시대 차단 수 불일치';

    END IF;


    RAISE NOTICE
        '시대 서빙 최종 무결성 검사 통과';

END;

$validation$;


-- ==========================================
-- 7. 최종 결과 출력
-- ==========================================

\echo '=== 시대 노드 ==='

SELECT

    COUNT(*) AS total_nodes,

    COUNT(*) FILTER (
        WHERE year_range_filterable
    ) AS exact_range_nodes,

    COUNT(*) FILTER (
        WHERE approximate_range_filterable
    ) AS approximate_range_nodes

FROM serving_integration_v1.era_v2;


\echo '=== 작품 - 시대 관계 ==='

SELECT

    content_type,

    COUNT(*) AS all_pairs,

    COUNT(*) FILTER (
        WHERE graph_export_eligible
    ) AS graph_pairs,

    COUNT(*) FILTER (
        WHERE rag_text_eligible
    ) AS rag_pairs,

    COUNT(*) FILTER (
        WHERE setting_filter_eligible
    ) AS setting_pairs,

    COUNT(DISTINCT content_id) FILTER (
        WHERE graph_export_eligible
    ) AS covered_works

FROM serving_integration_v1
    .content_era_pair_v2

GROUP BY content_type

ORDER BY content_type;


\echo '=== 시대 관계 ==='

SELECT

    relation_type,

    source_layer,

    COUNT(*) AS relations

FROM serving_integration_v1
    .era_relation_v2

GROUP BY relation_type, source_layer

ORDER BY relation_type, source_layer;


\echo '=== RAG 시대 정보 ==='

SELECT

    content_type,

    COUNT(*) AS works,

    SUM(era_count) AS era_pairs

FROM serving_integration_v1
    .era_rag_context_v2

GROUP BY content_type

ORDER BY content_type;


\echo '=== 주요 역사 시대별 연결 작품 ==='

SELECT

    n.display_label_ko,

    n.start_year,

    n.end_year_exclusive,

    COUNT(*) FILTER (
        WHERE e.content_type = 'movie'
    ) AS movies,

    COUNT(*) FILTER (
        WHERE e.content_type = 'tv'
    ) AS tv,

    COUNT(*) FILTER (
        WHERE e.content_type = 'book'
    ) AS books

FROM serving_integration_v1.era_v2 n

LEFT JOIN serving_integration_v1
    .content_era_pair_v2 e

    ON e.era_code = n.era_code

   AND e.graph_export_eligible

WHERE n.era_code IN (

    'JOSEON',

    'GORYEO',

    'SILLA',

    'THREE_KINGDOMS_KOREA',

    'KOREAN_WAR',

    'WW1',

    'WW2',

    'INDUSTRIAL_REVOLUTION',

    'FRENCH_REVOLUTION',

    'APRIL_REVOLUTION_KOREA'

)

GROUP BY

    n.era_code,

    n.display_label_ko,

    n.start_year,

    n.end_year_exclusive

ORDER BY n.era_code;


COMMIT;