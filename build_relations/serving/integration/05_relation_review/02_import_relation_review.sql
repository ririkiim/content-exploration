-- STEP 22-I-05-G-03
-- Concept relation review import
-- 트랜잭션과 임시 입력 테이블은 실행 명령에서 생성


-- ==================================================
-- 1. 최종 리뷰 테이블 생성
-- ==================================================

CREATE TABLE serving_v2.concept_relation_review_v1 (

    review_id TEXT PRIMARY KEY,

    previous_review_id TEXT UNIQUE,

    source_key TEXT NOT NULL,
    target_key TEXT NOT NULL,

    relation_type TEXT NOT NULL,
    rule_id TEXT NOT NULL,

    luna_label TEXT NOT NULL,
    luna_risk_type TEXT NOT NULL,
    luna_reason TEXT NOT NULL,

    gpt_label TEXT,
    claude_label TEXT,

    consensus TEXT,

    review_source TEXT NOT NULL,
    decision_source TEXT NOT NULL,

    review_decision TEXT NOT NULL,

    semantic_expansion_eligible BOOLEAN NOT NULL,
    hard_block BOOLEAN NOT NULL DEFAULT FALSE,

    input_protocol TEXT NOT NULL,
    batch_no INTEGER,

    observed_issue TEXT,

    policy_version TEXT NOT NULL,

    prompt_sha256 TEXT NOT NULL,
    snapshot_sha256 TEXT NOT NULL,

    review_evidence JSONB NOT NULL,


    -- 원본 관계 식별

    UNIQUE (
        source_key,
        target_key,
        relation_type
    ),

    CHECK (source_key <> target_key),

    CHECK (
        source_key LIKE 'concept:%'
        AND target_key LIKE 'concept:%'
    ),


    -- 관련성 평가 라벨

    CHECK (
        luna_label IN (
            'DIRECT',
            'INDIRECT',
            'IRRELEVANT',
            'UNCERTAIN'
        )
    ),

    CHECK (
        gpt_label IN (
            'DIRECT',
            'INDIRECT',
            'IRRELEVANT',
            'UNCERTAIN'
        )
    ),

    CHECK (
        claude_label IN (
            'DIRECT',
            'INDIRECT',
            'IRRELEVANT',
            'UNCERTAIN'
        )
    ),

    CHECK (
        (gpt_label IS NULL)
        =
        (claude_label IS NULL)
    ),


    -- 위험 유형

    CHECK (
        luna_risk_type IN (
            'NONE',
            'FALSE_MATCH',
            'POLYSEMY',
            'ENTITY_CONFUSION',
            'BROAD_RELATION',
            'RELATION_MISMATCH',
            'OTHER'
        )
    ),

    CHECK (length(btrim(luna_reason)) > 0),


    -- 다중 모델 합의

    CHECK (
        consensus IN (
            'KEEP',
            'BLOCK_CANDIDATE',
            'DISAGREEMENT',
            'HOLD'
        )
    ),


    -- 최종 리뷰 정책

    CHECK (
        review_decision IN (
            'KEEP',
            'SOFT_EXCLUDE',
            'BLOCK_CANDIDATE',
            'HOLD_DISAGREEMENT',
            'HOLD_UNCERTAIN',
            'HOLD_REPAIR'
        )
    ),

    CHECK (
        semantic_expansion_eligible
        =
        (review_decision = 'KEEP')
    ),

    CHECK (
        NOT hard_block
        OR NOT semantic_expansion_eligible
    ),


    -- 평가 출처

    CHECK (
        review_source IN (
            'LUNA_FULL_REVIEW',
            'CALIBRATION_CONSENSUS',
            'HOLDOUT_CONSENSUS'
        )
    ),

    CHECK (
        decision_source IN (
            'LUNA',
            'CONSENSUS_220',
            'CONSENSUS_HOLDOUT',
            'REPAIR'
        )
    ),


    -- 실행 프로토콜

    CHECK (
        input_protocol IN (
            'FULL_ID',
            'COMPACT_ID',
            'STRUCTURED_COMPACT',
            'CALIBRATION_REUSED'
        )
    ),

    CHECK (
        batch_no IS NULL
        OR batch_no > 0
    ),

    CHECK (
        (input_protocol = 'CALIBRATION_REUSED')
        =
        (batch_no IS NULL)
    ),

    CHECK (
        (input_protocol = 'CALIBRATION_REUSED')
        =
        (previous_review_id IS NOT NULL)
    ),


    -- 평가 버전 및 근거

    CHECK (
        policy_version =
        'concept-relation-review-policy-a-v1'
    ),

    CHECK (
        prompt_sha256 ~ '^[0-9a-f]{64}$'
    ),

    CHECK (
        snapshot_sha256 ~ '^[0-9a-f]{64}$'
    ),

    CHECK (
        jsonb_typeof(review_evidence) = 'object'
    )
);


