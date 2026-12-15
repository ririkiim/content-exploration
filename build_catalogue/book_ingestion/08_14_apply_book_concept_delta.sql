
BEGIN ISOLATION LEVEL REPEATABLE READ;

SET LOCAL max_parallel_workers_per_gather = 0;
SET LOCAL work_mem = '64MB';

SET LOCAL statement_timeout = '300s';
SET LOCAL lock_timeout = '10s';

LOCK TABLE dictionary_v2.book_content_concept_v3
IN SHARE ROW EXCLUSIVE MODE;


-- 1. 증분 대상 고정

CREATE TEMP TABLE delta_books AS

SELECT DISTINCT
    jsonb_array_elements_text(
        manifest->'eligible_content_ids'
    )::bigint AS content_id

FROM dictionary_v2.book_keyword_delta_run_v1

WHERE run_id = 'book-delta-20261201-01';

CREATE UNIQUE INDEX ON delta_books(content_id);

DO $$
BEGIN
    IF (SELECT COUNT(*) FROM delta_books) <> 7094
    THEN
        RAISE EXCEPTION 'Delta population mismatch';
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM dictionary_quality_v1.active_mapping
        WHERE release_id = 'f98c59fbcdb08092'
    ) THEN
        RAISE EXCEPTION 'Dictionary release mismatch';
    END IF;
END
$$;


-- 2. 서비스 범위 및 기존 판본 정보

CREATE TEMP TABLE delta_scope AS

SELECT
    d.content_id,
    c.title,
    c.merge_status,
    s.service_status,
    g.representative_content_id,
    g.is_visible

FROM delta_books d

JOIN public.content c
    ON c.content_id = d.content_id

LEFT JOIN public.book_service_scope_v1 s
    ON s.content_id = d.content_id

LEFT JOIN public.book_service_group_v2 g
    ON g.content_id = d.content_id;

CREATE UNIQUE INDEX ON delta_scope(content_id);

\echo '=== 신규 도서 서비스 범위 ==='

SELECT
    merge_status,
    service_status,
    COUNT(*) AS books,
    COUNT(*) FILTER (
        WHERE representative_content_id IS NULL
    ) AS missing_group,
    COUNT(DISTINCT representative_content_id)
        AS representatives

FROM delta_scope
GROUP BY 1, 2
ORDER BY 1, 2;


-- 3. 기존 PASS 근거 보존

CREATE TEMP TABLE delta_pass AS

SELECT
    k.content_id,
    k.keyword_id,
    k.isbn13,
    k.keyword_normalized,
    k.source_weight,
    s.service_status,
    s.merge_status

FROM dictionary_v2.book_keyword_decision_v1 k

JOIN delta_scope s
    ON s.content_id = k.content_id

WHERE k.decision = 'PASS'
  AND k.rule_version = 'book-keyword-filter-v2';

CREATE INDEX ON delta_pass(keyword_normalized);
CREATE INDEX ON delta_pass(content_id);


-- 4. 현재 사전의 정확 일치 매핑
-- 기존 canonical 정책 재사용

CREATE TEMP TABLE delta_labels AS

SELECT DISTINCT keyword_normalized

FROM delta_pass

WHERE keyword_normalized IS NOT NULL
  AND keyword_normalized <> '';

CREATE UNIQUE INDEX ON delta_labels(keyword_normalized);


CREATE TEMP TABLE exact_mapping AS

SELECT

    d.keyword_normalized,

    COUNT(DISTINCT tc.concept_id)
        AS original_concept_count,

    COUNT(DISTINCT COALESCE(
        m.canonical_concept_id,
        tc.concept_id
    )) AS canonical_concept_count,

    MIN(COALESCE(
        m.canonical_concept_id,
        tc.concept_id
    )) AS canonical_concept_id

FROM delta_labels d

JOIN dictionary_v2.term t
    ON t.normalized_term = d.keyword_normalized

JOIN dictionary_v2.term_concept tc
    ON tc.term_id = t.term_id

LEFT JOIN dictionary_quality_v1.active_mapping m
    ON m.concept_id = tc.concept_id

GROUP BY d.keyword_normalized;

CREATE UNIQUE INDEX ON exact_mapping(keyword_normalized);


-- 5. 기존 BROAD 정책의 canonical ID

CREATE TEMP TABLE broad_concepts AS

SELECT DISTINCT
    COALESCE(
        m.canonical_concept_id,
        b.concept_id
    ) AS concept_id

