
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

-- ==========================================
-- 1. 기존 선정 결과 및 원본 상태 검사
-- ==========================================

DO $$
BEGIN
    IF (SELECT COUNT(*) FROM final_delta) <> 44692
       OR (SELECT COUNT(*) FROM scored_delta) <> 72055
       OR (
           SELECT COUNT(*)
           FROM dictionary_v2.book_content_concept_v3
       ) <> 188582
    THEN
        RAISE EXCEPTION 'Input population changed';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM historical_raw_df
        WHERE distinct_df_values > 1
    ) THEN
        RAISE EXCEPTION 'Historical DF inconsistency';
    END IF;
END
$$;


-- ==========================================
-- 2. 기존 도서 관계 상태 및 플래그
-- ==========================================

CREATE TEMP TABLE old_link_policy AS

SELECT
    source,
    relation_status,
    general_traversal_eligible,
    setting_filter_eligible,
    keyword_rule_version,
    rule_version,
    COUNT(*) AS links

FROM dictionary_v2.book_content_concept_v3

GROUP BY 1, 2, 3, 4, 5, 6;


\echo '=== 기존 관계 상태 및 플래그 ==='

TABLE old_link_policy;


CREATE TEMP TABLE old_book_run AS

SELECT DISTINCT run_id

FROM dictionary_v2.book_content_concept_v3;


DO $$
BEGIN
    IF (SELECT COUNT(*) FROM old_link_policy) <> 1
       OR (SELECT COUNT(*) FROM old_book_run) <> 1
    THEN
        RAISE EXCEPTION
            'Existing book policy is not uniform';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM old_link_policy
        WHERE NOT general_traversal_eligible
           OR setting_filter_eligible
           OR rule_version <>
               'book-concept-reselection-v3'
    ) THEN
        RAISE EXCEPTION 'Unexpected existing policy';
    END IF;
END
$$;


-- ==========================================
-- 3. 과거 DF 모집단 ID 복원
-- ==========================================


CREATE TEMP TABLE frozen_book_ids AS

SELECT DISTINCT l.content_id AS content_id

                FROM
                    dictionary_v2.book_keyword_expansion_decision_v1 l

                JOIN public.content c
                    USING (content_id)

                WHERE l.expansion_rule_version = 'book-expansion-decision-v1'

                  AND c.content_type = 'book'

                  AND c.merge_status = 'ACTIVE';

CREATE UNIQUE INDEX
ON frozen_book_ids(content_id);


CREATE TEMP TABLE decision_book_ids AS

SELECT DISTINCT content_id

FROM dictionary_v2.book_concept_decision_v1;

CREATE UNIQUE INDEX
ON decision_book_ids(content_id);


CREATE TEMP TABLE population_checks AS

SELECT

    (SELECT n FROM frozen_population)
        AS expected_population,

    (SELECT COUNT(*) FROM frozen_book_ids)
        AS original_population,

    (SELECT COUNT(*) FROM decision_book_ids)
        AS decision_population,

    (
        SELECT COUNT(*)
        FROM decision_book_ids d
        LEFT JOIN frozen_book_ids f
            USING (content_id)
        WHERE f.content_id IS NULL
    ) AS decision_outside_population,

    (
        SELECT COUNT(*)
        FROM frozen_book_ids f
        LEFT JOIN decision_book_ids d
            USING (content_id)
        WHERE d.content_id IS NULL
    ) AS population_without_decision,

    (
        SELECT COUNT(*)
        FROM frozen_book_ids f
        JOIN delta_books d
            USING (content_id)
    ) AS new_book_overlap;


\echo '=== 원본 DF 모집단 복원 결과 ==='

TABLE population_checks;


\echo '=== 개념 판정 기록이 없는 기존 도서 ==='

SELECT

    f.content_id,
    c.title,
    c.merge_status,

    (
        SELECT COUNT(*)
        FROM dictionary_v2.book_concept_link_audit_v1 a
        WHERE a.content_id = f.content_id
    ) AS audit_links,

    (
        SELECT COUNT(*)
        FROM dictionary_v2.book_content_concept_v3 b
        WHERE b.content_id = f.content_id
    ) AS selected_links

FROM frozen_book_ids f

