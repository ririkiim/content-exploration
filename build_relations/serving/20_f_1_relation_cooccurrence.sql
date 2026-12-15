\pset pager off
\timing off

BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;

SET LOCAL statement_timeout = '300s';

-- 1. 기존 영화·드라마 개념 관계

WITH relations AS MATERIALIZED (

    SELECT
        LEAST(source_key, target_key) AS pair_low,
        GREATEST(source_key, target_key) AS pair_high,

        rule_id,
        weight,
        max_similarity,
        mutual_rank,
        has_cross,
        short_term_risk,
        traversal_eligible,
        wikidata_evidence_count

    FROM serving_v1.concept_relation

    WHERE source_layer = 'concept_relation_v3'
),

-- 2. 영화·드라마의 개념 연결
-- 도서 확장 관계가 기존 사전 검증에 영향을 주지 않도록 분리

memberships AS MATERIALIZED (

    SELECT DISTINCT
        content_id,
        target_key AS concept_key

    FROM serving_v1.content_concept

    WHERE content_type IN ('movie', 'tv')
),

-- 3. 개념별 등장 작품 수

df AS MATERIALIZED (

    SELECT
        concept_key,
        count(*) AS document_frequency

    FROM memberships

    GROUP BY concept_key
),

-- 4. 개념명 및 언어 판별 정보

labels AS MATERIALIZED (

    SELECT
        target_key AS concept_key,

        string_agg(
            DISTINCT concept_label,
            ' | ' ORDER BY concept_label
        ) AS label_text,

        bool_or(
            concept_label ~ '[가-힣]'
        ) AS has_hangul

    FROM serving_v1.content_concept

    WHERE concept_label IS NOT NULL

    GROUP BY target_key
),

-- 5. 동일 작품 내 공출현 계산

cooccurrence AS MATERIALIZED (

    SELECT
        r.pair_low,
        r.pair_high,

        count(*) AS co_works

    FROM relations r

    JOIN memberships a
        ON a.concept_key = r.pair_low

    JOIN memberships b
        ON b.concept_key = r.pair_high
       AND b.content_id = a.content_id

    GROUP BY
        r.pair_low,
        r.pair_high
),

-- 6. 관계별 검증 신호 통합

features AS MATERIALIZED (

    SELECT
        r.*,

        a.label_text AS label_a,
        b.label_text AS label_b,

        a.has_hangul <> b.has_hangul
            AS cross_lingual,

        coalesce(da.document_frequency, 0)
            AS df_a,

        coalesce(db.document_frequency, 0)
            AS df_b,

        coalesce(co.co_works, 0)
            AS co_works

    FROM relations r

    LEFT JOIN labels a
        ON a.concept_key = r.pair_low

    LEFT JOIN labels b
        ON b.concept_key = r.pair_high

    LEFT JOIN df da
        ON da.concept_key = r.pair_low

    LEFT JOIN df db
        ON db.concept_key = r.pair_high

    LEFT JOIN cooccurrence co
        ON co.pair_low = r.pair_low
       AND co.pair_high = r.pair_high
)

-- 7. 최종 결과 저장

SELECT jsonb_build_object(

    'pair_low', pair_low,
    'pair_high', pair_high,

    'label_a', label_a,
    'label_b', label_b,

    'rule_id', rule_id,
    'weight', weight,
    'max_similarity', max_similarity,
    'mutual_rank', mutual_rank,

    'has_cross', has_cross,
    'cross_lingual', cross_lingual,
    'short_term_risk', short_term_risk,

    'wikidata_evidence_count',
        wikidata_evidence_count,

    'traversal_eligible',
        traversal_eligible,

    'df_a', df_a,
    'df_b', df_b,
    'co_works', co_works,

    'dice',
        round(
            2.0 * co_works
            / nullif(df_a + df_b, 0),
            6
        ),

    'overlap_coefficient',
        round(
            co_works::numeric
            / nullif(least(df_a, df_b), 0),
            6
        )
)

FROM features

ORDER BY
    pair_low,
    pair_high;

ROLLBACK;