-- ==================================================
-- 2. 무방향 개념 쌍 중복 방지
-- ==================================================

CREATE UNIQUE INDEX
    uq_concept_relation_review_v1_pair
ON serving_v2.concept_relation_review_v1 (
    LEAST(source_key, target_key),
    GREATEST(source_key, target_key)
);


CREATE INDEX
    idx_concept_relation_review_v1_rule
ON serving_v2.concept_relation_review_v1 (
    rule_id
);


CREATE INDEX
    idx_concept_relation_review_v1_decision
ON serving_v2.concept_relation_review_v1 (
    review_decision
);


-- ==================================================
-- 3. JSONB 입력을 정규화된 테이블로 적재
-- ==================================================

INSERT INTO serving_v2.concept_relation_review_v1

SELECT parsed.*

FROM review_import_raw AS raw

CROSS JOIN LATERAL
    jsonb_populate_record(
        NULL::serving_v2.concept_relation_review_v1,
        raw.payload
    ) AS parsed;


-- ==================================================
-- 4. 기존 의미 확장 가능 관계 스냅샷
-- ==================================================

CREATE TEMP TABLE expected_concept_relations
ON COMMIT DROP
AS

SELECT
    source_key,
    target_key,
    relation_type

FROM serving_v2.edge

WHERE edge_group = 'CONCEPT_RELATION'
  AND general_semantic_eligible IS TRUE;


CREATE UNIQUE INDEX
ON expected_concept_relations (
    source_key,
    target_key,
    relation_type
);


-- ==================================================
-- 5. 최종 무결성 검증
-- ==================================================

DO $validation$
DECLARE

    imported_count BIGINT;
    expected_count BIGINT;

    missing_count BIGINT;
    unexpected_count BIGINT;

    actual_decisions JSONB;
    actual_sources JSONB;
    actual_rules JSONB;

