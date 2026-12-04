
BEGIN ISOLATION LEVEL REPEATABLE READ;

SET LOCAL max_parallel_workers_per_gather = 0;
SET LOCAL work_mem = '64MB';
SET LOCAL statement_timeout = '300s';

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


ROLLBACK;

