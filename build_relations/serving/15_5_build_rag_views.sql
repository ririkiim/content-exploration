
BEGIN;

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '1200s';


-- ============================================================
-- STEP 15_5
-- Content-level RAG document
--
-- 콘텐츠 1개당 문서 1개
-- 개별 관계를 먼저 집계한 후 콘텐츠에 연결하여
-- 다중 JOIN에 의한 관계 행 증가를 방지한다.
-- ============================================================

CREATE MATERIALIZED VIEW serving_v1.rag_document AS

WITH

-- ============================================================
-- 1. 콘텐츠 개념
-- ============================================================

concept_items AS (

    SELECT DISTINCT
        content_id,
        concept_id,
        concept_label,
        search_role,
        traversal_eligible

    FROM serving_v1.content_concept

),

concept_agg AS (

    SELECT
        content_id,

        string_agg(
            DISTINCT concept_label,
            ', ' ORDER BY concept_label
        ) FILTER (
            WHERE traversal_eligible IS TRUE
        ) AS topic_keywords_text,

        jsonb_agg(
            jsonb_build_object(
                'concept_id', concept_id,
                'label', concept_label,
                'search_role', search_role,
                'traversal_eligible', traversal_eligible
            )
            ORDER BY search_role, concept_label, concept_id
        ) AS concepts,

        count(*) AS concept_count

    FROM concept_items

    GROUP BY content_id

),


-- ============================================================
-- 2. LLM 추출 토픽
-- ============================================================

topic_agg AS (

    SELECT
        content_id,

        string_agg(
            concat(
                original_name,

                CASE
                    WHEN NULLIF(btrim(context_text), '') IS NOT NULL
                    THEN ': ' || context_text
                    ELSE ''
                END
            ),

            E'\n' ORDER BY topic_id

        ) AS topics_text,

        jsonb_agg(
            jsonb_strip_nulls(
                jsonb_build_object(
                    'topic_id', topic_id,
                    'topic_key', topic_key,
                    'name', original_name,
                    'normalized_name', normalized_name,
                    'topic_type', topic_type,
                    'context', context_text,
                    'evidence_level', evidence_level,
                    'confidence', confidence,
                    'semantic_review_status',
                        semantic_review_status,
                    'release_id', release_id,
                    'release_version', release_version
                )
            )
            ORDER BY topic_id
        ) AS topics,

        count(*) AS topic_count

    FROM serving_v1.topic

    GROUP BY content_id

),


-- ============================================================
-- 3. 콘텐츠 - 엔터티
-- ============================================================

entity_items AS (

    SELECT DISTINCT
        r.content_id,
        r.canonical_entity_id,

        e.entity_name,
        e.entity_type,

        r.link_role,
        r.fact_status,
        r.evidence_status,
        r.traversal_eligible

    FROM serving_v1.content_entity r

    JOIN serving_v1.entity e
        ON e.entity_id = r.canonical_entity_id

),

entity_agg AS (

    SELECT
        content_id,

        string_agg(
            concat(link_role, ': ', entity_name),

            ', ' ORDER BY link_role, entity_name

        ) FILTER (
            WHERE fact_status = 'verified'
              AND evidence_status = 'checked'

        ) AS verified_entities_text,

        string_agg(
            concat(link_role, ': ', entity_name),

            ', ' ORDER BY link_role, entity_name

        ) FILTER (
            WHERE fact_status = 'proposed'
              AND link_role IN (
                  'cast',
                  'director',
                  'screenwriter'
              )

        ) AS unverified_credits_text,

        jsonb_agg(
            jsonb_strip_nulls(
                jsonb_build_object(
                    'entity_id', canonical_entity_id,
                    'entity_name', entity_name,
                    'entity_type', entity_type,
                    'link_role', link_role,
                    'fact_status', fact_status,
                    'evidence_status', evidence_status,
                    'traversal_eligible', traversal_eligible
                )
            )

            ORDER BY link_role, entity_name, canonical_entity_id

        ) AS entities,

        count(*) AS entity_count

    FROM entity_items

    GROUP BY content_id

),


-- ============================================================
-- 4. 도서 저자 및 기여자
--
-- 저자 이름은 출처의 기여자 정보이며,
-- 동일 인물 식별이 완료되었다는 의미가 아니다.
-- ============================================================

author_items AS (

    SELECT DISTINCT
        content_id,
        author_candidate_id,
        author_name,
        COALESCE(
            NULLIF(
                btrim(
                    regexp_replace(
                        author_name,
                        $re$([[:space:]]+글[[:space:]]*[·・,][[:space:]]*그림|[[:space:]]*\[[[:space:]]*(편|엮음|편저)[[:space:]]*\])[[:space:]]*$re$,
                        ''
                    )
                ),
                ''
            ),
            author_name
        ) AS author_name_display,
        author_role,
        role_basis,
        identity_status,
        identity_risk,
        has_graph_endpoint

    FROM serving_v1.content_author

),