FROM dictionary_v2.book_broad_concept_v1 b

LEFT JOIN dictionary_quality_v1.active_mapping m
    ON m.concept_id = b.concept_id;

CREATE UNIQUE INDEX ON broad_concepts(concept_id);


-- 6. 현재 동결 사전의 유효 개념

CREATE TEMP TABLE current_concepts AS

SELECT

    n.native_id::text AS concept_id,
    n.display_label,
    n.node_subtype AS search_role

FROM serving_v2.node n

WHERE n.node_key LIKE 'concept:%';

CREATE UNIQUE INDEX ON current_concepts(concept_id);


-- 7. 과거 평가 결과까지 함께 확인

CREATE TEMP TABLE label_decisions AS

SELECT

    d.keyword_normalized,

    m.canonical_concept_id AS concept_id,
    m.original_concept_count,
    m.canonical_concept_count,

    n.display_label AS concept_label,
    n.search_role,

    a.decision AS previous_audit_decision,

    a.payload->>'selected_for_next_stage'
        AS previous_selected,

    p.action AS access_action,

    CASE

        WHEN m.keyword_normalized IS NULL
            THEN 'UNMAPPED'

        WHEN m.canonical_concept_count <> 1
            THEN 'AMBIGUOUS'

        WHEN n.concept_id IS NULL
            THEN 'MISSING_CONCEPT'

        WHEN p.action IS NOT NULL
            THEN 'ACCESS_RESTRICTED'

        WHEN n.search_role <> 'TOPIC'
            THEN 'NON_TOPIC'

        WHEN b.concept_id IS NOT NULL
            THEN 'BROAD'

        ELSE 'EXACT_TOPIC_CANDIDATE'

    END AS decision

FROM delta_labels d

LEFT JOIN exact_mapping m
    USING (keyword_normalized)

LEFT JOIN current_concepts n
    ON n.concept_id = m.canonical_concept_id

LEFT JOIN dictionary_quality_v1.active_access_policy p
    ON p.concept_id = m.canonical_concept_id

LEFT JOIN broad_concepts b
    ON b.concept_id = m.canonical_concept_id

LEFT JOIN dictionary_v2.book_concept_candidate_audit_v1 a
    USING (keyword_normalized);

CREATE UNIQUE INDEX ON label_decisions(keyword_normalized);


-- 8. 매핑 결과 및 커버리지

\echo '=== 키워드 매핑 전체 결과 ==='

SELECT
    l.decision,

    COUNT(*) AS evidence_rows,

    COUNT(DISTINCT p.keyword_normalized)
        AS unique_keywords,

    COUNT(DISTINCT p.content_id)
        AS books,

    COUNT(DISTINCT p.content_id) FILTER (
        WHERE p.service_status = 'ON'
    ) AS service_books

FROM delta_pass p

JOIN label_decisions l
    USING (keyword_normalized)

GROUP BY l.decision
ORDER BY evidence_rows DESC;


\echo '=== 기존 평가 이력과 정확 매핑 후보 ==='

SELECT

    COALESCE(
        l.previous_audit_decision,
        'NO_PREVIOUS_AUDIT'
    ) AS previous_decision,

    l.previous_selected,

    COUNT(*) AS evidence_rows,

    COUNT(DISTINCT l.keyword_normalized)
        AS unique_keywords,

    COUNT(DISTINCT p.content_id)
        AS books

FROM delta_pass p

JOIN label_decisions l
    USING (keyword_normalized)

WHERE l.decision = 'EXACT_TOPIC_CANDIDATE'
  AND p.service_status = 'ON'

GROUP BY 1, 2
ORDER BY evidence_rows DESC;


-- 9. 작품-개념 후보 중복 제거
-- 아직 최종 선정하지 않고 전체 근거 유지

CREATE TEMP TABLE delta_concept_candidates AS

SELECT

    p.content_id,
    l.concept_id,
    l.concept_label,

    MAX(p.source_weight) AS source_weight,

    COUNT(DISTINCT p.keyword_id)
        AS keyword_count,

    COUNT(DISTINCT p.isbn13)
        AS isbn_count,

    COUNT(*) AS evidence_rows,

    ARRAY_AGG(DISTINCT p.keyword_id)
        AS keyword_ids,

    ARRAY_AGG(DISTINCT p.keyword_normalized)
        AS keyword_labels,

    ARRAY_AGG(DISTINCT p.isbn13)
        AS source_isbns

