\pset pager off

BEGIN;

-- 1. 도서 원작 관계 후보
CREATE VIEW book_ingestion.v_book_work_candidate_v1 AS
SELECT
    m.source_group_id,
    m.content_id,
    c.title AS book_title,
    m.existing_work_id AS entity_id,
    e.entity_name,
    s.film_id,
    s.original_title,
    s.original_type,
    s.author_keys,
    s.credit_ids,
    m.proposed_link_role AS link_role,
    m.title_match_class,
    m.decision,
    m.fact_status,
    m.next_hop_eligible,
    m.rule_version,
    m.evidence
FROM book_ingestion.book_work_match_candidate_v1 m
JOIN book_ingestion.book_original_source_v1 s
    USING (source_group_id)
JOIN public.content c
    ON c.content_id = m.content_id
JOIN public.entity e
    ON e.entity_id = m.existing_work_id
WHERE m.proposed_link_role IN (
    'represents_work', 'based_on', 'contains_work'
)
  AND s.source_status = 'EXISTING_WORK'
  AND m.fact_status = 'proposed'
  AND m.author_match_editions = m.edition_count
  AND m.work_identity_candidates = 1
  AND c.content_type = 'book'
  AND c.merge_status = 'ACTIVE'
  AND e.entity_type = 'WORK';


-- 2. 도서 기여자 및 저자 후보
CREATE VIEW book_ingestion.v_book_author_catalogue_v1 AS
SELECT
    o.content_id,
    c.title AS book_title,
    o.book_edition_id,
    o.isbn13,
    o.author_name,
    o.name_key,
    o.author_role,
    o.role_basis,
    g.author_candidate_id,
    g.identity_status,
    g.identity_risk,
    g.work_count AS name_group_work_count,
    o.publisher,
    o.kdc_code,
    false AS next_hop_eligible,
    o.source,
    o.rule_version,
    o.evidence
FROM book_ingestion.book_author_occurrence_v1 o
JOIN public.content c USING (content_id)
LEFT JOIN book_ingestion.book_author_name_candidate_v1 g
    ON g.name_key = o.name_key
   AND o.role_basis IN (
       'EXPLICIT', 'EXPLICIT_COMPOSITE'
   )
   AND o.author_role IN (
       'author', 'original_author', 'comic_creator'
   )
WHERE c.content_type = 'book'
  AND c.merge_status = 'ACTIVE';


-- 3. 기존 엔터티 + 도서 원작 관계 통합
CREATE VIEW book_ingestion.v_content_entity_catalogue_v1 AS

SELECT
    'CE:' || ce.content_entity_id::text AS relation_key,
    ce.content_entity_id,
    ce.content_id,
    c.title,
    c.content_type::text AS content_type,
    ce.entity_id,
    e.entity_name,
    e.entity_type::text AS entity_type,
    ce.link_role::text AS link_role,
    ce.fact_status::text AS fact_status,
    ce.evidence_status::text AS evidence_status,
    ce.relation_basis::text AS relation_basis,
    ce.next_hop_eligible,
    ce.score::double precision AS score,
    ce.policy_version::text AS policy_version,
    'existing_entity'::text AS source_layer,
    NULL::jsonb AS candidate_evidence
FROM public.content_entity ce
JOIN public.content c USING (content_id)
JOIN public.entity e USING (entity_id)

UNION ALL

SELECT
    'BW:' || b.source_group_id || ':' ||
        b.content_id::text AS relation_key,
    NULL::bigint AS content_entity_id,
    b.content_id,
    b.book_title AS title,
    'book'::text AS content_type,
    b.entity_id,
    b.entity_name,
    'WORK'::text AS entity_type,
    b.link_role::text,
    b.fact_status::text,
    'unchecked'::text AS evidence_status,
    'semantic_inference'::text AS relation_basis,
    false AS next_hop_eligible,
    NULL::double precision AS score,
    b.rule_version AS policy_version,
    'book_original_candidate'::text AS source_layer,
    b.evidence AS candidate_evidence
FROM book_ingestion.v_book_work_candidate_v1 b;


-- 4. 정합성 검증
DO $$
BEGIN
    IF (
        SELECT count(*)
        FROM book_ingestion.v_book_work_candidate_v1
    ) <> 28 THEN
        RAISE EXCEPTION '원작 관계 후보 수 불일치';
    END IF;

    IF (
        SELECT count(*)
        FROM book_ingestion.v_book_author_catalogue_v1
    ) <> 47309 THEN
        RAISE EXCEPTION '기여자 근거 수 불일치';
    END IF;

    IF (
        SELECT count(*)
        FROM book_ingestion.v_content_entity_catalogue_v1
        WHERE source_layer = 'existing_entity'
    ) <> (
        SELECT count(*) FROM public.content_entity
    ) THEN
        RAISE EXCEPTION '기존 엔터티 관계 누락';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM book_ingestion.v_content_entity_catalogue_v1
        WHERE source_layer = 'book_original_candidate'
          AND (
              fact_status <> 'proposed'
              OR next_hop_eligible
          )
    ) THEN
        RAISE EXCEPTION '원작 후보 자동 확정 또는 탐색 허용';
    END IF;

    IF EXISTS (
        SELECT relation_key
        FROM book_ingestion.v_content_entity_catalogue_v1
        GROUP BY relation_key
        HAVING count(*) > 1
    ) THEN
        RAISE EXCEPTION '통합 관계 키 중복';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM book_ingestion.v_book_author_catalogue_v1
        WHERE next_hop_eligible
    ) THEN
        RAISE EXCEPTION '미확정 저자 자동 탐색 허용';
    END IF;

    RAISE NOTICE '전체 정합성 검증: PASS';
END $$;


-- 5. 결과 출력
\echo '=== 도서 원작 관계 ==='

SELECT link_role, fact_status, count(*) AS links
FROM book_ingestion.v_book_work_candidate_v1
GROUP BY 1, 2
ORDER BY 1, 2;


\echo '=== 도서 저자 정보 ==='

SELECT
    author_role,
    role_basis,
    count(*) AS occurrences,
    count(DISTINCT content_id) AS books
FROM book_ingestion.v_book_author_catalogue_v1
GROUP BY 1, 2
ORDER BY occurrences DESC;


\echo '=== 통합 엔터티 관계 ==='

SELECT
    content_type,
    source_layer,
    count(*) AS links,
    count(*) FILTER (
        WHERE next_hop_eligible
    ) AS next_hop_links
FROM book_ingestion.v_content_entity_catalogue_v1
GROUP BY 1, 2
ORDER BY 1, 2;


\echo '=== 영화와 도서의 공통 원작 연결 ==='

SELECT
    c.title AS movie_title,
    b.book_title,
    b.entity_name AS original_work,
    b.link_role,
    b.fact_status
FROM book_ingestion.v_book_work_candidate_v1 b
JOIN public.content c
    ON c.content_id = b.film_id
ORDER BY c.title, b.content_id;


\if :apply
    COMMIT;
    \echo '=== STEP 09_6 COMMIT 완료 ==='
\else
    ROLLBACK;
    \echo '=== STEP 09_6 DRY RUN 완료 ==='
\endif