author_agg AS (

    SELECT
        content_id,

        string_agg(
            DISTINCT concat(
                author_role,
                ': ',
                author_name_display
            ),

            ', ' ORDER BY concat(
                author_role,
                ': ',
                author_name_display
            )

        ) AS contributors_text,

        jsonb_agg(
            jsonb_strip_nulls(
                jsonb_build_object(
                    'author_candidate_id',
                        author_candidate_id,
                    'author_name', author_name,
                    'author_name_display', author_name_display,
                    'author_role', author_role,
                    'role_basis', role_basis,
                    'identity_status', identity_status,
                    'identity_risk', identity_risk,
                    'has_graph_endpoint', has_graph_endpoint
                )
            )

            ORDER BY author_role, author_name

        ) AS contributors,

        count(*) AS contributor_count

    FROM author_items

    GROUP BY content_id

),


-- ============================================================
-- 5. 콘텐츠 - 시대
--
-- 배경 관계와 시대 관련성 관계를 구분한다.
-- 같은 시대의 복수 근거는 원본 content_era에서 조회한다.
-- ============================================================

era_items AS (

    SELECT DISTINCT
        content_id,
        era_code,
        canonical_label,
        relation_type,
        content_role,
        mapping_status,

        source_layer,
        evidence_source,

        setting_filter_eligible,
        era_association_filter_eligible,

        year_range_filterable,
        approximate_range_filterable,

        bibliographic_noise_risk,
        graph_export_eligible,
        rag_text_eligible,

        concat(
            canonical_label,
            ' (',

            CASE
                WHEN source_layer = 'llm_era_mapping'
                    THEN 'LLM 추출'

                WHEN source_layer IN (
                    'book_content_concept',
                    'book_setting_association'
                )
                    THEN '도서 개념 기반'

                WHEN source_layer = 'existing_keyword_era'
                    THEN '키워드 기반'

                ELSE source_layer
            END,

            ', ',
            relation_type,

            ', ',
            mapping_status,

            ')'

        ) AS era_text_label

    FROM serving_v1.content_era

),

era_agg AS (

    SELECT
        content_id,

        -- 실제 배경 필터가 허용된 시대

        string_agg(
            DISTINCT era_text_label,
            ', ' ORDER BY era_text_label

        ) FILTER (
            WHERE setting_filter_eligible IS TRUE
              AND rag_text_eligible IS TRUE

        ) AS setting_text,


        -- 배경 확정이 아닌 시대 관련 정보

        string_agg(
            DISTINCT era_text_label,
            ', ' ORDER BY era_text_label

        ) FILTER (
            WHERE era_association_filter_eligible IS TRUE
              AND setting_filter_eligible IS NOT TRUE
              AND rag_text_eligible IS TRUE

        ) AS era_associations_text,


        -- 구조화된 시대 메타데이터
        -- 활용 제한 관계도 원본 상태를 보존한다.

        jsonb_agg(

            jsonb_strip_nulls(

                jsonb_build_object(

                    'era_code', era_code,
                    'label', canonical_label,

                    'relation_type', relation_type,
                    'content_role', content_role,
                    'mapping_status', mapping_status,

                    'source_layer', source_layer,
                    'evidence_source', evidence_source,

                    'setting_filter_eligible',
                        setting_filter_eligible,

                    'era_association_filter_eligible',
                        era_association_filter_eligible,

                    'year_range_filterable',
                        year_range_filterable,

                    'approximate_range_filterable',
                        approximate_range_filterable,

                    'bibliographic_noise_risk',
                        bibliographic_noise_risk,

                    'graph_export_eligible',
                        graph_export_eligible,

                    'rag_text_eligible',
                        rag_text_eligible

                )

            )

            ORDER BY era_code, relation_type, source_layer

        ) AS eras,


        count(DISTINCT era_code) AS era_count

    FROM era_items

    GROUP BY content_id

)




-- ============================================================
-- 6. 최종 콘텐츠별 RAG 문서
-- ============================================================