FROM delta_pass p

JOIN label_decisions l
    USING (keyword_normalized)

WHERE p.service_status = 'ON'
  AND p.merge_status = 'ACTIVE'
  AND l.decision = 'EXACT_TOPIC_CANDIDATE'

GROUP BY
    p.content_id,
    l.concept_id,
    l.concept_label;

CREATE UNIQUE INDEX ON delta_concept_candidates
    (content_id, concept_id);


\echo '=== 신규 작품-개념 후보 규모 ==='

SELECT
    COUNT(*) AS candidate_links,
    COUNT(DISTINCT content_id) AS candidate_books,
    COUNT(DISTINCT concept_id) AS concepts

FROM delta_concept_candidates;


\echo '=== 작품별 후보 개념 수 ==='

WITH counts AS (
    SELECT
        s.content_id,
        COUNT(c.concept_id) AS concepts

    FROM delta_scope s

    LEFT JOIN delta_concept_candidates c
        USING (content_id)

    WHERE s.service_status = 'ON'
    GROUP BY s.content_id
)

SELECT

    CASE
        WHEN concepts = 0 THEN '0'
        WHEN concepts <= 4 THEN '1-4'
        WHEN concepts <= 9 THEN '5-9'
        WHEN concepts <= 20 THEN '10-20'
        ELSE '21+'
    END AS concept_range,

    COUNT(*) AS books

FROM counts
GROUP BY 1
ORDER BY 1;


\echo '=== 신규 도서 후보 예시 ==='

SELECT
    s.title,
    c.content_id,
    c.concept_label,
    c.keyword_labels,
    c.keyword_count,
    c.isbn_count,
    c.source_weight

FROM delta_concept_candidates c

JOIN delta_scope s USING (content_id)

ORDER BY c.content_id, c.concept_label

LIMIT 60;


\echo '=== 기존 적재 관계와 충돌 여부 ==='

SELECT
    COUNT(*) AS existing_links

FROM delta_concept_candidates d

JOIN dictionary_v2.book_content_concept_v3 b

    ON b.content_id = d.content_id
    AND b.concept_id = d.concept_id;


-- 10. 실제 LLM 추출 큐 최신 상태

\echo '=== 추출 큐 매체별 상태 ==='

SELECT
    c.content_type,
    j.config_id,
    j.status,
    COUNT(*) AS jobs,
    COUNT(DISTINCT i.content_id) AS contents

FROM enrichment.extraction_job j

JOIN enrichment.content_input i
    USING (input_id)

JOIN public.content c
    ON c.content_id = i.content_id

GROUP BY 1, 2, 3
ORDER BY 1, 2, 3;


\echo '=== 현재 활성 토픽 수 ==='

SELECT
    content_type,
    COUNT(DISTINCT content_id) AS contents,
    COUNT(DISTINCT topic_id) AS topics

FROM enrichment.active_topics

GROUP BY content_type
ORDER BY content_type;


\echo '=== 시대 증분 매핑 상태 ==='

SELECT
    mapping_status,
    COUNT(*) AS settings,
    COUNT(DISTINCT content_id) AS contents

FROM enrichment.active_era_incremental_v1

GROUP BY mapping_status
ORDER BY settings DESC;




CREATE TEMP TABLE metadata_risk_labels AS
SELECT jsonb_array_elements_text(
    $risk$["노벨문학상", "마감", "박사", "번역가", "수상", "이름", "이상문학상", "진학", "집필", "출판사"]$risk$::jsonb
) AS label;

CREATE UNIQUE INDEX
ON metadata_risk_labels(label);

-- ==========================================
-- 2. 기존 DF 모집단 복원
-- 신규 후보를 DF에 합산하지 않음
-- ==========================================

CREATE TEMP TABLE frozen_population AS

SELECT DISTINCT
    ROUND(book_df::numeric / df_ratio)::bigint AS n

FROM dictionary_v2.book_broad_concept_v1

WHERE df_ratio > 0;


DO $$
BEGIN

    IF (
        SELECT COUNT(*) FROM frozen_population
    ) <> 1 THEN

        RAISE EXCEPTION
            'Cannot recover original DF population';

    END IF;

END
$$;


\echo '=== 기존 도서 DF 모집단 ==='

TABLE frozen_population;


-- 기존 감사 데이터에 기록된 DF 재사용

CREATE TEMP TABLE historical_raw_df AS

