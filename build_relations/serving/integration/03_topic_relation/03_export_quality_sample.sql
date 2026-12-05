BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;

SET LOCAL statement_timeout = '30s';

WITH edges AS MATERIALIZED (

    SELECT
        r.*,

        LEAST(
            source_topic_id,
            target_topic_id
        ) AS topic_low,

        GREATEST(
            source_topic_id,
            target_topic_id
        ) AS topic_high

    FROM serving_v1.topic_relation r

    WHERE selected_for_service IS TRUE

),

-- 역방향 중복 제거

unique_pairs AS MATERIALIZED (

    SELECT DISTINCT ON (
        topic_low,
        topic_high
    )
        *

    FROM edges

    ORDER BY
        topic_low,
        topic_high,
        score DESC,
        edge_id

),

-- CE 점수 구간 분류

banded AS (

    SELECT
        *,

        CASE
            WHEN score >= 0 THEN 'CE_0_PLUS'
            WHEN score >= -1 THEN 'CE_MINUS_1'
            WHEN score >= -2 THEN 'CE_MINUS_2'
            ELSE 'CE_MINUS_3'
        END AS evaluation_band

    FROM unique_pairs

),

-- 고정 시드 기반 표본 추출

sampled AS (

    SELECT
        *,

        ROW_NUMBER() OVER (

            PARTITION BY evaluation_band

            ORDER BY MD5(
                'topic-quality-20261128-v1:'
                || topic_low::text
                || ':'
                || topic_high::text
            )

        ) AS sample_rank

    FROM banded

),

selected AS (

    SELECT
        *

    FROM sampled

    WHERE sample_rank <= 20

),

numbered AS (

    SELECT
        *,

        ROW_NUMBER() OVER (

            ORDER BY MD5(
                'blind-order-20261128-v1:'
                || edge_id
            )

        ) AS review_no

    FROM selected

)

SELECT jsonb_build_object(

    'review_id',
        'TT-' || LPAD(review_no::text, 3, '0'),

    'edge_id', edge_id,

    'evaluation_band', evaluation_band,

    'score', score,

    'source_topic_id', source_topic_id,

    'target_topic_id', target_topic_id,

    'source_content_id', source_content_id,

    'target_content_id', target_content_id,

    'source_title', source_title,

    'target_title', target_title,

    'source_topic', source_topic_name,

    'target_topic', target_topic_name,

    'source_context', source_context,

    'target_context', target_context,

    'high_direction_difference',
        payload -> 'high_direction_difference',

    'directional_difference',
        payload -> 'directional_difference'

)

FROM numbered

ORDER BY review_no;

ROLLBACK;