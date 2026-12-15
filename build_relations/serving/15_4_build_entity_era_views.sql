
BEGIN;

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';


-- ============================================================
-- 1. 원본 엔터티 - 대표 엔터티 매핑
-- ============================================================

CREATE OR REPLACE VIEW serving_v1.entity_map AS

SELECT
    e.entity_id AS original_entity_id,

    COALESCE(
        e.canonical_entity_id,
        e.entity_id
    ) AS canonical_entity_id,

    e.entity_name AS original_entity_name,
    e.entity_type,

    COALESCE(
        e.canonical_entity_id <> e.entity_id,
        false
    ) AS is_remapped

FROM public.entity e;


-- ============================================================
-- 2. 대표 엔터티 노드
-- ============================================================

CREATE OR REPLACE VIEW serving_v1.entity AS

SELECT
    'entity:' || e.entity_id::text AS entity_key,
    e.*

FROM public.entity e

WHERE e.canonical_entity_id IS NULL
   OR e.canonical_entity_id = e.entity_id;


-- ============================================================
-- 3. 콘텐츠 - 엔터티 관계
--
-- 기존 관계와 근거를 보존한다.
-- 대표 ID 기준으로 그래프 연결 키를 생성한다.
-- ============================================================

CREATE OR REPLACE VIEW serving_v1.content_entity AS

SELECT
    'content:' || x.content_id::text AS source_key,

    'entity:' || COALESCE(
        m.canonical_entity_id,
        x.entity_id
    )::text AS target_key,

    upper(x.link_role) AS relation_type,

    x.fact_status AS status,

    'book_ingestion.v_content_entity_catalogue_v1'::text
        AS status_origin,

    x.next_hop_eligible AS traversal_eligible,

    x.policy_version AS rule_version,

    jsonb_strip_nulls(
        to_jsonb(x)
        ||
        jsonb_build_object(
            'original_entity_id', x.entity_id,
            'canonical_entity_id',
                COALESCE(m.canonical_entity_id, x.entity_id)
        )
    ) AS evidence,

    COALESCE(
        m.canonical_entity_id,
        x.entity_id
    ) AS canonical_entity_id,

    x.*

FROM book_ingestion.v_content_entity_catalogue_v1 x

LEFT JOIN serving_v1.entity_map m
    ON m.original_entity_id = x.entity_id;


-- ============================================================
-- 4. 엔터티 - 엔터티 관계
-- ============================================================

CREATE OR REPLACE VIEW serving_v1.entity_relation AS

SELECT
    'entity:' || COALESCE(
        a.canonical_entity_id,
        r.from_entity_id
    )::text AS source_key,

    'entity:' || COALESCE(
        b.canonical_entity_id,
        r.to_entity_id
    )::text AS target_key,

    r.fact_status AS status,

    'public.entity_relation'::text AS status_origin,

    r.next_hop_eligible AS traversal_eligible,

    'entity_relation'::text AS source_layer,

    r.policy_version AS rule_version,

    jsonb_strip_nulls(to_jsonb(r)) AS evidence,

    COALESCE(
        a.canonical_entity_id,
        r.from_entity_id
    ) AS canonical_from_entity_id,

    COALESCE(
        b.canonical_entity_id,
        r.to_entity_id
    ) AS canonical_to_entity_id,

    r.*

FROM public.entity_relation r

LEFT JOIN serving_v1.entity_map a
    ON a.original_entity_id = r.from_entity_id

LEFT JOIN serving_v1.entity_map b
    ON b.original_entity_id = r.to_entity_id;


-- ============================================================
-- 5. 도서 저자 후보 노드
--
-- 이름만으로 PERSON 엔터티와 병합하지 않는다.
-- author_candidate_id 기준으로 노드를 생성한다.
-- ============================================================

CREATE OR REPLACE VIEW serving_v1.author AS

SELECT
    'author:' || author_candidate_id AS author_key,

    author_candidate_id,

    min(author_name) AS author_name,

    array_agg(
        DISTINCT author_name
        ORDER BY author_name
    ) AS observed_names,

    array_agg(
        DISTINCT author_role
        ORDER BY author_role
    ) AS observed_roles,

    array_agg(
        DISTINCT identity_status
    ) AS identity_statuses,

    array_agg(
        DISTINCT identity_risk
    ) AS identity_risks,

    count(*) AS contribution_rows,

    count(DISTINCT content_id) AS work_count

FROM book_ingestion.v_book_author_catalogue_v1

WHERE author_candidate_id IS NOT NULL

GROUP BY author_candidate_id;


