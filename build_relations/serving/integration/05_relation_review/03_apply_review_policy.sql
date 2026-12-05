BEGIN;

SET LOCAL statement_timeout = '300s';
SET LOCAL lock_timeout = '10s';

\timing on


-- ==================================================
-- 1. 기존 통합 엣지 정의 보존
-- ==================================================

DO $backup$
DECLARE
    original_definition TEXT;
BEGIN

    SELECT pg_get_viewdef(
        'serving_v2.edge'::regclass,
        FALSE
    )
    INTO original_definition;

    EXECUTE format(
        'CREATE VIEW serving_v2.edge_pre_review AS %s',
        original_definition
    );

END;
$backup$;


-- ==================================================
-- 2. 최종 정책 통합
-- ==================================================

CREATE OR REPLACE VIEW serving_v2.edge AS

WITH policy_input AS (

    SELECT

        e.*,

        r.review_id,
        r.review_decision,

        r.policy_version
            AS review_policy_version,

        COALESCE(
            r.semantic_expansion_eligible,
            FALSE
        ) AS review_allowed,

        COALESCE(
            (
                e.properties
                ->> 'temporal_traversal_eligible'
            )::BOOLEAN,
            FALSE
        ) AS original_temporal_allowed,

        COALESCE(
            (
                e.properties
                ->> 'block_direct_temporal_hop'
            )::BOOLEAN,
            FALSE
        ) AS temporal_blocked

    FROM serving_v2.edge_pre_review AS e

    LEFT JOIN serving_v2.concept_relation_review_v1 AS r

        ON e.edge_group = 'CONCEPT_RELATION'

       AND e.source_key = r.source_key

       AND e.target_key = r.target_key

       AND e.relation_type = r.relation_type

),

resolved AS (

    SELECT

        p.*,

        -- 일반 의미 확장
        -- B04는 전용 후보 플래그로 분리

        CASE

            WHEN edge_group = 'CONCEPT_RELATION'

            THEN
                general_semantic_eligible
                AND review_allowed
                AND NOT temporal_blocked

            WHEN edge_group = 'TOPIC_RELATION'

            THEN FALSE

            ELSE general_semantic_eligible

        END AS final_general_allowed,


        -- 그래프 내보내기

        CASE

            WHEN edge_group = 'CONCEPT_RELATION'

            THEN
                graph_export_eligible
                AND review_allowed
                AND NOT temporal_blocked

            ELSE graph_export_eligible

        END AS final_graph_allowed,


        -- 시대 탐색
        -- 기존 시대 정책을 보존하면서 리뷰 적용

        CASE

            WHEN edge_group = 'CONCEPT_RELATION'

            THEN
                original_temporal_allowed
                AND review_allowed
                AND NOT temporal_blocked

            ELSE FALSE

        END AS final_temporal_allowed,


        -- B04 전용 후보 생성

        CASE

            WHEN edge_group = 'TOPIC_RELATION'

            THEN
                general_semantic_eligible
                AND graph_export_eligible
                AND candidate_tier IN (
                    'PRIMARY',
                    'EXPANSION'
                )

            ELSE FALSE

        END AS final_topic_allowed

    FROM policy_input AS p

)