JOIN public.content c
    USING (content_id)

LEFT JOIN decision_book_ids d
    USING (content_id)

WHERE d.content_id IS NULL

ORDER BY f.content_id;


DO $$
BEGIN

    IF EXISTS (

        SELECT 1
        FROM population_checks

        WHERE original_population <> expected_population

           OR decision_outside_population <> 0

           OR new_book_overlap <> 0

    ) THEN

        RAISE EXCEPTION
            'Original DF population validation failed';

    END IF;

END
$$;


-- ==========================================
-- 4. 동일 모집단의 감사 데이터
-- ==========================================

CREATE TEMP TABLE historical_membership_raw AS

SELECT DISTINCT
    a.content_id,
    a.node_id

FROM dictionary_v2.book_concept_link_audit_v1 a

JOIN frozen_book_ids f
    USING (content_id)

JOIN old_book_run r
    USING (run_id);


CREATE UNIQUE INDEX
ON historical_membership_raw(node_id, content_id);


\echo '=== 감사 데이터 모집단 밖 근거 ==='

SELECT
    COUNT(*) AS outside_rows,
    COUNT(DISTINCT a.content_id) AS outside_books

FROM dictionary_v2.book_concept_link_audit_v1 a

JOIN old_book_run r
    USING (run_id)

LEFT JOIN frozen_book_ids f
    USING (content_id)

WHERE f.content_id IS NULL;


-- canonical 통합 전 원본 node_id 단위에서
-- 기존 DF와 감사 데이터 DF를 직접 비교

CREATE TEMP TABLE audited_raw_df AS

SELECT
    node_id,
    COUNT(DISTINCT content_id) AS audit_df

FROM historical_membership_raw

GROUP BY node_id;


CREATE UNIQUE INDEX
ON audited_raw_df(node_id);


CREATE TEMP TABLE raw_df_comparison AS

SELECT
    h.node_id,
    h.df AS original_df,
    a.audit_df,

    COALESCE(a.audit_df, 0) - h.df
        AS difference

FROM historical_raw_df h

LEFT JOIN audited_raw_df a
    USING (node_id);


\echo '=== 원본 개념 DF 기준 일치 여부 ==='

SELECT
    COUNT(*) AS tested_nodes,

    COUNT(*) FILTER (
        WHERE original_df IS NOT DISTINCT FROM audit_df
    ) AS matched_nodes,

    COUNT(*) FILTER (
        WHERE original_df IS DISTINCT FROM audit_df
    ) AS mismatched_nodes

FROM raw_df_comparison;


\echo '=== 원본 DF 불일치 예시 ==='

SELECT *
FROM raw_df_comparison

WHERE original_df IS DISTINCT FROM audit_df

ORDER BY ABS(difference) DESC, node_id

LIMIT 30;


-- 기존 기록이 없는 감사 node도 확인

\echo '=== 기존 DF 기록이 없는 감사 노드 ==='

SELECT COUNT(*) AS nodes_without_recorded_df

FROM audited_raw_df a

LEFT JOIN historical_raw_df h
    USING (node_id)

WHERE h.node_id IS NULL;


DO $$
BEGIN

    IF NOT EXISTS (
        SELECT 1 FROM raw_df_comparison
    ) THEN
        RAISE EXCEPTION 'Empty DF comparison';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM raw_df_comparison
        WHERE original_df IS DISTINCT FROM audit_df
    ) THEN

        RAISE EXCEPTION
            'Audit membership uses different DF basis';

    END IF;

    IF EXISTS (
        SELECT 1

        FROM audited_raw_df a

        LEFT JOIN historical_raw_df h
            USING (node_id)

        WHERE h.node_id IS NULL
    ) THEN

        RAISE EXCEPTION
            'Unverified historical audit nodes';

    END IF;

END
$$;


-- ==========================================
-- 5. 검증된 원본 멤버십을 canonical로 통합
-- ==========================================

CREATE TEMP TABLE historical_membership AS

SELECT DISTINCT

    a.content_id,

    COALESCE(
        m.canonical_concept_id,
        k.concept_id
    ) AS concept_id

FROM historical_membership_raw a

