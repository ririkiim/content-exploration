\set ON_ERROR_STOP on
\timing off

BEGIN TRANSACTION
    ISOLATION LEVEL REPEATABLE READ
    READ ONLY;

-- ==================================================
-- 1. 스냅샷 무결성 검사
-- ==================================================

DO $$
DECLARE
    v_total bigint;
    v_unique bigint;
    v_self bigint;
    v_missing bigint;
    v_duplicate_concept bigint;
BEGIN

    SELECT
        COUNT(*),
        COUNT(DISTINCT (
            LEAST(source_key, target_key),
            GREATEST(source_key, target_key)
        )),
        COUNT(*) FILTER (
            WHERE source_key = target_key
        )
    INTO
        v_total,
        v_unique,
        v_self
    FROM serving_v1.concept_relation
    WHERE traversal_eligible IS TRUE;

    IF v_total <> 42886 THEN
        RAISE EXCEPTION
            '관계 수 변경: expected=42886, actual=%',
            v_total;
    END IF;

    IF v_total <> v_unique THEN
        RAISE EXCEPTION
            '중복 관계 존재';
    END IF;

    IF v_self <> 0 THEN
        RAISE EXCEPTION
            '자기 참조 관계 존재';
    END IF;

    SELECT COUNT(*)
    INTO v_duplicate_concept
    FROM (
        SELECT concept_key
        FROM serving_v1.concept
        GROUP BY concept_key
        HAVING COUNT(*) > 1
    ) d;

    IF v_duplicate_concept <> 0 THEN
        RAISE EXCEPTION
            'concept_key 중복: %',
            v_duplicate_concept;
    END IF;

    SELECT COUNT(*)
    INTO v_missing
    FROM serving_v1.concept_relation r

    LEFT JOIN serving_v1.concept a
        ON a.concept_key = r.source_key

    LEFT JOIN serving_v1.concept b
        ON b.concept_key = r.target_key

    WHERE r.traversal_eligible IS TRUE

      AND (
          a.concept_key IS NULL
          OR b.concept_key IS NULL

          OR NULLIF(
              BTRIM(a.concept_label), ''
          ) IS NULL

          OR NULLIF(
              BTRIM(b.concept_label), ''
          ) IS NULL
      );

    IF v_missing <> 0 THEN
        RAISE EXCEPTION
            '라벨 누락 관계: %',
            v_missing;
    END IF;

END $$;


-- ==================================================
-- 2. 전체 검증 관계 추출
-- ==================================================

WITH eligible AS (

    SELECT
        r.*,

        a.concept_label AS label_a,
        b.concept_label AS label_b,

        a.concept_type AS concept_type_a,
        b.concept_type AS concept_type_b,

        a.search_role AS search_role_a,
        b.search_role AS search_role_b

    FROM serving_v1.concept_relation r

    JOIN serving_v1.concept a
        ON a.concept_key = r.source_key

    JOIN serving_v1.concept b
        ON b.concept_key = r.target_key

    WHERE r.traversal_eligible IS TRUE

),

canonical AS (

    SELECT

        LEAST(
            source_key, target_key
        ) AS pair_low,

        GREATEST(
            source_key, target_key
        ) AS pair_high,

        CASE
            WHEN source_key < target_key
            THEN label_a
            ELSE label_b
        END AS label_low,

        CASE
            WHEN source_key < target_key
            THEN label_b
            ELSE label_a
        END AS label_high,

        e.*

    FROM eligible e

)

SELECT jsonb_build_object(

    'review_id',
    'FULL-' || MD5(
        pair_low || '|' || pair_high
    ),

    'concept_a', pair_low,
    'concept_b', pair_high,

    'label_a', label_low,
    'label_b', label_high,

    'relations',
    jsonb_build_array(
        label_low || ' → ' || label_high
    ),

    'rule_id', rule_id,

    'source_layer', source_layer,

    'weight', weight,

    'max_similarity', max_similarity,

    'mutual_rank', mutual_rank,

    'has_cross', has_cross,

    'short_term_risk', short_term_risk,

    'role_group', role_group,

    'usage_scope', usage_scope,

    'relation_type', relation_type,

    'rule_version', rule_version,

    'wikidata_evidence_count',
    wikidata_evidence_count,

    'temporal_relation',
    temporal_relation,

    'block_direct_temporal_hop',
    block_direct_temporal_hop,

    'traversal_eligible',
    traversal_eligible,

    'general_traversal_eligible',
    general_traversal_eligible,

    'temporal_traversal_eligible',
    temporal_traversal_eligible,

    'original_source_key',
    source_key,

    'original_target_key',
    target_key,

    'evidence', evidence

)::text

FROM canonical

ORDER BY pair_low, pair_high;

COMMIT;