SELECT

    -- 기존 20개 컬럼 순서 및 자료형 유지

    edge_key,
    canonical_pair_key,
    edge_group,
    source_key,
    target_key,
    relation_type,
    direction_mode,
    score,


    -- 리뷰 제외 관계의 사용 범위 변경

    CASE

        WHEN edge_group = 'CONCEPT_RELATION'
         AND NOT final_general_allowed

        THEN 'INACTIVE'::TEXT

        ELSE usage_scope

    END AS usage_scope,


    CASE

        WHEN edge_group = 'CONCEPT_RELATION'
         AND NOT final_general_allowed

        THEN 'NONE'::TEXT

        ELSE candidate_tier

    END AS candidate_tier,


    final_graph_allowed
        AS graph_export_eligible,

    final_general_allowed
        AS general_semantic_eligible,

    explicit_exploration_eligible,


    -- 일반 탐색과 명시적 탐색
    -- B04는 일반 traversal에서 제외

    (
        (
            final_general_allowed
            AND edge_group <> 'TOPIC_RELATION'
        )
        OR explicit_exploration_eligible
    ) AS traversal_eligible,


    next_hop_eligible,

    filter_eligible,

    rag_eligible,

    evidence_count,


    -- 기존 근거 보존 및 최종 정책 기록

    CASE

        WHEN edge_group = 'CONCEPT_RELATION'

        THEN

            properties

            || jsonb_build_object(

                'pre_review_policy',

                jsonb_build_object(

                    'usage_scope',
                    usage_scope,

                    'candidate_tier',
                    candidate_tier,

                    'general_semantic_eligible',
                    general_semantic_eligible,

                    'graph_export_eligible',
                    graph_export_eligible,

                    'traversal_eligible',
                    properties -> 'traversal_eligible',

                    'general_traversal_eligible',
                    properties -> 'general_traversal_eligible',

                    'temporal_traversal_eligible',
                    original_temporal_allowed

                ),

                'review_integration_status',

                CASE

                    WHEN review_id IS NOT NULL
                    THEN 'REVIEW_APPLIED'

                    ELSE 'NOT_IN_REVIEW_SCOPE'

                END,

                'review_id',
                review_id,

                'review_decision',
                review_decision,

                'review_policy_version',
                review_policy_version,

                'semantic_expansion_eligible',
                final_general_allowed,

                'graph_export_eligible',
                final_graph_allowed,

                'traversal_eligible',
                final_general_allowed,

                'general_traversal_eligible',
                final_general_allowed,

                'temporal_traversal_eligible',
                final_temporal_allowed

            )

        WHEN edge_group = 'TOPIC_RELATION'

        THEN

            properties

            || jsonb_build_object(

                'general_semantic_eligible',
                FALSE,

                'topic_candidate_eligible',
                final_topic_allowed,

                'ranking_policy',
                'TOPIC_CANDIDATE_ONLY'

            )

        ELSE properties

    END AS properties,


    'unified-edge-policy-v2-review-a-v1'::TEXT
        AS policy_version,


    -- 신규 컬럼: 기존 컬럼 뒤에 추가

    review_id,

    review_decision,

    review_policy_version,


    (
        edge_group = 'CONCEPT_RELATION'
        AND final_general_allowed
    ) AS semantic_expansion_eligible,


    final_temporal_allowed
        AS temporal_traversal_eligible,


    final_topic_allowed
        AS topic_candidate_eligible

FROM resolved;


-- ==================================================
-- 3. 변경 전후 관계별 집계
-- ==================================================

CREATE TEMP TABLE edge_summary_before
ON COMMIT DROP
AS

SELECT

    edge_group,

    COUNT(*) AS total,

    COUNT(*) FILTER (
        WHERE graph_export_eligible
    ) AS graph_count,

    COUNT(*) FILTER (
        WHERE general_semantic_eligible
    ) AS general_count,

    COUNT(*) FILTER (
        WHERE traversal_eligible
    ) AS traversal_count,

    COUNT(*) FILTER (
        WHERE next_hop_eligible
    ) AS next_hop_count,

    COUNT(*) FILTER (
        WHERE explicit_exploration_eligible
    ) AS explicit_count,

    COUNT(*) FILTER (
        WHERE filter_eligible
    ) AS filter_count,

    COUNT(*) FILTER (
        WHERE rag_eligible
    ) AS rag_count

FROM serving_v2.edge_pre_review

GROUP BY edge_group;


CREATE TEMP TABLE edge_summary_after
ON COMMIT DROP
AS