LEFT JOIN dictionary_v2.book_concept_registry_v1 r
    ON r.candidate_node_id = a.node_id

JOIN dictionary_v2.concept k
    ON k.concept_id =
        COALESCE(r.concept_id, a.node_id)

LEFT JOIN dictionary_quality_v1.active_mapping m
    ON m.concept_id = k.concept_id;


CREATE UNIQUE INDEX
ON historical_membership(concept_id, content_id);


CREATE TEMP TABLE audited_canonical_df AS

SELECT
    concept_id,
    COUNT(*) AS audit_df

FROM historical_membership

GROUP BY concept_id;


CREATE UNIQUE INDEX
ON audited_canonical_df(concept_id);


CREATE TEMP TABLE corrected_candidates AS

SELECT
    s.*,

    d.audit_df,

    COALESCE(d.audit_df, 0)
        AS verified_df,

    COALESCE(d.audit_df, 0)::numeric / p.n
        AS verified_df_ratio

FROM scored_delta s

LEFT JOIN audited_canonical_df d
    USING (concept_id)

CROSS JOIN frozen_population p;


\echo '=== canonical DF 보정 검사 ==='

SELECT
    COUNT(*) AS candidate_links,

    COUNT(*) FILTER (
        WHERE verified_df <> document_frequency
    ) AS changed_df_links,

    COUNT(*) FILTER (
        WHERE df_alias_count = 1
          AND verified_df <> document_frequency
    ) AS single_concept_mismatch,

    COUNT(*) FILTER (
        WHERE verified_df < document_frequency
    ) AS decreased_df_links,

    COUNT(*) FILTER (
        WHERE audit_df IS NULL
    ) AS no_historical_df,

    COUNT(*) FILTER (
        WHERE verified_df_ratio >= 0.05
    ) AS broad_excluded_links

FROM corrected_candidates;


DO $$
BEGIN

    IF EXISTS (

        SELECT 1

        FROM corrected_candidates

        WHERE (
            df_alias_count = 1
            AND verified_df <> document_frequency
        )

        OR verified_df < document_frequency

        OR (
            audit_df IS NULL
            AND NOT no_historical_df
        )

    ) THEN

        RAISE EXCEPTION
            'Canonical DF consistency failed';

    END IF;

END
$$;


-- ==========================================
-- 6. 신규 BROAD 제외 개념 및 기존 영향
-- ==========================================

CREATE TEMP TABLE newly_broad AS

SELECT DISTINCT
    concept_id,
    concept_label,
    document_frequency AS previous_df,
    verified_df,
    verified_df_ratio

FROM corrected_candidates

WHERE verified_df_ratio >= 0.05;


CREATE UNIQUE INDEX
ON newly_broad(concept_id);


CREATE TEMP TABLE existing_broad_impact AS

SELECT

    n.concept_id,
    n.concept_label,
    n.previous_df,
    n.verified_df,
    n.verified_df_ratio,

    COUNT(b.content_id) AS existing_links,

    COUNT(DISTINCT b.content_id)
        AS existing_books

FROM newly_broad n

LEFT JOIN (

    SELECT
        b.content_id,

        COALESCE(
            m.canonical_concept_id,
            b.concept_id
        ) AS concept_id

    FROM dictionary_v2.book_content_concept_v3 b

    LEFT JOIN dictionary_quality_v1.active_mapping m
        ON m.concept_id = b.concept_id

) b USING (concept_id)

GROUP BY
    n.concept_id,
    n.concept_label,
    n.previous_df,
    n.verified_df,
    n.verified_df_ratio;


\echo '=== 추가 BROAD 개념 및 기존 도서 영향 ==='

SELECT *
FROM existing_broad_impact

ORDER BY existing_links DESC, concept_id;


-- ==========================================
-- 7. TOP 10 재선정
-- ==========================================

CREATE TEMP TABLE corrected_delta AS

WITH ranked AS (

    SELECT
        *,

        ROW_NUMBER() OVER (

            PARTITION BY content_id

            ORDER BY
                source_weight DESC NULLS LAST,
                isbn_count DESC,
                verified_df ASC,
                concept_id ASC

        ) AS topic_rank

    FROM corrected_candidates

    WHERE verified_df_ratio < 0.05

)

