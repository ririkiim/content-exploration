
BEGIN;

-- ============================================================
-- 15_2. Concept serving interface
--
-- 기존 확정 관계 및 탐색 정책 재사용
-- 신규 관계 생성 및 원본 데이터 수정 없음
-- ============================================================


-- ============================================================
-- 1. 개념 노드
-- ============================================================

CREATE VIEW serving_v1.concept AS

SELECT
    c.concept_id,

    'concept:' || c.concept_id AS concept_key,

    c.concept_label,
    c.concept_type,
    c.concept_status,
    c.seed_term_id,

    r.search_role,
    r.role_basis,
    r.matched_rule,
    r.rule_version,
    r.short_term_risk,

    c.created_at,
    r.created_at AS role_created_at

FROM dictionary_v2.concept c

LEFT JOIN dictionary_v2.v_concept_role_catalogue_v1 r
    USING (concept_id);


-- ============================================================
-- 2. 콘텐츠 - 개념 관계
-- ============================================================

CREATE VIEW serving_v1.content_concept AS

SELECT
    'content:' || x.content_id::text AS source_key,
    'concept:' || x.concept_id AS target_key,

    'HAS_CONCEPT'::text AS relation_type,

    x.relation_status AS status,

    'dictionary_v2.v_content_concept_catalogue_v1'::text
        AS status_origin,

    x.general_traversal_eligible AS traversal_eligible,

    -- 원본 관계 뷰에 별도 규칙 버전이 없으므로
    -- 임의의 버전을 부여하지 않음
    NULL::text AS rule_version,

    jsonb_strip_nulls(
        jsonb_build_object(
            'source', x.source,
            'source_weight', x.source_weight,
            'isbn_count', x.isbn_count,
            'document_frequency', x.document_frequency,
            'df_ratio', x.df_ratio,
            'topic_rank', x.topic_rank,
            'search_role', x.search_role,
            'short_term_risk', x.short_term_risk
        )
    ) AS evidence,

    -- 기존 컬럼 전체 보존
    x.*

FROM dictionary_v2.v_content_concept_catalogue_v1 x;


-- ============================================================
-- 3. 개념 - 개념 관계
-- ============================================================

CREATE VIEW serving_v1.concept_relation AS

SELECT
    'concept:' || r.concept_a AS source_key,
    'concept:' || r.concept_b AS target_key,

    r.relation_status AS status,

    'dictionary_v2.concept_relation_service_v2'::text
        AS status_origin,

    r.general_traversal_eligible AS traversal_eligible,

    jsonb_strip_nulls(
        jsonb_build_object(
            'source', r.source,
            'rule_id', r.rule_id,
            'weight', r.weight,
            'max_similarity', r.max_similarity,
            'has_cross', r.has_cross,
            'mutual_rank', r.mutual_rank,

            'wikidata_evidence_count',
                r.wikidata_evidence_count,

            'wikidata_shared_qids',
                r.wikidata_shared_qids,

            'wikidata_support_status',
                r.wikidata_support_status,

            'temporal_relation',
                r.temporal_relation,

            'block_direct_temporal_hop',
                r.block_direct_temporal_hop,

            'usage_scope', r.usage_scope
        )
    ) AS evidence,

    -- 관계 유형, 규칙, 점수, 역할,
    -- 시대 충돌 등 기존 컬럼 전체 보존
    r.*

FROM dictionary_v2.concept_relation_service_v2 r;


-- ============================================================
-- 4. 도서 - 배경 개념 관계
--
-- 일반 주제 탐색 관계와 구분하여 유지
-- ============================================================

CREATE VIEW serving_v1.book_concept_setting AS

SELECT
    'content:' || x.content_id::text AS source_key,
    'concept:' || x.concept_id AS target_key,

    x.relation_status AS status,

    'dictionary_v2.book_concept_setting_association_v1'::text
        AS status_origin,

    x.general_traversal_eligible AS traversal_eligible,

    'book_concept_setting_association_v1'::text
        AS source_layer,

    jsonb_strip_nulls(
        jsonb_build_object(
            'source', x.source,
            'source_weight', x.source_weight,
            'isbn_count', x.isbn_count,
            'content_role', x.content_role,
            'search_role', x.search_role
        )
    ) AS evidence,

    x.*

FROM dictionary_v2.book_concept_setting_association_v1 x;


COMMIT;
