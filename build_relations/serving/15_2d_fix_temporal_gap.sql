
BEGIN;

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';


-- ============================================================
-- STEP 15_2d
-- Reviewed temporal override
--
-- 1st century <-> 제1차세계대전
--
-- WW1의 원본 연도 구간이 UNRESOLVED 상태이므로
-- 자동 구간 비교 대신 검증된 concept_id를 사용한다.
--
-- 원본 사전 및 관계 데이터 변경 없음.
-- ============================================================

CREATE OR REPLACE VIEW serving_v1.concept_relation AS

WITH missing_temporal AS (

    SELECT DISTINCT
        r.source_layer,
        r.concept_a,
        r.concept_b,
        true AS disjoint

    FROM dictionary_v2.concept_relation_service_v2 r

    WHERE r.source_layer = 'concept_relation_v3'
      AND r.temporal_relation IS NULL
      AND r.general_traversal_eligible IS TRUE

      AND (
          (
              r.concept_a =
                  'C_5d9bf4daf545257a6beb73a9ad97f28e'

              AND r.concept_b =
                  'C_f6110bf0665bb58a5a62c453dd6ed1e8'
          )
          OR
          (
              r.concept_b =
                  'C_5d9bf4daf545257a6beb73a9ad97f28e'

              AND r.concept_a =
                  'C_f6110bf0665bb58a5a62c453dd6ed1e8'
          )
      )
)

SELECT
    'concept:' || r.concept_a AS source_key,

    'concept:' || r.concept_b AS target_key,

    r.relation_status AS status,

    'dictionary_v2.concept_relation_service_v2'::text
        AS status_origin,

    CASE
        WHEN m.disjoint IS TRUE THEN false
        ELSE r.general_traversal_eligible
    END AS traversal_eligible,

    -- 원본 관계 및 보정 근거 보존
    jsonb_strip_nulls(to_jsonb(r))
    ||
    CASE
        WHEN m.disjoint IS TRUE THEN
            jsonb_build_object(
                'serving_temporal_override', true,

                'serving_temporal_relation',
                    'DISJOINT',

                'serving_temporal_check_basis',
                    'serving_v1_reviewed_temporal_override',

                'serving_temporal_review_reason',
                    'CENTURY_1 and WW1 are historically disjoint',

                'original_era_precision',
                    'UNRESOLVED',

                'override_method',
                    'MANUAL_CONCEPT_ID_PAIR'
            )
        ELSE '{}'::jsonb
    END AS evidence,

    -- 기존 관계 속성 유지
    r.concept_a,
    r.concept_b,
    r.rule_id,
    r.weight,
    r.max_similarity,
    r.has_cross,
    r.mutual_rank,
    r.role_a,
    r.role_b,
    r.role_group,
    r.usage_scope,
    r.short_term_risk,

    COALESCE(
        NULLIF(btrim(r.relation_type), ''),
        'RELATED_CONCEPT'
    ) AS relation_type,

    r.rule_version,
    r.created_at,
    r.wikidata_evidence_count,
    r.wikidata_shared_qids,
    r.wikidata_support_status,

    -- 시대 관계 보정
    CASE
        WHEN m.disjoint IS TRUE THEN 'DISJOINT'
        ELSE r.temporal_relation
    END AS temporal_relation,

    CASE
        WHEN m.disjoint IS TRUE THEN true
        ELSE r.block_direct_temporal_hop
    END AS block_direct_temporal_hop,

    CASE
        WHEN m.disjoint IS TRUE THEN false
        ELSE r.temporal_traversal_eligible
    END AS temporal_traversal_eligible,

    CASE
        WHEN m.disjoint IS TRUE THEN false
        ELSE r.general_traversal_eligible
    END AS general_traversal_eligible,

    r.source_layer,
    r.source,
    r.relation_status,

    r.relation_type AS original_relation_type,

    -- 보정 근거 및 원본 정책 보존
    CASE
        WHEN m.disjoint IS TRUE
            THEN 'serving_v1_reviewed_temporal_override'
        ELSE NULL
    END AS temporal_check_basis,

    r.temporal_relation AS original_temporal_relation,

    r.general_traversal_eligible
        AS original_general_traversal_eligible,

    r.block_direct_temporal_hop
        AS original_block_direct_temporal_hop,

    r.temporal_traversal_eligible
        AS original_temporal_traversal_eligible

FROM dictionary_v2.concept_relation_service_v2 r

LEFT JOIN missing_temporal m

    ON m.concept_a = r.concept_a

   AND m.concept_b = r.concept_b

   AND m.source_layer = r.source_layer

   AND r.temporal_relation IS NULL

   AND r.general_traversal_eligible IS TRUE;


-- ============================================================
-- 안전 검증
-- ============================================================

DO $$
DECLARE
    total_rows bigint;
    corrected_rows bigint;
    v3_allowed bigint;
    book_allowed bigint;

BEGIN

    SELECT
        count(*),

        count(*) FILTER (
            WHERE temporal_check_basis =
                'serving_v1_reviewed_temporal_override'
        ),

        count(*) FILTER (
            WHERE source_layer = 'concept_relation_v3'
              AND traversal_eligible IS TRUE
        ),

        count(*) FILTER (
            WHERE source_layer = 'book_concept_relation_v1'
              AND traversal_eligible IS TRUE
        )

    INTO
        total_rows,
        corrected_rows,
        v3_allowed,
        book_allowed

    FROM serving_v1.concept_relation;


    IF total_rows <> 44147
       OR corrected_rows <> 1
       OR v3_allowed <> 39379
       OR book_allowed <> 3507
    THEN

        RAISE EXCEPTION
            'Unexpected result: total=%, corrected=%, v3_allowed=%, book_allowed=%',
            total_rows,
            corrected_rows,
            v3_allowed,
            book_allowed;

    END IF;


    RAISE NOTICE
        'PASS: total=%, corrected=%, v3_allowed=%, book_allowed=%',
        total_rows,
        corrected_rows,
        v3_allowed,
        book_allowed;

END $$;


COMMIT;