SELECT
    node_id,

    MAX(
        (payload->>'document_frequency')::bigint
    ) AS df,

    COUNT(DISTINCT
        payload->>'document_frequency'
    ) AS distinct_df_values

FROM dictionary_v2.book_concept_link_audit_v1

WHERE payload->>'document_frequency'
      ~ '^[0-9]+$'

GROUP BY node_id;


\echo '=== 기존 DF 복원 검사 ==='

SELECT
    COUNT(*) AS nodes_with_df,

    COUNT(*) FILTER (
        WHERE distinct_df_values > 1
    ) AS inconsistent_df_nodes

FROM historical_raw_df;


-- 기존 concept ID를 현재 canonical ID로 변환

CREATE TEMP TABLE frozen_concept_df AS

SELECT

    COALESCE(
        m.canonical_concept_id,
        k.concept_id
    ) AS concept_id,

    MAX(d.df) AS df,

    COUNT(DISTINCT k.concept_id)
        AS original_concepts

FROM historical_raw_df d

LEFT JOIN dictionary_v2.book_concept_registry_v1 r
    ON r.candidate_node_id = d.node_id

JOIN dictionary_v2.concept k
    ON k.concept_id =
        COALESCE(r.concept_id, d.node_id)

LEFT JOIN dictionary_quality_v1.active_mapping m
    ON m.concept_id = k.concept_id

GROUP BY 1;


CREATE UNIQUE INDEX
ON frozen_concept_df(concept_id);


-- ==========================================
-- 3. 기존 정책에 따른 최종 후보 선정
-- ==========================================

CREATE TEMP TABLE reviewed_delta AS

SELECT

    p.content_id,
    l.concept_id,
    l.concept_label,

    MAX(p.source_weight) AS source_weight,

    COUNT(DISTINCT p.keyword_id) AS keyword_count,
    COUNT(DISTINCT p.isbn13) AS isbn_count,

    jsonb_build_object(

        'keyword_ids',
        array_agg(DISTINCT p.keyword_id),

        'keyword_labels',
        array_agg(DISTINCT p.keyword_normalized),

        'source_isbns',
        array_agg(DISTINCT p.isbn13)
            FILTER (WHERE p.isbn13 IS NOT NULL),

        'mapping_method',
        'FROZEN_EXISTING_EXACT',

        'dictionary_release_id',
        'f98c59fbcdb08092'

    ) AS evidence

FROM delta_pass p

JOIN label_decisions l
    USING (keyword_normalized)

JOIN dictionary_v2.concept k
    ON k.concept_id = l.concept_id

JOIN dictionary_v2.v_concept_role_catalogue_v1 r
    ON r.concept_id = l.concept_id

WHERE p.service_status = 'ON'
  AND p.merge_status = 'ACTIVE'

  AND l.decision = 'EXACT_TOPIC_CANDIDATE'

  AND k.concept_status IN ('SEED', 'CANDIDATE')

  AND r.search_role = 'TOPIC'

  AND NOT EXISTS (

      SELECT 1
      FROM metadata_risk_labels x

      WHERE x.label IN (
          p.keyword_normalized,
          l.concept_label
      )

  )

  AND NOT EXISTS (

      SELECT 1
      FROM broad_concepts b

      WHERE b.concept_id = l.concept_id

  )

  -- 기존에 명시적으로 보류된 표현은 보존

  AND COALESCE(
      l.previous_audit_decision,
      ''
  ) NOT LIKE 'HOLD_%'

GROUP BY
    p.content_id,
    l.concept_id,
    l.concept_label;


CREATE UNIQUE INDEX
ON reviewed_delta(content_id, concept_id);


CREATE TEMP TABLE scored_delta AS

SELECT

    d.*,

    COALESCE(f.df, 0)
        AS document_frequency,

    COALESCE(f.df, 0)::numeric / p.n
        AS df_ratio,

    f.concept_id IS NULL
        AS no_historical_df,

    COALESCE(f.original_concepts, 0)
        AS df_alias_count

FROM reviewed_delta d

LEFT JOIN frozen_concept_df f
    USING (concept_id)

CROSS JOIN frozen_population p;


-- 기존 정렬 정책
-- source_weight -> isbn_count -> df
-- 마지막 동점은 concept_id

CREATE TEMP TABLE final_delta AS