SELECT

    'rag:content:' || c.content_id::text
        AS document_id,

    c.content_id,

    c.content_key,

    c.content_type,

    c.title,

    c.normalized_title,

    CASE
        WHEN c.content_type = 'book'
        AND NULLIF(btrim(c.normalized_title), '') IS NOT NULL

        THEN 'book_title:' || c.normalized_title

        ELSE NULL
    END AS title_group_hint,

    'rag-document-v1.0'::text
        AS document_version,


    -- --------------------------------------------------------
    -- 검색 및 임베딩용 텍스트
    -- --------------------------------------------------------

    concat_ws(
        E'\n',

        '제목: ' || c.title,

        '콘텐츠 유형: ' || c.content_type,

        CASE
            WHEN NULLIF(btrim(c.original_title), '') IS NOT NULL

            THEN '원제: ' || c.original_title
        END,

        CASE
            WHEN c.content_type = 'book'

             AND c.pub_year IS NOT NULL

            THEN '출판 연도: ' || c.pub_year::text

            WHEN c.content_type <> 'book'

             AND c.release_year IS NOT NULL

            THEN '공개 연도: ' || c.release_year::text
        END,

        CASE
            WHEN NULLIF(btrim(c.publisher), '') IS NOT NULL

            THEN '출판사: ' || c.publisher
        END,

        CASE
            WHEN NULLIF(btrim(c.overview), '') IS NOT NULL

            THEN '작품 소개: ' || c.overview
        END,

        CASE
            WHEN k.topic_keywords_text IS NOT NULL

            THEN '관련 개념: ' || k.topic_keywords_text
        END,

        CASE
            WHEN t.topics_text IS NOT NULL

            THEN 'LLM 추출 주제:' || E'\n' || t.topics_text
        END,

        CASE
            WHEN e.verified_entities_text IS NOT NULL

            THEN '검증된 엔터티 관계: '
                 || e.verified_entities_text
        END,

        CASE
            WHEN e.unverified_credits_text IS NOT NULL

            THEN '출처 기반 크레딧(미검증): '
                 || e.unverified_credits_text
        END,

        CASE
            WHEN a.contributors_text IS NOT NULL

            THEN '도서 기여자 정보(인물 식별 미확정 포함): '
                 || a.contributors_text
        END,

        CASE
            WHEN er.setting_text IS NOT NULL

            THEN '배경 필터 허용 시대: '
                 || er.setting_text
        END,

        CASE
            WHEN er.era_associations_text IS NOT NULL

            THEN '시대 관련 정보(배경 확정 아님): '
                 || er.era_associations_text
        END

    ) AS document_text,


    -- --------------------------------------------------------
    -- 구조화된 메타데이터
    -- --------------------------------------------------------

    jsonb_strip_nulls(

        jsonb_build_object(

            'content_id', c.content_id,
            'content_key', c.content_key,
            'content_type', c.content_type,

            'title', c.title,
            'original_title', c.original_title,
            'normalized_title', c.normalized_title,

            'title_group_hint',
                CASE
                    WHEN c.content_type = 'book'
                    AND NULLIF(btrim(c.normalized_title), '') IS NOT NULL
                    THEN 'book_title:' || c.normalized_title
                    ELSE NULL
                END,
            
            'release_year', c.release_year,

            'overview', c.overview,
            'genres', c.genres,

            'representative_edition_id',
                c.representative_edition_id,

            'representative_isbn13',
                c.representative_isbn13,

            'publisher', c.publisher,
            'pub_year', c.pub_year,

            'description_source',
                c.description_source,

            'image_url', c.image_url,
            'image_source', c.image_source,

            'concepts',
                COALESCE(k.concepts, '[]'::jsonb),

            'topics',
                COALESCE(t.topics, '[]'::jsonb),

            'entities',
                COALESCE(e.entities, '[]'::jsonb),

            'contributors',
                COALESCE(a.contributors, '[]'::jsonb),

            'eras',
                COALESCE(er.eras, '[]'::jsonb)

        )

    ) AS metadata,


    -- --------------------------------------------------------
    -- 문서 커버리지 확인용 필드
    -- --------------------------------------------------------

    c.has_overview,

    c.has_image,

    COALESCE(k.concept_count, 0)
        AS concept_count,

    COALESCE(t.topic_count, 0)
        AS topic_count,

    COALESCE(e.entity_count, 0)
        AS entity_count,

    COALESCE(a.contributor_count, 0)
        AS contributor_count,

    COALESCE(er.era_count, 0)
        AS era_count,

    (COALESCE(t.topic_count, 0) > 0)
        AS has_llm_topic


FROM serving_v1.content c

LEFT JOIN concept_agg k
    ON k.content_id = c.content_id

LEFT JOIN topic_agg t
    ON t.content_id = c.content_id

LEFT JOIN entity_agg e
    ON e.content_id = c.content_id

LEFT JOIN author_agg a
    ON a.content_id = c.content_id

LEFT JOIN era_agg er
    ON er.content_id = c.content_id;

CREATE UNIQUE INDEX rag_document_content_id_uidx
ON serving_v1.rag_document (content_id);

CREATE INDEX rag_document_content_type_idx
ON serving_v1.rag_document (content_type);

ANALYZE serving_v1.rag_document;

COMMIT;