-- ============================================================
-- 6. 도서 - 저자 및 기여자 관계
--
-- 후보 ID가 없는 기여자도 상세 정보용으로 보존한다.
-- target_key가 NULL인 행은 그래프 간선이 아니다.
-- ============================================================

CREATE OR REPLACE VIEW serving_v1.content_author AS

SELECT
    'content:' || x.content_id::text AS source_key,

    CASE
        WHEN x.author_candidate_id IS NOT NULL
        THEN 'author:' || x.author_candidate_id
    END AS target_key,

    'HAS_CONTRIBUTOR'::text AS relation_type,

    CASE
        WHEN x.author_candidate_id IS NOT NULL
            THEN COALESCE(x.identity_status, 'UNKNOWN')
        WHEN x.author_role = 'illustrator'
            THEN 'NOT_APPLICABLE_ROLE'
        WHEN x.role_basis LIKE 'INFERRED_%'
            THEN 'INFERRED_ROLE_NO_CANDIDATE'
        ELSE 'NO_CANDIDATE'
    END AS status,

    'book_ingestion.v_book_author_catalogue_v1'::text
        AS status_origin,

    (
        x.author_candidate_id IS NOT NULL
        AND x.next_hop_eligible IS TRUE
    ) AS traversal_eligible,

    'book_author_catalogue_v1'::text AS source_layer,

    x.rule_version,

    jsonb_strip_nulls(
        to_jsonb(x)
    ) AS evidence,

    (x.author_candidate_id IS NOT NULL)
        AS has_graph_endpoint,

    x.content_id,
    x.book_title,
    x.book_edition_id,
    x.isbn13,
    x.author_name,
    x.name_key,
    x.author_role,
    x.role_basis,
    x.author_candidate_id,

    CASE
        WHEN x.author_candidate_id IS NOT NULL
            THEN COALESCE(x.identity_status, 'UNKNOWN')
        WHEN x.author_role = 'illustrator'
            THEN 'NOT_APPLICABLE_ROLE'
        WHEN x.role_basis LIKE 'INFERRED_%'
            THEN 'INFERRED_ROLE_NO_CANDIDATE'
        ELSE 'NO_CANDIDATE'
    END AS identity_status,

    x.identity_status AS original_identity_status,

    x.identity_risk,
    x.name_group_work_count,
    x.publisher,
    x.kdc_code,
    x.next_hop_eligible,
    x.source,

    x.evidence AS original_evidence

FROM book_ingestion.v_book_author_catalogue_v1 x;


-- ============================================================
-- 7. 시대 노드
--
-- 현재 시대 사전 build_id를 고정한다.
--
-- 원본 구간과 상속 구간을 분리한다.
-- DECADE / CENTURY 부모만 근사 구간 상속을 허용한다.
-- ============================================================

CREATE OR REPLACE VIEW serving_v1.era AS

WITH base AS (

    SELECT
        n.*,

        p.precision AS parent_precision,

        p.start_year AS parent_start_year,

        p.end_year_exclusive
            AS parent_end_year_exclusive,

        b.policy_version,

        COALESCE(
            n.start_year < n.end_year_exclusive,
            false
        ) AS own_range_valid,

        COALESCE(
            n.precision = 'PARENT_ONLY'
            AND p.precision IN ('DECADE', 'CENTURY')
            AND p.start_year < p.end_year_exclusive,
            false
        ) AS parent_range_inheritable

    FROM dictionary_v2.era_node_v1 n

    LEFT JOIN dictionary_v2.era_node_v1 p
        ON p.era_code = n.parent_era_code
       AND p.build_id = n.build_id

    LEFT JOIN dictionary_v2.era_build_v1 b
        ON b.build_id = n.build_id

    WHERE n.build_id = '20261127T095456Z_b8187880'
)

SELECT
    'era:' || n.era_code AS era_key,

    n.*,

    (
        n.own_range_valid
        AND n.precision <> 'CONVENTIONAL_YEAR_ENVELOPE'
    ) AS year_range_filterable,

    (
        n.own_range_valid
        OR n.parent_range_inheritable
    ) AS approximate_range_filterable,

    CASE
        WHEN n.own_range_valid
            THEN n.start_year

        WHEN n.parent_range_inheritable
            THEN n.parent_start_year
    END AS effective_start_year,

    CASE
        WHEN n.own_range_valid
            THEN n.end_year_exclusive

        WHEN n.parent_range_inheritable
            THEN n.parent_end_year_exclusive
    END AS effective_end_year_exclusive,

    CASE
        WHEN n.own_range_valid THEN 'OWN'
        WHEN n.parent_range_inheritable THEN 'PARENT'
        ELSE 'NONE'
    END AS effective_interval_basis