WITH ranked AS (

    SELECT

        *,

        ROW_NUMBER() OVER (

            PARTITION BY content_id

            ORDER BY
                source_weight DESC NULLS LAST,
                isbn_count DESC,
                document_frequency ASC,
                concept_id ASC

        ) AS topic_rank

    FROM scored_delta

    WHERE df_ratio < 0.05

)

SELECT *

FROM ranked

WHERE topic_rank <= 10;


CREATE UNIQUE INDEX
ON final_delta(content_id, concept_id);

CREATE UNIQUE INDEX
ON final_delta(content_id, topic_rank);


-- ==========================================
-- 4. 신규 선정 결과 확인
-- ==========================================

\echo '=== 최종 신규 도서 개념 선정 ==='

SELECT

    (SELECT COUNT(*)
     FROM delta_concept_candidates)
        AS initial_links,

    (SELECT COUNT(*)
     FROM reviewed_delta)
        AS reviewed_links,

    COUNT(*) AS selected_links,

    COUNT(DISTINCT content_id)
        AS selected_books,

    COUNT(DISTINCT concept_id)
        AS concepts,

    COUNT(*) FILTER (
        WHERE no_historical_df
    ) AS links_without_old_df,

    COUNT(*) FILTER (
        WHERE df_alias_count > 1
    ) AS links_with_merged_df,

    ROUND(
        COUNT(*)::numeric /
        NULLIF(COUNT(DISTINCT content_id), 0),
        3
    ) AS avg_concepts

FROM final_delta;


\echo '=== 기존 / 신규 도서 선정 개수 분포 ==='

WITH old_counts AS (

    SELECT
        content_id,
        COUNT(*) AS selected

    FROM dictionary_v2.book_content_concept_v3

    GROUP BY content_id

),

new_counts AS (

    SELECT
        d.content_id,
        COUNT(f.concept_id) AS selected

    FROM delta_scope d

    LEFT JOIN final_delta f
        USING (content_id)

    WHERE d.service_status = 'ON'

    GROUP BY d.content_id

)

SELECT
    'OLD' AS population,
    selected,
    COUNT(*) AS books

FROM old_counts

GROUP BY selected

UNION ALL

SELECT
    'NEW',
    selected,
    COUNT(*)

FROM new_counts

GROUP BY selected

ORDER BY 1, 2;


\echo '=== 최종 선정 도서 예시 ==='

SELECT
    s.title,
    f.content_id,

    string_agg(

        f.concept_label
        || '('
        || COALESCE(f.source_weight::text, 'NULL')
        || ')',

        ', ' ORDER BY f.topic_rank

    ) AS selected_concepts

FROM final_delta f

JOIN delta_scope s
    USING (content_id)

GROUP BY s.title, f.content_id

ORDER BY f.content_id

LIMIT 40;


\echo '=== 메타데이터 제외 표현 상위 30개 ==='

SELECT
    l.concept_label,
    COUNT(DISTINCT p.content_id) AS books

FROM delta_pass p

JOIN label_decisions l
    USING (keyword_normalized)

WHERE p.service_status = 'ON'

AND l.decision = 'EXACT_TOPIC_CANDIDATE'

AND EXISTS (

    SELECT 1
    FROM metadata_risk_labels x

    WHERE x.label IN (
        p.keyword_normalized,
        l.concept_label
    )

)

GROUP BY l.concept_label

ORDER BY books DESC

LIMIT 30;


\echo '=== 최종 선정 무결성 ==='

SELECT
    'TOP10_VIOLATION' AS check_name,
    COUNT(*) AS violations

FROM (

    SELECT content_id
    FROM final_delta
    GROUP BY content_id
    HAVING COUNT(*) > 10

) x

UNION ALL

SELECT
    'BROAD_VIOLATION',
    COUNT(*)

FROM final_delta

WHERE df_ratio >= 0.05

UNION ALL

SELECT
    'EXISTING_LINK_CONFLICT',
    COUNT(*)

FROM final_delta f

JOIN dictionary_v2.book_content_concept_v3 b
    ON b.content_id = f.content_id

UNION ALL

SELECT
    'SERVICE_SCOPE_VIOLATION',
    COUNT(*)

FROM final_delta f

JOIN delta_scope s USING (content_id)

WHERE s.service_status IS DISTINCT FROM 'ON'

UNION ALL

SELECT
    'ACCESS_POLICY_VIOLATION',
    COUNT(*)

FROM final_delta f

JOIN dictionary_quality_v1.active_access_policy p
    USING (concept_id);