SELECT *
FROM ranked
WHERE topic_rank <= 10;


CREATE UNIQUE INDEX
ON corrected_delta(content_id, concept_id);

CREATE UNIQUE INDEX
ON corrected_delta(content_id, topic_rank);


\echo '=== DF 보정 전후 결과 ==='

SELECT
    'BEFORE' AS stage,

    COUNT(*) AS links,

    COUNT(DISTINCT content_id) AS books,

    COUNT(DISTINCT concept_id) AS concepts,

    ROUND(
        COUNT(*)::numeric /
        NULLIF(COUNT(DISTINCT content_id), 0),
        3
    ) AS avg_concepts

FROM final_delta

UNION ALL

SELECT
    'AFTER',
    COUNT(*),
    COUNT(DISTINCT content_id),
    COUNT(DISTINCT concept_id),

    ROUND(
        COUNT(*)::numeric /
        NULLIF(COUNT(DISTINCT content_id), 0),
        3
    )

FROM corrected_delta;


\echo '=== 제외 및 차순위 충원 ==='

SELECT

    COUNT(*) FILTER (
        WHERE a.content_id IS NOT NULL
          AND b.content_id IS NOT NULL
    ) AS retained_links,

    COUNT(*) FILTER (
        WHERE a.content_id IS NOT NULL
          AND b.content_id IS NULL
    ) AS removed_links,

    COUNT(*) FILTER (
        WHERE a.content_id IS NULL
          AND b.content_id IS NOT NULL
    ) AS refilled_links

FROM final_delta a

FULL JOIN corrected_delta b
    USING (content_id, concept_id);


\echo '=== 최종 작품별 개념 수 분포 ==='

WITH counts AS (

    SELECT
        s.content_id,
        COUNT(d.concept_id) AS concepts

    FROM delta_scope s

    LEFT JOIN corrected_delta d
        USING (content_id)

    WHERE s.service_status = 'ON'

    GROUP BY s.content_id

)

SELECT
    concepts,
    COUNT(*) AS books

FROM counts

GROUP BY concepts
ORDER BY concepts;


-- ==========================================
-- 8. 적재 전 최종 검사
-- ==========================================

CREATE TEMP TABLE final_checks AS

SELECT
    'TOP10_VIOLATION' AS check_name,
    COUNT(*) AS violations

FROM (
    SELECT content_id
    FROM corrected_delta
    GROUP BY content_id
    HAVING COUNT(*) > 10
) x

UNION ALL

SELECT 'BROAD_VIOLATION', COUNT(*)
FROM corrected_delta
WHERE verified_df_ratio >= 0.05
   OR verified_df_ratio < 0

UNION ALL

SELECT 'FROZEN_BROAD_VIOLATION', COUNT(*)
FROM corrected_delta d
JOIN broad_concepts b USING (concept_id)

UNION ALL

SELECT 'EXISTING_CONTENT_CONFLICT', COUNT(*)
FROM corrected_delta d
JOIN dictionary_v2.book_content_concept_v3 b
    USING (content_id)

UNION ALL

SELECT 'SERVICE_SCOPE_VIOLATION', COUNT(*)
FROM corrected_delta d
JOIN delta_scope s USING (content_id)
WHERE s.service_status IS DISTINCT FROM 'ON'
   OR s.merge_status IS DISTINCT FROM 'ACTIVE'

UNION ALL

SELECT 'ACCESS_POLICY_VIOLATION', COUNT(*)
FROM corrected_delta d
JOIN dictionary_quality_v1.active_access_policy p
    USING (concept_id)

UNION ALL

SELECT 'INVALID_CONCEPT', COUNT(*)
FROM corrected_delta d
LEFT JOIN current_concepts c USING (concept_id)
WHERE c.concept_id IS NULL
   OR c.search_role IS DISTINCT FROM 'TOPIC'

UNION ALL

SELECT 'BOOK_META_VIOLATION', COUNT(*)
FROM corrected_delta d
WHERE EXISTS (

    SELECT 1
    FROM metadata_risk_labels r
    WHERE r.label = d.concept_label

       OR r.label IN (

           SELECT jsonb_array_elements_text(
               d.evidence->'keyword_labels'
           )

       )
)

