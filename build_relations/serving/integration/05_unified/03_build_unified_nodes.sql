BEGIN;

SET LOCAL statement_timeout = '180s';

\pset pager off
\timing on


CREATE SCHEMA IF NOT EXISTS serving_v2;


CREATE VIEW serving_v2.node AS

WITH nodes AS (

    -- 1. 콘텐츠

    SELECT

        content_key AS node_key,

        'CONTENT'::text AS node_type,

        content_type::text AS node_subtype,

        content_id::text AS native_id,

        title::text AS display_label,

        JSONB_BUILD_OBJECT(

            'content_id', content_id,
            'content_type', content_type,
            'original_title', original_title,
            'normalized_title', normalized_title,
            'release_year', release_year,
            'pub_year', pub_year,
            'genres', genres,
            'isbn13', representative_isbn13,
            'publisher', publisher,
            'image_url', image_url,
            'image_source', image_source,
            'has_image', has_image,
            'has_overview', has_overview,
            'merge_status', merge_status

        ) AS properties,

        'serving_v1.content'::text AS source_view

    FROM serving_v1.content


    UNION ALL


    -- 2. 개념

    SELECT

        concept_key,

        'CONCEPT',

        search_role::text,

        concept_id::text,

        concept_label::text,

        JSONB_BUILD_OBJECT(

            'concept_id', concept_id,
            'concept_type', concept_type,
            'concept_status', concept_status,
            'search_role', search_role,
            'role_basis', role_basis,
            'short_term_risk', short_term_risk,
            'seed_term_id', seed_term_id,
            'rule_version', rule_version

        ),

        'serving_v1.concept'

    FROM serving_v1.concept


    UNION ALL


    -- 3. LLM 토픽

    SELECT

        topic_key,

        'TOPIC',

        topic_type::text,

        topic_id::text,

        original_name::text,

        JSONB_BUILD_OBJECT(

            'topic_id', topic_id,
            'content_id', content_id,
            'content_key', content_key,
            'content_type', content_type,
            'normalized_name', normalized_name,
            'context_text', context_text,
            'source_keywords', source_keywords,
            'anchor_concepts', anchor_concepts,
            'release_id', release_id,
            'release_version', release_version,
            'run_id', run_id,
            'evidence_level', evidence_level,
            'confidence', confidence,
            'semantic_review_status',
                semantic_review_status

        ),

        'serving_v1.topic'

    FROM serving_v1.topic


    UNION ALL


    -- 4. 인물 및 작품 엔터티

    SELECT

        entity_key,

        'ENTITY',

        entity_type::text,

        entity_id::text,

        entity_name::text,

        JSONB_BUILD_OBJECT(

            'entity_id', entity_id,
            'entity_type', entity_type,
            'canonical_entity_id',
                canonical_entity_id,
            'wikidata_qid', wikidata_qid

        ),

        'serving_v1.entity'

    FROM serving_v1.entity


    UNION ALL


    -- 5. 도서 저자 후보
    -- 검증된 PERSON과 병합하지 않음

    SELECT

        author_key,

        'AUTHOR',

        'AUTHOR_CANDIDATE',

        author_candidate_id::text,

        author_name::text,

        JSONB_BUILD_OBJECT(

            'author_candidate_id',
                author_candidate_id,
            'observed_names', observed_names,
            'observed_roles', observed_roles,
            'identity_statuses', identity_statuses,
            'identity_risks', identity_risks,
            'contribution_rows', contribution_rows,
            'work_count', work_count,
            'identity_verified', false

        ),

        'serving_v1.author'

    FROM serving_v1.author


    UNION ALL


    -- 6. 시대
    -- 기존 ERA_V1 대신 통합 ERA_V2 사용

    SELECT

        era_key,

        'ERA',

        era_kind::text,

        era_code::text,

        COALESCE(
            NULLIF(display_label_ko, ''),
            canonical_label
        ),

        JSONB_BUILD_OBJECT(

            'era_code', era_code,
            'canonical_label', canonical_label,
            'display_label_ko', display_label_ko,
            'era_kind', era_kind,
            'precision', precision,
            'range_policy', range_policy,
            'parent_era_code', parent_era_code,
            'start_year', start_year,
            'end_year_exclusive',
                end_year_exclusive,
            'effective_start_year',
                effective_start_year,
            'effective_end_year_exclusive',
                effective_end_year_exclusive,
            'effective_interval_basis',
                effective_interval_basis,
            'year_range_filterable',
                year_range_filterable,
            'approximate_range_filterable',
                approximate_range_filterable,
            'temporal_conflict_eligible',
                temporal_conflict_eligible,
            'original_wikidata_qid',
                original_wikidata_qid,
            'wikidata_qid_candidate',
                wikidata_qid_candidate,
            'qid_status', qid_status,
            'rule_version', rule_version

        ),

        'serving_integration_v1.era_v2'

    FROM serving_integration_v1.era_v2

)