-- ==========================================

-- ==============================================
-- 1. 승인된 선정 규모 및 기존 상태 검증
-- ==============================================

DO $guard$
BEGIN

    IF (SELECT COUNT(*) FROM final_delta) <> 44692
       OR (
           SELECT COUNT(DISTINCT content_id)
           FROM final_delta
       ) <> 4603
       OR (
           SELECT COUNT(DISTINCT concept_id)
           FROM final_delta
       ) <> 7603
    THEN

        RAISE EXCEPTION
            'Approved selection count mismatch';

    END IF;

    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.book_content_concept_v3
    ) <> 188582 THEN

        RAISE EXCEPTION
            'Existing book link population changed';

    END IF;

    IF EXISTS (

        SELECT 1
        FROM final_delta f
        JOIN dictionary_v2.book_content_concept_v3 b
            USING (content_id)

    ) THEN

        RAISE EXCEPTION
            'Existing content conflict';

    END IF;

    IF EXISTS (

        SELECT 1
        FROM final_delta f

        JOIN delta_scope s USING (content_id)

        WHERE s.service_status IS DISTINCT FROM 'ON'
           OR s.merge_status IS DISTINCT FROM 'ACTIVE'

    ) THEN

        RAISE EXCEPTION
            'Invalid service scope';

    END IF;

    IF EXISTS (

        SELECT 1
        FROM final_delta f

        JOIN dictionary_quality_v1.active_access_policy p
            USING (concept_id)

    ) THEN

        RAISE EXCEPTION
            'Restricted concept detected';

    END IF;

END
$guard$;


-- ==============================================
-- 2. canonical DF 추가 검증
-- ==============================================

CREATE TEMP TABLE audited_canonical_df AS

WITH historical_membership AS (

    SELECT DISTINCT

        a.content_id,

        COALESCE(
            m.canonical_concept_id,
            k.concept_id
        ) AS concept_id

    FROM dictionary_v2.book_concept_link_audit_v1 a

    LEFT JOIN dictionary_v2.book_concept_registry_v1 r
        ON r.candidate_node_id = a.node_id

    JOIN dictionary_v2.concept k
        ON k.concept_id =
            COALESCE(r.concept_id, a.node_id)

    LEFT JOIN dictionary_quality_v1.active_mapping m
        ON m.concept_id = k.concept_id

)

SELECT
    concept_id,
    COUNT(DISTINCT content_id) AS audit_df

FROM historical_membership

GROUP BY concept_id;


CREATE UNIQUE INDEX
ON audited_canonical_df(concept_id);


CREATE TEMP TABLE approved_delta AS

SELECT

    f.*,

    COALESCE(d.audit_df, 0) AS audit_df,

    GREATEST(
        f.document_frequency,
        COALESCE(d.audit_df, 0)
    ) AS verified_df,

    GREATEST(
        f.document_frequency,
        COALESCE(d.audit_df, 0)
    )::numeric / p.n AS verified_df_ratio

FROM final_delta f

LEFT JOIN audited_canonical_df d
    USING (concept_id)

CROSS JOIN frozen_population p;


\echo '=== 승인 후보 DF 추가 검증 ==='

SELECT

    COUNT(*) AS selected_links,

    COUNT(*) FILTER (
        WHERE document_frequency <> verified_df
    ) AS df_adjusted_links,

    COUNT(*) FILTER (
        WHERE verified_df_ratio >= 0.05
    ) AS broad_violations,

    COUNT(*) FILTER (
        WHERE no_historical_df
    ) AS no_historical_df,

    COUNT(*) FILTER (
        WHERE df_alias_count > 1
    ) AS merged_df_links

FROM approved_delta;


DO $df_guard$
BEGIN

    IF EXISTS (

        SELECT 1
        FROM approved_delta

        WHERE verified_df_ratio >= 0.05
           OR verified_df_ratio < 0
           OR topic_rank NOT BETWEEN 1 AND 10

    ) THEN

        RAISE EXCEPTION
            'DF verification failed: no data inserted';

    END IF;

END
$df_guard$;


-- ==============================================
-- 3. 증분 릴리스 기록
-- ==============================================