FROM base n;


-- ============================================================
-- 8. 시대 검색 별칭
-- ============================================================

CREATE OR REPLACE VIEW serving_v1.era_alias AS

SELECT
    n.era_key,
    a.*

FROM dictionary_v2.era_alias_v1 a

JOIN serving_v1.era n
    ON n.era_code = a.era_code
   AND n.build_id = a.build_id;


-- ============================================================
-- 9. 시대 - 시대 관계
--
-- 명시적인 부모 관계와 시간 구간 포함 관계를 구분한다.
-- 일반 주제 탐색의 중간 간선으로 사용하지 않는다.
-- ============================================================

CREATE OR REPLACE VIEW serving_v1.era_relation AS

SELECT
    c.era_key AS source_key,
    p.era_key AS target_key,

    'PARENT_ERA'::text AS relation_type,

    'DECLARED_PARENT'::text AS status,

    'dictionary_v2.era_node_v1'::text AS status_origin,

    false AS traversal_eligible,

    true AS hierarchy_filter_eligible,

    'era_parent'::text AS source_layer,

    c.policy_version AS rule_version,

    jsonb_build_object(
        'child_era_code', c.era_code,
        'parent_era_code', p.era_code,
        'build_id', c.build_id
    ) AS evidence,

    c.era_code AS child_era_code,

    p.era_code AS parent_era_code,

    c.build_id

FROM serving_v1.era c

JOIN serving_v1.era p
    ON p.era_code = c.parent_era_code
   AND p.build_id = c.build_id

UNION ALL

SELECT
    c.era_key,
    p.era_key,

    'TEMPORAL_WITHIN'::text,

    'DERIVED_WITHIN'::text,

    'dictionary_v2.era_temporal_within_v1'::text,

    false,

    false,

    'era_temporal_within'::text,

    c.policy_version,

    jsonb_strip_nulls(to_jsonb(r)),

    r.child_era_code,

    r.parent_era_code,

    c.build_id

FROM dictionary_v2.era_temporal_within_v1 r

JOIN serving_v1.era c
    ON c.era_code = r.child_era_code

JOIN serving_v1.era p
    ON p.era_code = r.parent_era_code
   AND p.build_id = c.build_id;


-- ============================================================
-- 10. LLM 시대 매핑 전체 기록
--
-- MAPPED뿐 아니라 UNMATCHED, AMBIGUOUS,
-- RELATIVE_TIME 등의 원본 상태를 보존한다.
-- ============================================================

CREATE OR REPLACE VIEW serving_v1.era_llm_mapping AS

SELECT
    c.content_type::text AS content_type,
    a.*

FROM enrichment.active_era_mappings_v1 a

LEFT JOIN public.content c
    ON c.content_id = a.content_id

WHERE a.build_id = '20261127T095456Z_b8187880';


-- ============================================================
-- 11. 콘텐츠 - 시대 관계 통합
--
-- A. 기존 영화 / 드라마 키워드 시대 관계
-- B. 도서 SETTING 및 TOPIC에서 파생된 시대 관계
-- C. LLM 기반 MAPPED 시대 관계
--
-- 키워드 근거를 확정된 배경 정보로 승격하지 않는다.
-- ============================================================

CREATE OR REPLACE VIEW serving_v1.content_era AS

WITH book_concepts AS (

    SELECT
        x.content_id,
        x.concept_id,

        'book_setting_association'::text
            AS source_layer,

        to_jsonb(x) AS original_evidence

    FROM dictionary_v2.book_concept_setting_association_v1 x

    UNION ALL

    SELECT
        x.content_id,
        x.concept_id,

        'book_content_concept'::text,

        to_jsonb(x)

    FROM dictionary_v2.v_content_concept_catalogue_v1 x

    WHERE x.content_type = 'book'
),