SELECT

    edge_group,

    COUNT(*) AS total,

    COUNT(*) FILTER (
        WHERE graph_export_eligible
    ) AS graph_count,

    COUNT(*) FILTER (
        WHERE general_semantic_eligible
    ) AS general_count,

    COUNT(*) FILTER (
        WHERE traversal_eligible
    ) AS traversal_count,

    COUNT(*) FILTER (
        WHERE next_hop_eligible
    ) AS next_hop_count,

    COUNT(*) FILTER (
        WHERE explicit_exploration_eligible
    ) AS explicit_count,

    COUNT(*) FILTER (
        WHERE filter_eligible
    ) AS filter_count,

    COUNT(*) FILTER (
        WHERE rag_eligible
    ) AS rag_count,

    COUNT(*) FILTER (
        WHERE review_id IS NOT NULL
    ) AS reviewed_count,

    COUNT(*) FILTER (
        WHERE semantic_expansion_eligible
    ) AS semantic_expansion_count,

    COUNT(*) FILTER (
        WHERE temporal_traversal_eligible
    ) AS temporal_count,

    COUNT(*) FILTER (
        WHERE topic_candidate_eligible
    ) AS topic_count

FROM serving_v2.edge

GROUP BY edge_group;


-- ==================================================
-- 4. 정책 변경 무결성 검증
-- ==================================================

DO $validation$
DECLARE

    concept_row RECORD;
    topic_row RECORD;

    temporal_expected BIGINT;

    graph_before BIGINT;
    graph_after BIGINT;

BEGIN

    -- 전체 관계 수 보존

    IF (
        SELECT SUM(total)
        FROM edge_summary_before
    ) IS DISTINCT FROM (
        SELECT SUM(total)
        FROM edge_summary_after
    )
    THEN
        RAISE EXCEPTION
            '전체 관계 수 변경';
    END IF;


    -- 관계 유형별 수량 보존

    IF EXISTS (

        SELECT 1

        FROM edge_summary_before b

        FULL JOIN edge_summary_after a
            USING (edge_group)

        WHERE b.total IS DISTINCT FROM a.total

    )
    THEN
        RAISE EXCEPTION
            '관계 유형별 수량 변경';
    END IF;


    -- 변경 대상 외 관계 정책 보존

    IF EXISTS (

        SELECT 1

        FROM edge_summary_before b

        JOIN edge_summary_after a
            USING (edge_group)

        WHERE b.edge_group NOT IN (
            'CONCEPT_RELATION',
            'TOPIC_RELATION'
        )

        AND ROW(

            b.graph_count,
            b.general_count,
            b.traversal_count,
            b.next_hop_count,
            b.explicit_count,
            b.filter_count,
            b.rag_count

        ) IS DISTINCT FROM ROW(

            a.graph_count,
            a.general_count,
            a.traversal_count,
            a.next_hop_count,
            a.explicit_count,
            a.filter_count,
            a.rag_count

        )

    )
    THEN
        RAISE EXCEPTION
            '변경 대상 외 정책 변경 발견';
    END IF;


    -- 개념 관계 최종 정책

    SELECT *

    INTO STRICT concept_row

    FROM edge_summary_after

    WHERE edge_group = 'CONCEPT_RELATION';


    IF concept_row.total <> 44147

       OR concept_row.reviewed_count <> 42886

       OR concept_row.general_count <> 32704

       OR concept_row.graph_count <> 32704

       OR concept_row.traversal_count <> 32704

       OR concept_row.semantic_expansion_count <> 32704

       OR concept_row.next_hop_count <> 0

    THEN

        RAISE EXCEPTION
            '개념 관계 리뷰 정책 불일치: %',
            concept_row;

    END IF;


    -- 시대 탐색 허용 수 계산

    SELECT COUNT(*)

    INTO temporal_expected

    FROM serving_v1.concept_relation AS e

    JOIN serving_v2.concept_relation_review_v1 AS r

      ON e.source_key = r.source_key

     AND e.target_key = r.target_key

     AND e.relation_type = r.relation_type

    WHERE e.temporal_traversal_eligible

      AND NOT COALESCE(
          e.block_direct_temporal_hop,
          FALSE
      )

      AND r.semantic_expansion_eligible;


    IF concept_row.temporal_count
       <> temporal_expected

    THEN

        RAISE EXCEPTION
            '시대 탐색 허용 수 불일치';

    END IF;


    -- 기존 시대 충돌 차단 보존

    IF EXISTS (

        SELECT 1

        FROM serving_v2.edge

        WHERE edge_group = 'CONCEPT_RELATION'

          AND COALESCE(
              (
                  properties
                  ->> 'block_direct_temporal_hop'
              )::BOOLEAN,
              FALSE
          )

          AND (

              general_semantic_eligible

              OR graph_export_eligible

              OR traversal_eligible

              OR temporal_traversal_eligible

          )

    )
    THEN

        RAISE EXCEPTION
            '기존 시대 충돌 관계 재활성화';

    END IF;


    -- B04 전용 후보 정책

    SELECT *

    INTO STRICT topic_row

    FROM edge_summary_after

    WHERE edge_group = 'TOPIC_RELATION';


    IF topic_row.total <> 24788

       OR topic_row.topic_count <> 24759

       OR topic_row.graph_count <> 24759

       OR topic_row.general_count <> 0

       OR topic_row.traversal_count <> 0

       OR topic_row.next_hop_count <> 0

    THEN

        RAISE EXCEPTION
            'B04 후보 정책 불일치: %',
            topic_row;

    END IF;


    -- 전체 그래프 내보내기 수량 검증

    SELECT SUM(graph_count)
    INTO graph_before
    FROM edge_summary_before;


    SELECT SUM(graph_count)
    INTO graph_after
    FROM edge_summary_after;


    IF graph_before - graph_after <> 10182

    THEN

        RAISE EXCEPTION
            '그래프 내보내기 감소량 불일치';

    END IF;


    RAISE NOTICE '전체 원본 관계 보존';

    RAISE NOTICE '개념 관계 리뷰 정책 검증 통과';

    RAISE NOTICE 'B04 전용 후보 정책 검증 통과';

    RAISE NOTICE
        '시대 탐색 허용: % / 기존 63건',
        temporal_expected;

    RAISE NOTICE
        '그래프 내보내기: % -> %',
        graph_before,
        graph_after;

    RAISE NOTICE
        '기존 시대 충돌 차단 유지';

