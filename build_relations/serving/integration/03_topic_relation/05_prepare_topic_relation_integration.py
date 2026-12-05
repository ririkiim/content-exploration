import json
import math
from pathlib import Path
from collections import Counter


BASE = Path(
    "build_relations/serving/integration"
)

RESULT_DIR = (
    BASE / "results/topic_relation_quality_v1"
)

OUTPUT = (
    BASE
    / "03_topic_relation"
    / "06_build_topic_relation_candidates.sql"
)

SNAPSHOT = "20261127T073335048680Z"

POLICY = "topic-relation-integration-v1"


def sql_text(value):

    return "'" + str(value).replace("'", "''") + "'"


def load_reviews():

    rows = [
        json.loads(line)
        for line in (
            RESULT_DIR / "merged_judgments.jsonl"
        ).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    assert len(rows) == 80
    assert len({r["review_id"] for r in rows}) == 80

    pairs = set()

    for row in rows:

        a = int(row["source_topic_id"])
        b = int(row["target_topic_id"])

        assert a != b

        key = (min(a, b), max(a, b))

        assert key not in pairs
        pairs.add(key)

        assert row["edge_id"].startswith(
            SNAPSHOT + ":"
        )

        assert math.isfinite(float(row["score"]))

        assert row["consensus"] in {
            "KEEP",
            "BLOCK",
            "DISAGREE",
            "HOLD",
        }

    counts = Counter(
        r["consensus"] for r in rows
    )

    assert counts == Counter({
        "KEEP": 61,
        "BLOCK": 8,
        "DISAGREE": 11,
    })

    print("평가 결과:", dict(counts))

    return rows


def build_review_values(rows):

    values = []

    for r in rows:

        a = int(r["source_topic_id"])
        b = int(r["target_topic_id"])

        fields = [
            sql_text(SNAPSHOT),
            str(min(a, b)),
            str(max(a, b)),
            sql_text(r["edge_id"]),
            sql_text(r["review_id"]),
            str(float(r["score"])),
            sql_text(r["consensus"]),
            sql_text(r["gpt"]["label"]),
            sql_text(r["claude"]["label"]),
        ]

        values.append(
            "(" + ", ".join(fields) + ")"
        )

    return ",\n".join(values)


def build_sql(values):

    return f"""
\\pset pager off
\\timing on

BEGIN;

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

SET LOCAL standard_conforming_strings = on;


-- 1. 블라인드 평가 결과 보존

CREATE OR REPLACE VIEW
serving_integration_v1.topic_relation_review_v1 AS

SELECT
    snapshot_id::text,
    topic_low::bigint,
    topic_high::bigint,
    reviewed_edge_id::text,
    review_id::text,
    review_score::double precision,
    consensus::text,
    gpt_label::text,
    claude_label::text

FROM (

    VALUES

    {values}

) AS v (
    snapshot_id,
    topic_low,
    topic_high,
    reviewed_edge_id,
    review_id,
    review_score,
    consensus,
    gpt_label,
    claude_label
);


-- 2. 평가 대상이 원본 관계와 일치하는지 확인

DO $$
DECLARE
    violations bigint;
BEGIN

    SELECT COUNT(*)
    INTO violations

    FROM
        serving_integration_v1.topic_relation_review_v1 q

    LEFT JOIN serving_v1.topic_relation r
        ON r.edge_id = q.reviewed_edge_id
       AND r.snapshot_id = q.snapshot_id

    WHERE r.edge_id IS NULL

       OR LEAST(
           r.source_topic_id,
           r.target_topic_id
       ) <> q.topic_low

       OR GREATEST(
           r.source_topic_id,
           r.target_topic_id
       ) <> q.topic_high

       OR ABS(r.score - q.review_score) > 0.000001;

    IF violations > 0 THEN

        RAISE EXCEPTION
            'Review snapshot mismatch: %',
            violations;

    END IF;

    RAISE NOTICE 'Review snapshot validation passed';

END $$;


-- 3. 원본 후보에 통합 정책 적용

CREATE OR REPLACE VIEW
serving_integration_v1.topic_relation_candidate AS

WITH classified AS (

    SELECT
        r.*,

        q.review_id,

        COALESCE(
            q.consensus,
            'UNREVIEWED'
        ) AS quality_review_status,

        q.gpt_label,
        q.claude_label,

        CASE

            WHEN q.consensus = 'BLOCK'
                THEN 'BLOCK'

            WHEN q.consensus IN ('DISAGREE', 'HOLD')
                THEN 'HOLD'

            WHEN r.score >= -2
                THEN 'PRIMARY'

            ELSE 'EXPANSION'

        END AS candidate_lane

    FROM serving_v1.topic_relation r

    LEFT JOIN
        serving_integration_v1.topic_relation_review_v1 q

        ON q.snapshot_id = r.snapshot_id

       AND q.topic_low = LEAST(
           r.source_topic_id,
           r.target_topic_id
       )

       AND q.topic_high = GREATEST(
           r.source_topic_id,
           r.target_topic_id
       )

    WHERE r.snapshot_id = '{SNAPSHOT}'

      AND r.selected_for_service IS TRUE

      AND r.score > -3

      AND r.source_content_id <> r.target_content_id

      AND r.payload ->> 'work_pair_decision'
          = 'NO_RULE_TRIGGER'

)

SELECT
    c.*,

    c.traversal_eligible
        AS original_traversal_eligible,

    c.relation_accepted
        AS original_relation_accepted,

    c.candidate_lane = 'PRIMARY'
        AS integration_default_candidate_eligible,

    c.candidate_lane IN ('PRIMARY', 'EXPANSION')
        AS integration_candidate_eligible,

    -- 후보 선정과 최종 서비스 활성화는 구분
    false AS integration_traversal_eligible,

    'TOPIC_TOPIC_SEMANTIC'::text
        AS integration_source,

    '{POLICY}'::text
        AS integration_policy_version

FROM classified c;


-- 4. 결과 집계

\\echo '=== 통합 후보 구간별 집계 ==='

SELECT
    candidate_lane,

    COUNT(*) AS directed_edges,

    COUNT(DISTINCT (
        LEAST(source_topic_id, target_topic_id),
        GREATEST(source_topic_id, target_topic_id)
    )) AS unique_topic_pairs,

    COUNT(DISTINCT source_content_id)
        AS source_works,

    COUNT(DISTINCT (
        source_content_id,
        target_content_id
    )) AS directed_work_pairs

FROM serving_integration_v1.topic_relation_candidate

GROUP BY candidate_lane

ORDER BY candidate_lane;


\\echo '=== 평가 결과 적용 현황 ==='

SELECT
    quality_review_status,
    candidate_lane,
    COUNT(*) AS directed_edges

FROM serving_integration_v1.topic_relation_candidate

GROUP BY 1, 2

ORDER BY 1, 2;


-- 5. 무결성 검증

DO $$
DECLARE
    n bigint;
    unique_n bigint;
    reviewed_n bigint;
    violations bigint;
BEGIN

    SELECT
        COUNT(*),

        COUNT(DISTINCT (
            source_topic_id,
            target_topic_id
        ))

    INTO n, unique_n

    FROM
        serving_integration_v1.topic_relation_candidate;

    IF n <> 24788 OR n <> unique_n THEN

        RAISE EXCEPTION
            'Candidate count mismatch: %, %',
            n,
            unique_n;

    END IF;

    SELECT COUNT(DISTINCT review_id)
    INTO reviewed_n

    FROM
        serving_integration_v1.topic_relation_candidate;

    IF reviewed_n <> 80 THEN

        RAISE EXCEPTION
            'Review coverage mismatch: %',
            reviewed_n;

    END IF;

    SELECT COUNT(*)
    INTO violations

    FROM
        serving_integration_v1.topic_relation_candidate

    WHERE original_traversal_eligible
              IS DISTINCT FROM false

       OR original_relation_accepted
              IS DISTINCT FROM false

       OR integration_traversal_eligible
              IS DISTINCT FROM false

       OR (
           candidate_lane IN ('BLOCK', 'HOLD')

           AND integration_candidate_eligible IS TRUE
       );

    IF violations > 0 THEN

        RAISE EXCEPTION
            'Policy violations: %',
            violations;

    END IF;

    RAISE NOTICE 'Original candidates preserved: %', n;
    RAISE NOTICE 'Reviewed topic pairs: %', reviewed_n;
    RAISE NOTICE 'Policy validation passed';

END $$;

COMMIT;
"""


def main():

    rows = load_reviews()

    values = build_review_values(rows)

    sql = build_sql(values)

    OUTPUT.write_text(
        sql,
        encoding="utf-8",
    )

    print("SQL 저장:", OUTPUT)
    print("평가 결과 검증 완료")
    print("DB 변경 없음")
    print("API 호출 없음")


if __name__ == "__main__":
    main()