SELECT

    node_key,
    node_type,
    node_subtype,
    native_id,

    COALESCE(
        NULLIF(BTRIM(display_label), ''),
        native_id
    ) AS display_label,

    properties,
    source_view,

    NULLIF(BTRIM(display_label), '') IS NULL
        AS label_fallback_used

FROM nodes;


\echo '=== 1. 통합 노드 유형별 현황 ==='

SELECT

    node_type,

    COUNT(*) AS nodes,

    COUNT(DISTINCT node_key) AS unique_keys,

    COUNT(*) FILTER (
        WHERE label_fallback_used
    ) AS fallback_labels

FROM serving_v2.node

GROUP BY node_type

ORDER BY node_type;


\echo '=== 2. 세부 노드 유형 ==='

SELECT

    node_type,

    node_subtype,

    COUNT(*) AS nodes

FROM serving_v2.node

GROUP BY node_type, node_subtype

ORDER BY node_type, nodes DESC;


\echo '=== 3. 노드 샘플 ==='

WITH ranked AS (

    SELECT

        node_key,

        node_type,

        node_subtype,

        native_id,

        display_label,

        source_view,

        ROW_NUMBER() OVER (

            PARTITION BY node_type

            ORDER BY node_key

        ) AS rn

    FROM serving_v2.node

)

SELECT

    node_key,

    node_type,

    node_subtype,

    display_label,

    source_view

FROM ranked

WHERE rn <= 3

ORDER BY node_type, rn;


\echo '=== 4. 통합 노드 무결성 검사 ==='

DO $$
DECLARE

    result RECORD;

BEGIN

    SELECT

        COUNT(*) AS total,

        COUNT(DISTINCT node_key)
            AS unique_keys,

        COUNT(*) FILTER (

            WHERE NULLIF(
                BTRIM(node_key), ''
            ) IS NULL

               OR NULLIF(
                BTRIM(native_id), ''
            ) IS NULL

               OR NULLIF(
                BTRIM(display_label), ''
            ) IS NULL

        ) AS invalid_nodes,

        COUNT(*) FILTER (
            WHERE JSONB_TYPEOF(properties)
                IS DISTINCT FROM 'object'
        ) AS invalid_properties,

        COUNT(*) FILTER (
            WHERE node_type = 'ERA'
        ) AS era_nodes,

        COUNT(*) FILTER (
            WHERE source_view = 'serving_v1.era'
        ) AS legacy_era_nodes

    INTO result

    FROM serving_v2.node;


    IF result.total <> 194814

       OR result.unique_keys <> result.total

       OR result.invalid_nodes <> 0

       OR result.invalid_properties <> 0

       OR result.era_nodes <> 208

       OR result.legacy_era_nodes <> 0

    THEN

        RAISE EXCEPTION
            'Unified node validation failed: %',
            result;

    END IF;


    IF EXISTS (

        SELECT 1

        FROM serving_v2.node

        WHERE SPLIT_PART(node_key, ':', 1)

            IS DISTINCT FROM LOWER(node_type)

    ) THEN

        RAISE EXCEPTION
            'Node key prefix mismatch';

    END IF;


    RAISE NOTICE
        'Unified node validation passed';

END $$;


COMMIT;