WITH manifest AS (

    SELECT jsonb_build_object(

        'run_id',
        'book-concept-delta-20261202-01',

        'parent_keyword_run',
        'book-delta-20261201-01',

        'dictionary_release_id',
        'f98c59fbcdb08092',

        'selection_policy',
        'frozen-exact-delta-v2',

        'selection_status',
        'APPROVED',

        'selected_links', 44692,
        'selected_books', 4603,
        'selected_concepts', 7603,

        'max_topics', 10,
        'broad_threshold', 0.05,

        'frozen_df_population',
        (SELECT n FROM frozen_population),

        'df_basis',
        'historical_audit_conservative_check',

        'df_adjusted_links',
        (
            SELECT COUNT(*)
            FROM approved_delta
            WHERE document_frequency <> verified_df
        ),

        'final_ranking_df_recalculation_required',
        true,

        'new_concepts_created', 0,
        'unmapped_keywords_preserved', true

    ) AS payload

)

INSERT INTO dictionary_v2.book_dictionary_release_v1

(
    run_id,
    rule_version,
    relation_policy,
    manifest_sha256,
    manifest
)

SELECT
    'book-concept-delta-20261202-01',
    'book-concept-reselection-v3',
    'frozen-exact-delta-v2',

    encode(
        sha256(convert_to(payload::text, 'UTF8')),
        'hex'
    ),

    payload

FROM manifest;


-- ==============================================
-- 4. 실제 신규 작품-개념 관계 INSERT
-- ==============================================

INSERT INTO dictionary_v2.book_content_concept_v3

(
    content_id,
    concept_id,
    source,
    relation_status,
    source_weight,
    isbn_count,
    keyword_count,
    document_frequency,
    df_ratio,
    topic_rank,
    general_traversal_eligible,
    setting_filter_eligible,
    keyword_rule_version,
    rule_version,
    run_id,
    evidence
)

SELECT

    content_id,
    concept_id,
    'data4library',
    'PROVISIONAL',
    source_weight,
    isbn_count,
    keyword_count,

    verified_df,
    verified_df_ratio,

    topic_rank,
    true,
    false,

    'book-keyword-filter-v2',
    'book-concept-reselection-v3',
    'book-concept-delta-20261202-01',

    evidence || jsonb_build_object(

        'selection_policy',
        'frozen-exact-delta-v2',

        'selection_df',
        document_frequency,

        'audit_df',
        audit_df,

        'stored_df',
        verified_df,

        'df_is_provisional',
        true,

        'no_historical_df',
        no_historical_df,

        'df_alias_count',
        df_alias_count

    )

FROM approved_delta;


-- ==============================================
-- 5. 실제 그래프 반영 검증
-- ==============================================

CREATE TEMP TABLE graph_applied AS

SELECT DISTINCT
    f.content_id,
    f.concept_id

FROM serving_v2.edge e

JOIN approved_delta f

    ON e.source_key =
        'content:' || f.content_id::text

    AND e.target_key =
        'concept:' || f.concept_id

WHERE e.edge_group = 'CONTENT_CONCEPT'

  AND e.general_semantic_eligible

  AND e.graph_export_eligible;


CREATE TEMP TABLE integration_checks AS

SELECT

    (
        SELECT COUNT(*)
        FROM dictionary_v2.book_content_concept_v3
        WHERE run_id =
            'book-concept-delta-20261202-01'
    ) AS inserted_links,

    (
        SELECT COUNT(*)

        FROM dictionary_v2.book_concept_service_v1 s

        JOIN approved_delta f
            USING (content_id, concept_id)

    ) AS service_links,

    (
        SELECT COUNT(*)
        FROM graph_applied
    ) AS graph_links,

    (
        SELECT COUNT(DISTINCT content_id)
        FROM graph_applied
    ) AS graph_books,

    (
        SELECT COUNT(*)
        FROM dictionary_v2.book_content_concept_v3
    ) AS total_book_links,

    (
        SELECT COUNT(*)
        FROM serving_v2.node
        WHERE node_key LIKE 'concept:%'
    ) AS dictionary_concepts;


\echo '=== 최종 실제 적재 검증 ==='

TABLE integration_checks;


DO $verify$
BEGIN

    IF EXISTS (

        SELECT 1

        FROM integration_checks

        WHERE inserted_links <> 44692
           OR service_links <> 44692
           OR graph_links <> 44692
           OR graph_books <> 4603
           OR total_book_links <> 233274
           OR dictionary_concepts <> 24273

    ) THEN

        RAISE EXCEPTION
            'Integration verification failed';

    END IF;

END
$verify$;


COMMIT;

\echo '=== BOOK CONCEPT DELTA COMMITTED ==='