BEGIN

    SELECT COUNT(*)
    INTO imported_count

    FROM serving_v2.concept_relation_review_v1;


    SELECT COUNT(*)
    INTO expected_count

    FROM expected_concept_relations;


    IF imported_count <> 42886
       OR expected_count <> 42886
    THEN

        RAISE EXCEPTION
            '관계 수 불일치: imported=%, expected=%',
            imported_count,
            expected_count;

    END IF;


    -- 기존 관계 중 리뷰 누락

    SELECT COUNT(*)
    INTO missing_count

    FROM expected_concept_relations AS e

    WHERE NOT EXISTS (

        SELECT 1

        FROM serving_v2.concept_relation_review_v1 AS r

        WHERE r.source_key = e.source_key
          AND r.target_key = e.target_key
          AND r.relation_type = e.relation_type
    );


    -- 기존 관계에 존재하지 않는 리뷰

    SELECT COUNT(*)
    INTO unexpected_count

    FROM serving_v2.concept_relation_review_v1 AS r

    WHERE NOT EXISTS (

        SELECT 1

        FROM expected_concept_relations AS e

        WHERE r.source_key = e.source_key
          AND r.target_key = e.target_key
          AND r.relation_type = e.relation_type
    );


    IF missing_count <> 0
       OR unexpected_count <> 0
    THEN

        RAISE EXCEPTION
            '관계 매핑 오류: missing=%, unexpected=%',
            missing_count,
            unexpected_count;

    END IF;


    -- 최종 정책 판정 분포

    SELECT jsonb_object_agg(decision, n)

    INTO actual_decisions

    FROM (

        SELECT
            review_decision AS decision,
            COUNT(*) AS n

        FROM serving_v2.concept_relation_review_v1

        GROUP BY review_decision

    ) AS grouped;


    IF actual_decisions IS DISTINCT FROM
        '{
            "KEEP": 32704,
            "SOFT_EXCLUDE": 8061,
            "HOLD_UNCERTAIN": 2003,
            "HOLD_DISAGREEMENT": 59,
            "BLOCK_CANDIDATE": 58,
            "HOLD_REPAIR": 1
        }'::JSONB

    THEN

        RAISE EXCEPTION
            '최종 판정 분포 불일치: %',
            actual_decisions;

    END IF;


    -- 최종 결정 근거 분포

    SELECT jsonb_object_agg(source, n)

    INTO actual_sources

    FROM (

        SELECT
            decision_source AS source,
            COUNT(*) AS n

        FROM serving_v2.concept_relation_review_v1

        GROUP BY decision_source

    ) AS grouped;


    IF actual_sources IS DISTINCT FROM
        '{
            "LUNA": 42325,
            "CONSENSUS_220": 220,
            "CONSENSUS_HOLDOUT": 340,
            "REPAIR": 1
        }'::JSONB

    THEN

        RAISE EXCEPTION
            '판정 근거 분포 불일치: %',
            actual_sources;

    END IF;


    -- 규칙별 전체 수량

    SELECT jsonb_object_agg(rule_id, n)

    INTO actual_rules

    FROM (

        SELECT
            rule_id,
            COUNT(*) AS n

        FROM serving_v2.concept_relation_review_v1

        GROUP BY rule_id

    ) AS grouped;


    IF actual_rules IS DISTINCT FROM
        '{
            "R1": 2221,
            "R2": 2428,
            "R3": 30671,
            "R4": 3978,
            "R5": 81,
            "BOOK_CO_TOPIC": 3507
        }'::JSONB

    THEN

        RAISE EXCEPTION
            '규칙별 수량 불일치: %',
            actual_rules;

    END IF;


    -- 메타데이터 및 플래그 검증

    IF (

        SELECT COUNT(*)

        FROM serving_v2.concept_relation_review_v1

        WHERE semantic_expansion_eligible

    ) <> 32704

    THEN

        RAISE EXCEPTION
            '확장 허용 관계 수 불일치';

    END IF;


    IF EXISTS (

        SELECT 1

        FROM serving_v2.concept_relation_review_v1

        WHERE hard_block

    )

    THEN

        RAISE EXCEPTION
            '예상하지 않은 영구 차단 발견';

    END IF;


    IF (

        SELECT COUNT(*)

        FROM serving_v2.concept_relation_review_v1

        WHERE previous_review_id IS NOT NULL

    ) <> 220

    THEN

        RAISE EXCEPTION
            '이전 평가 ID 수량 불일치';

    END IF;


    IF (

        SELECT COUNT(*)

        FROM serving_v2.concept_relation_review_v1

        WHERE gpt_label IS NOT NULL
          AND claude_label IS NOT NULL

    ) <> 560

    THEN

        RAISE EXCEPTION
            '다중 모델 평가 수량 불일치';

    END IF;


    RAISE NOTICE '전체 리뷰: %', imported_count;
    RAISE NOTICE '기존 의미 확장 관계: %', expected_count;
    RAISE NOTICE '리뷰 누락: %', missing_count;
    RAISE NOTICE '원본 관계 없음: %', unexpected_count;

    RAISE NOTICE '전체 검증 통과';

END;

$validation$;


-- ==================================================
-- 6. 테이블 통계 갱신
-- ==================================================

ANALYZE serving_v2.concept_relation_review_v1;


-- ==================================================
-- 7. 적재 결과 출력
-- ==================================================

SELECT
    review_decision,
    COUNT(*) AS relation_count,
    semantic_expansion_eligible

FROM serving_v2.concept_relation_review_v1

GROUP BY
    review_decision,
    semantic_expansion_eligible

ORDER BY relation_count DESC;


SELECT
    rule_id,

    COUNT(*) AS total,

    COUNT(*) FILTER (
        WHERE semantic_expansion_eligible
    ) AS eligible,

    COUNT(*) FILTER (
        WHERE NOT semantic_expansion_eligible
    ) AS excluded,

    ROUND(
        100.0 * COUNT(*) FILTER (
            WHERE semantic_expansion_eligible
        ) / COUNT(*),
        2
    ) AS keep_rate_pct

FROM serving_v2.concept_relation_review_v1

GROUP BY rule_id

ORDER BY rule_id;


SELECT
    decision_source,
    COUNT(*) AS relation_count

FROM serving_v2.concept_relation_review_v1

GROUP BY decision_source

ORDER BY relation_count DESC;


SELECT
    input_protocol,
    COUNT(*) AS relation_count

FROM serving_v2.concept_relation_review_v1

GROUP BY input_protocol

ORDER BY relation_count DESC;


SELECT
    COUNT(*) AS total_reviews,

    COUNT(*) FILTER (
        WHERE semantic_expansion_eligible
    ) AS expansion_eligible,

    COUNT(*) FILTER (
        WHERE NOT semantic_expansion_eligible
    ) AS expansion_excluded,

    COUNT(*) FILTER (
        WHERE hard_block
    ) AS hard_blocks,

    pg_size_pretty(
        pg_total_relation_size(
            'serving_v2.concept_relation_review_v1'
        )
    ) AS total_table_size

FROM serving_v2.concept_relation_review_v1;


COMMIT;