keyword_links AS (

    -- 기존 영화 / 드라마 시대 관계

    SELECT
        k.content_id,
        k.content_type::text AS content_type,
        k.concept_id,
        k.era_code,
        k.build_id,
        k.content_role,
        k.mapping_status,

        'existing_keyword_era'::text AS source_layer,

        'dictionary_v2.content_era_from_keyword_v1'::text
            AS status_origin,

        k.evidence_source,

        to_jsonb(k) AS original_evidence

    FROM dictionary_v2.content_era_from_keyword_v1 k

    WHERE k.build_id = '20261127T095456Z_b8187880'

    UNION ALL

    -- 도서 개념에서 시대 관계 파생

    SELECT
        bc.content_id,

        'book'::text,

        bc.concept_id,

        ce.era_code,

        ce.build_id,

        ce.content_role,

        ce.mapping_status,

        bc.source_layer,

        'dictionary_v2.concept_era_v1'::text,

        'book_concept'::text,

        jsonb_build_object(
            'book_concept_evidence', bc.original_evidence,
            'era_mapping_evidence', to_jsonb(ce)
        )

    FROM book_concepts bc

    JOIN dictionary_v2.concept_era_v1 ce
        ON ce.concept_id = bc.concept_id

    WHERE ce.build_id = '20261127T095456Z_b8187880'
),

all_links AS (

    SELECT
        k.content_id,
        k.content_type,
        k.concept_id,

        NULL::bigint AS setting_id,

        k.era_code,
        k.build_id,
        k.content_role,
        k.mapping_status,

        'ERA_ASSOCIATION'::text AS relation_type,

        k.source_layer,
        k.status_origin,
        k.evidence_source,

        -- 키워드만으로 실제 배경임을 확정하지 않음
        false AS setting_filter_eligible,

        COALESCE(
            k.mapping_status = 'PROVISIONAL',
            false
        ) AS era_association_filter_eligible,

        k.original_evidence AS evidence

    FROM keyword_links k

    UNION ALL

    SELECT
        a.content_id,
        a.content_type,

        NULL::text AS concept_id,

        a.setting_id,

        a.era_code,
        a.build_id,

        a.role AS content_role,

        a.mapping_status,

        COALESCE(
            a.graph_relation_type,
            'ERA_ASSOCIATION'
        ) AS relation_type,

        'llm_era_mapping'::text,

        'enrichment.active_era_mappings_v1'::text,

        a.evidence_source,

        (
            a.role = 'setting'
            AND a.role_filter_eligible IS TRUE
        ) AS setting_filter_eligible,

        true AS era_association_filter_eligible,

        to_jsonb(a) AS evidence

    FROM serving_v1.era_llm_mapping a

    WHERE a.mapping_status = 'MAPPED'
      AND a.era_code IS NOT NULL
)

SELECT
    'content:' || x.content_id::text AS source_key,

    n.era_key AS target_key,

    x.mapping_status AS status,

    false AS traversal_eligible,

    n.policy_version AS rule_version,

    n.canonical_label,
    n.era_kind,
    n.precision,
    n.parent_era_code,

    n.start_year,
    n.end_year_exclusive,

    n.effective_start_year,
    n.effective_end_year_exclusive,
    n.effective_interval_basis,


    n.year_range_filterable,
    n.approximate_range_filterable,

    x.*,

    -- 도서 시대 관련성의 노이즈 위험 표시
    (
        x.content_type = 'book'
        AND x.source_layer IN (
            'book_setting_association',
            'book_content_concept'
        )
        AND (
            n.precision = 'YEAR'
            OR n.era_code IN (
                'CENTURY_20',
                'CENTURY_21'
            )
        )
    ) AS bibliographic_noise_risk,

    -- 그래프 표시용 내보내기 허용 여부
    (
        x.era_association_filter_eligible IS TRUE

        AND NOT (
            x.content_type = 'book'
            AND x.source_layer IN (
                'book_setting_association',
                'book_content_concept'
            )
            AND (
                n.precision = 'YEAR'
                OR n.era_code IN (
                    'CENTURY_20',
                    'CENTURY_21'
                )
            )
        )
    ) AS graph_export_eligible,

    -- RAG 검색용 본문 포함 여부
    (
        x.era_association_filter_eligible IS TRUE

        AND NOT (
            x.content_type = 'book'
            AND x.source_layer IN (
                'book_setting_association',
                'book_content_concept'
            )
            AND (
                n.precision = 'YEAR'
                OR n.era_code IN (
                    'CENTURY_20',
                    'CENTURY_21'
                )
            )
        )
    ) AS rag_text_eligible

FROM all_links x


JOIN serving_v1.era n
    ON n.era_code = x.era_code
   AND n.build_id = x.build_id;


-- ============================================================
-- 12. 키워드 - LLM 시대 정보 차이
-- ============================================================

CREATE OR REPLACE VIEW serving_v1.era_source_difference AS

SELECT
    'content:' || d.content_id::text AS content_key,
    d.*

FROM dictionary_v2.era_source_difference_v1 d

WHERE d.build_id = '20261127T095456Z_b8187880';


COMMIT;