END;
$validation$;


-- ==================================================
-- 5. 최종 결과 출력
-- ==================================================

SELECT *

FROM edge_summary_after

ORDER BY edge_group;


SELECT

    b.edge_group,

    b.graph_count AS old_graph,

    a.graph_count AS new_graph,

    a.graph_count - b.graph_count
        AS graph_delta,

    b.general_count AS old_general,

    a.general_count AS new_general,

    a.general_count - b.general_count
        AS general_delta

FROM edge_summary_before b

JOIN edge_summary_after a
    USING (edge_group)

ORDER BY b.edge_group;


-- B04 상세 후보 상태

SELECT

    candidate_tier,

    general_semantic_eligible,

    topic_candidate_eligible,

    traversal_eligible,

    next_hop_eligible,

    graph_export_eligible,

    COUNT(*) AS relation_count

FROM serving_v2.edge

WHERE edge_group = 'TOPIC_RELATION'

GROUP BY 1, 2, 3, 4, 5, 6

ORDER BY candidate_tier;


-- 리뷰 정책과 실제 허용 여부 교차 검증

SELECT

    review_decision,

    semantic_expansion_eligible,

    temporal_traversal_eligible,

    graph_export_eligible,

    COUNT(*) AS relation_count

FROM serving_v2.edge

WHERE edge_group = 'CONCEPT_RELATION'

GROUP BY 1, 2, 3, 4

ORDER BY 1, 2, 3, 4;


-- ==================================================
-- 6. 기존 DF / IDF 의존 뷰 검증
-- ==================================================

DO $statistics$
DECLARE

    concept_count BIGINT;
    membership_count BIGINT;

BEGIN

    SELECT

        COUNT(*),

        SUM(document_frequency)

    INTO

        concept_count,

        membership_count

    FROM serving_v2.concept_statistics;


    IF concept_count <> 24773

       OR membership_count <> 302933

    THEN

        RAISE EXCEPTION
            '기존 DF/IDF 통계 변경 발견: %, %',
            concept_count,
            membership_count;

    END IF;


    RAISE NOTICE
        'DF/IDF 통계 보존: 개념 %, membership %',
        concept_count,
        membership_count;

END;
$statistics$;


COMMIT;