UNION ALL

SELECT 'MISSING_CONTENT_NODE', COUNT(*)

FROM (
    SELECT DISTINCT content_id
    FROM corrected_delta
) d

WHERE NOT EXISTS (
    SELECT 1
    FROM serving_v2.node n
    WHERE n.node_key =
        'content:' || d.content_id::text
)

UNION ALL

SELECT 'ALIAS_CONCEPT_REFERENCE', COUNT(*)
FROM corrected_delta d
JOIN dictionary_quality_v1.active_mapping m
    USING (concept_id)
WHERE m.concept_id <> m.canonical_concept_id;


\echo '=== 적재 전 최종 무결성 검사 ==='

TABLE final_checks;


DO $$
BEGIN

    IF EXISTS (
        SELECT 1 FROM final_checks
        WHERE violations <> 0
    ) OR NOT EXISTS (
        SELECT 1 FROM corrected_delta
    ) THEN

        RAISE EXCEPTION
            'Pre-integration validation failed';

    END IF;

END
$$;


-- ==========================================
-- 9. 릴리스 manifest
-- ==========================================

WITH manifest AS (

    SELECT jsonb_build_object(

        'run_id',
        'book-concept-delta-20261202-01',

        'parent_keyword_run',
        'book-delta-20261201-01',

        'dictionary_release_id',
        'f98c59fbcdb08092',

        'selection_policy',
        'frozen-exact-delta-v2.3',

        'df_basis',
        'verified_historical_canonical_union',

        'df_population',
        (SELECT n FROM frozen_population),

        'original_df_validation',
        true,

        'max_topics', 10,

        'broad_threshold', 0.05,

        'tie_break_key', 'canonical_concept_id',

        'selected_links',
        (SELECT COUNT(*) FROM corrected_delta),

        'selected_books',
        (
            SELECT COUNT(DISTINCT content_id)
            FROM corrected_delta
        ),

        'selected_concepts',
        (
            SELECT COUNT(DISTINCT concept_id)
            FROM corrected_delta
        ),

        'newly_broad_concepts',

        COALESCE(
            (
                SELECT jsonb_agg(
                    to_jsonb(x)
                    ORDER BY x.concept_id
                )
                FROM existing_broad_impact x
            ),
            '[]'::jsonb
        ),

        'existing_broad_links_retained',
        (
            SELECT COALESCE(SUM(existing_links), 0)
            FROM existing_broad_impact
        ),

        'existing_book_policy_changed', false,

        'new_concepts_created', 0,

        'unmapped_keywords_preserved', true,

        'final_ranking_df_recalculation_required',
        true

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

    p.rule_version,

    'frozen-exact-delta-v2.3',

    encode(
        sha256(convert_to(payload::text, 'UTF8')),
        'hex'
    ),

    payload

FROM manifest

CROSS JOIN old_link_policy p;


-- ==========================================
-- 10. 기존 관계 정책으로 INSERT
-- ==========================================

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

    d.content_id,
    d.concept_id,

    p.source,
    p.relation_status,

    d.source_weight,
    d.isbn_count,
    d.keyword_count,

    d.verified_df,
    d.verified_df_ratio,

    d.topic_rank,

    p.general_traversal_eligible,
    p.setting_filter_eligible,
    p.keyword_rule_version,
    p.rule_version,

    'book-concept-delta-20261202-01',

    d.evidence || jsonb_build_object(

        'selection_policy',
        'frozen-exact-delta-v2.3',

        'original_df',
        d.document_frequency,

        'audit_df',
        d.audit_df,

        'stored_df',
        d.verified_df,

        'df_is_provisional', true,

        'no_historical_df',
        d.no_historical_df,

        'df_alias_count',
        d.df_alias_count

    )

FROM corrected_delta d

CROSS JOIN old_link_policy p;


-- ==========================================
-- 11. 그래프 검증용 현재 노드 및 관계
-- ==========================================

CREATE TEMP TABLE verify_nodes AS

SELECT node_key
FROM serving_v2.node;

CREATE INDEX ON verify_nodes(node_key);


CREATE TEMP TABLE verify_edges AS

SELECT
    edge_key,
    edge_group,
    source_key,
    target_key,
    general_semantic_eligible,
    graph_export_eligible

FROM serving_v2.edge;


CREATE INDEX
ON verify_edges(source_key, target_key);


CREATE TEMP TABLE integration_checks AS

SELECT

    (SELECT COUNT(*) FROM corrected_delta)
        AS expected_links,

    (
        SELECT COUNT(*)
        FROM dictionary_v2.book_content_concept_v3
        WHERE run_id =
            'book-concept-delta-20261202-01'
    ) AS inserted_links,

    (
        SELECT COUNT(*)

        FROM dictionary_v2.book_concept_service_v1 s

        JOIN corrected_delta d
            USING (content_id, concept_id)

    ) AS service_links,

    (
        SELECT COUNT(*)

        FROM verify_edges e

        JOIN corrected_delta d

            ON e.source_key =
                'content:' || d.content_id::text

            AND e.target_key =
                'concept:' || d.concept_id

        WHERE e.edge_group = 'CONTENT_CONCEPT'
          AND e.general_semantic_eligible
          AND e.graph_export_eligible

    ) AS graph_links,

    (
        SELECT COUNT(*)
        FROM dictionary_v2.book_content_concept_v3
    ) AS total_book_links,

    (
        SELECT COUNT(*)
        FROM verify_nodes
        WHERE node_key LIKE 'concept:%'
    ) AS dictionary_concepts;


\echo '=== 신규 관계 실제 서비스 반영 ==='

TABLE integration_checks;


-- ==========================================
-- 12. 그래프 무결성 검사
-- ==========================================

CREATE TEMP TABLE graph_checks AS

SELECT
    'MISSING_ENDPOINT' AS check_name,
    COUNT(*) AS violations

FROM verify_edges e

WHERE NOT EXISTS (
    SELECT 1 FROM verify_nodes n
    WHERE n.node_key = e.source_key
)

OR NOT EXISTS (
    SELECT 1 FROM verify_nodes n
    WHERE n.node_key = e.target_key
)

UNION ALL

SELECT 'DUPLICATE_EDGE_KEY', COUNT(*)

FROM (
    SELECT edge_key
    FROM verify_edges
    GROUP BY edge_key
    HAVING COUNT(*) > 1
) x

UNION ALL

SELECT 'DUPLICATE_NODE_KEY', COUNT(*)

FROM (
    SELECT node_key
    FROM verify_nodes
    GROUP BY node_key
    HAVING COUNT(*) > 1
) x

UNION ALL

SELECT 'ALIAS_NODE_REMAINING', COUNT(*)

FROM verify_nodes n

JOIN dictionary_quality_v1.active_mapping m

    ON n.node_key =
        'concept:' || m.concept_id

WHERE m.concept_id <> m.canonical_concept_id

UNION ALL

SELECT 'NEW_LINK_ALIAS_REFERENCE', COUNT(*)

FROM dictionary_v2.book_content_concept_v3 b

JOIN dictionary_quality_v1.active_mapping m
    USING (concept_id)

WHERE b.run_id =
    'book-concept-delta-20261202-01'

AND m.concept_id <> m.canonical_concept_id;


\echo '=== 그래프 최종 무결성 ==='

TABLE graph_checks;


DO $$
BEGIN

    IF EXISTS (

        SELECT 1 FROM integration_checks

        WHERE inserted_links <> expected_links

           OR service_links <> expected_links

           OR graph_links <> expected_links

           OR total_book_links <>
               188582 + expected_links

           OR dictionary_concepts <> 24273

    ) THEN

        RAISE EXCEPTION
            'Integration count mismatch';

    END IF;


    IF EXISTS (

        SELECT 1 FROM graph_checks
        WHERE violations <> 0

    ) THEN

        RAISE EXCEPTION
            'Graph integrity validation failed';

    END IF;

END
$$;


-- ==========================================
-- 13. 실행 모드
-- ==========================================

\if :apply

COMMIT;

\echo '=== BOOK DELTA V2.3 COMMITTED ==='

\else

ROLLBACK;

\echo '=== BOOK DELTA V2.3 DRY RUN PASSED ==='
\echo '=== INSERT 및 그래프 검증 완료 / DB 변경 없음 ==='

\endif

