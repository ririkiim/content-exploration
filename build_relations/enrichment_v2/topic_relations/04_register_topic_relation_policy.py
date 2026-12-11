
import os
import json
import runpy
import argparse
import hashlib

from pathlib import Path
from collections import Counter

import psycopg

from dotenv import load_dotenv
from psycopg.types.json import Jsonb


ROOT = Path(__file__).resolve().parents[3]

load_dotenv(ROOT / ".env")

SNAPSHOT_ID = "20261126T112015675981Z"

RUN_KEY = f"b04-topic-candidates-v1:{SNAPSHOT_ID}"

EXPECTED_COUNT = 25927

BASE = (
    ROOT
    / "data/enrichment/enrichment_v2"
    / "embeddings/topics"
    / SNAPSHOT_ID
    / "b04_topic_candidates_v1"
)

EVAL_DIR = BASE / "evaluation_1"

RESULT_DIR = EVAL_DIR / "evaluation_results_v1"

TABLES = [
    "topic_relation_run",
    "topic_relation_candidate",
    "topic_relation_policy",
    "topic_relation_decision",
]


# ==================================================
# 1. 원본 파일 및 평가 결과 검증
# ==================================================

def read_json(path):
    return json.loads(
        path.read_text(encoding="utf-8")
    )


def sha256_file(path):
    digest = hashlib.sha256()

    with path.open("rb") as f:
        for chunk in iter(
            lambda: f.read(1024 * 1024),
            b"",
        ):
            digest.update(chunk)

    return digest.hexdigest()


def check_hash(path, expected):
    actual = sha256_file(path)

    if actual != expected:
        raise RuntimeError(
            f"파일 해시 불일치: {path}"
        )


def load_inputs():

    summary = read_json(BASE / "summary.json")

    plan = read_json(
        EVAL_DIR / "evaluation_plan.json"
    )

    report = read_json(
        RESULT_DIR / "evaluation_report.json"
    )

    for data in (summary, plan, report):
        if data["snapshot_id"] != SNAPSHOT_ID:
            raise RuntimeError("스냅샷 불일치")

    source_hash = plan[
        "source_candidate_sha256"
    ]

    if (
        summary["candidate_file_sha256"]
        != source_hash
        or report["source_candidate_sha256"]
        != source_hash
    ):
        raise RuntimeError("원본 후보 해시 불일치")

    check_hash(
        BASE / "candidates.jsonl",
        source_hash,
    )

    check_hash(
        EVAL_DIR / "evaluation_plan.json",
        report["evaluation_plan_sha256"],
    )

    for name, expected in (
        plan["output_sha256"].items()
    ):
        check_hash(
            EVAL_DIR / name,
            expected,
        )

    for name, expected in (
        report["output_sha256"].items()
    ):
        check_hash(
            RESULT_DIR / name,
            expected,
        )

    for name, expected in (
        report["review_file_sha256"].items()
    ):
        check_hash(
            EVAL_DIR / "reviews" / name,
            expected,
        )

    if plan["population_count"] != EXPECTED_COUNT:
        raise RuntimeError("모집단 불일치")

    if report["sample_count"] != 117:
        raise RuntimeError("평가 표본 수 불일치")

    if report["review_count"] != 234:
        raise RuntimeError("평가 건수 불일치")

    if (
        report["reviewer_mapping"]
        != "OPERATOR_CONFIRMED"
    ):
        raise RuntimeError("평가자 매핑 미확인")

    if report["human_review_completed"]:
        raise RuntimeError("평가 상태 불일치")

    policy = report["policy"]

    if policy["tested_union_count"] != 127:
        raise RuntimeError("정책 조합 수 불일치")

    if policy["passing_unions"]:
        raise RuntimeError("통과 정책 존재")

    if policy["decision_preview"] != {
        "accepted": 0,
        "held": EXPECTED_COUNT,
        "rejected": 0,
    }:
        raise RuntimeError("정책 결과 불일치")

    print("[PASS] 원본 및 평가 결과 해시 검증")
    print("[PASS] v1 전체 HELD 정책 확인")

    return summary, plan, report


# ==================================================
# 2. 기존 분류 규칙 재사용
# ==================================================

def load_candidates(plan):

    sampler = runpy.run_path(
        str(
            Path(__file__).with_name(
                "02_sample_topic_candidates.py"
            )
        )
    )

    detect_risk = sampler[
        "detect_duplicate_risk"
    ]

    classify = sampler["classify"]

    rows = []
    decisions = []

    pairs = set()
    topic_content_map = {}

    group_counts = Counter()
    risk_counts = Counter()

    with (BASE / "candidates.jsonl").open(
        encoding="utf-8"
    ) as f:

        for line in f:

            if not line.strip():
                continue

            row = json.loads(line)

            a = row["topic_a"]
            b = row["topic_b"]

            if a >= b:
                raise RuntimeError(
                    f"토픽 정렬 규칙 위반: {a}, {b}"
                )

            if (a, b) in pairs:
                raise RuntimeError(
                    f"중복 토픽 쌍: {a}, {b}"
                )

            pairs.add((a, b))

            if row["content_a"] == row["content_b"]:
                raise RuntimeError(
                    "동일 작품 내부 연결 발견"
                )

            for side in ("a", "b"):

                tid = row[f"topic_{side}"]
                cid = row[f"content_{side}"]

                if (
                    tid in topic_content_map
                    and topic_content_map[tid] != cid
                ):
                    raise RuntimeError(
                        f"토픽 소속 작품 충돌: {tid}"
                    )

                topic_content_map[tid] = cid

            if row["status"] != "CANDIDATE":
                raise RuntimeError(
                    "원본 후보 상태 불일치"
                )

            flags = detect_risk(row)

            group = classify(row, flags)

            group_counts[group] += 1
            risk_counts.update(flags)

            rows.append(row)

            decisions.append({
                "topic_a": a,
                "topic_b": b,
                "group": group,
                "risk_flags": flags,
                "status": "HELD",
                "reason": (
                    "DUPLICATE_RISK_UNVERIFIED"
                    if group == "G0_DUPLICATE_RISK"
                    else "NO_PASSING_V1_POLICY"
                ),
            })

    if len(rows) != EXPECTED_COUNT:
        raise RuntimeError("후보 수 불일치")

    expected_groups = {
        group: config["population_count"]
        for group, config
        in plan["groups"].items()
    }

    if dict(group_counts) != expected_groups:
        raise RuntimeError(
            "기존 평가 그룹 분포와 불일치"
        )

    if dict(risk_counts) != plan[
        "duplicate_risk_flag_counts"
    ]:
        raise RuntimeError(
            "중복 위험 플래그 분포 불일치"
        )

    print("[PASS] 토픽 쌍 중복 검증")
    print("[PASS] 평가 그룹 재현")
    print("[PASS] 위험 플래그 재현")

    print("\n=== 그룹별 적재 예정 ===")

    for group, count in sorted(
        group_counts.items()
    ):
        print(f"{group}: {count:,}")

    return (
        rows,
        decisions,
        topic_content_map,
        group_counts,
    )


# ==================================================
# 3. B04 전용 테이블
# ==================================================

DDL = [

    """
    CREATE TABLE enrichment.topic_relation_run (

        run_id bigint
            GENERATED ALWAYS AS IDENTITY
            PRIMARY KEY,

        run_key text NOT NULL UNIQUE,

        snapshot_id text NOT NULL,

        pipeline_version text NOT NULL,

        candidate_count integer NOT NULL
            CHECK (candidate_count >= 0),

        input_manifest jsonb NOT NULL,

        parameters jsonb NOT NULL,

        created_at timestamptz
            NOT NULL DEFAULT now()
    )
    """,

    """
    CREATE TABLE enrichment.topic_relation_candidate (

        run_id bigint NOT NULL
            REFERENCES enrichment.topic_relation_run(
                run_id
            ),

        topic_a bigint NOT NULL
            REFERENCES enrichment.topic_candidate(
                topic_id
            ),

        topic_b bigint NOT NULL
            REFERENCES enrichment.topic_candidate(
                topic_id
            ),

        content_a bigint NOT NULL
            REFERENCES public.content(content_id),

        content_b bigint NOT NULL
            REFERENCES public.content(content_id),

        name_similarity double precision NOT NULL,

        name_context_similarity double precision
            NOT NULL,

        name_reciprocal boolean NOT NULL,

        context_reciprocal boolean NOT NULL,

        shared_anchor_count integer NOT NULL
            CHECK (shared_anchor_count >= 0),

        shared_b03_concept_count integer NOT NULL
            CHECK (shared_b03_concept_count >= 0),

        evidence_payload jsonb NOT NULL,

        created_at timestamptz
            NOT NULL DEFAULT now(),

        PRIMARY KEY (run_id, topic_a, topic_b),

        CHECK (topic_a < topic_b),

        CHECK (content_a <> content_b),

        CHECK (
            name_similarity BETWEEN -1 AND 1
        ),

        CHECK (
            name_context_similarity BETWEEN -1 AND 1
        )
    )
    """,

    """
    CREATE TABLE enrichment.topic_relation_policy (

        policy_id bigint
            GENERATED ALWAYS AS IDENTITY
            PRIMARY KEY,

        run_id bigint NOT NULL
            REFERENCES enrichment.topic_relation_run(
                run_id
            ),

        policy_version text NOT NULL,

        policy_stage text NOT NULL
            CHECK (
                policy_stage IN (
                    'PREREGISTERED',
                    'PROVISIONAL',
                    'FINALIZED'
                )
            ),

        parent_policy_id bigint,

        rules jsonb NOT NULL,

        selection_criteria jsonb NOT NULL,

        selected_parameters jsonb,

        evaluation_summary jsonb,

        created_at timestamptz
            NOT NULL DEFAULT now(),

        UNIQUE (run_id, policy_version),

        UNIQUE (run_id, policy_id),

        FOREIGN KEY (
            run_id,
            parent_policy_id
        )
        REFERENCES enrichment.topic_relation_policy(
            run_id,
            policy_id
        ),

        CHECK (
            parent_policy_id IS NULL
            OR parent_policy_id <> policy_id
        ),

        CHECK (
            (
                policy_stage = 'PREREGISTERED'
                AND parent_policy_id IS NULL
                AND selected_parameters IS NULL
            )
            OR
            (
                policy_stage IN (
                    'PROVISIONAL',
                    'FINALIZED'
                )
                AND parent_policy_id IS NOT NULL
                AND selected_parameters IS NOT NULL
            )
        )
    )
    """,

    """
    CREATE TABLE enrichment.topic_relation_decision (

        run_id bigint NOT NULL,

        topic_a bigint NOT NULL,

        topic_b bigint NOT NULL,

        policy_id bigint NOT NULL,

        status text NOT NULL
            CHECK (
                status IN (
                    'ACCEPTED',
                    'HELD',
                    'REJECTED'
                )
            ),

        group_code text NOT NULL,

        risk_flags jsonb NOT NULL
            CHECK (
                jsonb_typeof(risk_flags) = 'array'
            ),

        reason text NOT NULL,

        decision_payload jsonb NOT NULL,

        created_at timestamptz
            NOT NULL DEFAULT now(),

        PRIMARY KEY (
            run_id,
            topic_a,
            topic_b,
            policy_id
        ),

        FOREIGN KEY (
            run_id,
            topic_a,
            topic_b
        )
        REFERENCES enrichment.topic_relation_candidate(
            run_id,
            topic_a,
            topic_b
        ),

        FOREIGN KEY (
            run_id,
            policy_id
        )
        REFERENCES enrichment.topic_relation_policy(
            run_id,
            policy_id
        )
    )
    """,

    """
    CREATE INDEX idx_topic_relation_candidate_b
    ON enrichment.topic_relation_candidate(
        run_id,
        topic_b
    )
    """,

    """
    CREATE INDEX idx_topic_relation_decision_status
    ON enrichment.topic_relation_decision(
        policy_id,
        status
    )
    """,
]


# ==================================================
# 4. 기존 DB 검증
# ==================================================

def check_existing_tables(cur):

    cur.execute("""
        SELECT c.relname
        FROM pg_class c
        JOIN pg_namespace n
          ON n.oid = c.relnamespace
        WHERE n.nspname = 'enrichment'
          AND c.relname = ANY(%s)
    """, (TABLES,))

    existing = [
        row[0] for row in cur.fetchall()
    ]

    if existing:
        raise RuntimeError(
            "기존 B04 객체 보존: "
            + ", ".join(existing)
        )

    print("[PASS] 기존 B04 테이블 없음")


def check_topic_ownership(
    cur,
    expected_map,
):

    cur.execute("""
        SELECT
            t.topic_id,
            i.content_id
        FROM enrichment.topic_candidate t
        JOIN enrichment.extraction_run r
          ON r.run_id = t.run_id
        JOIN enrichment.extraction_job j
          ON j.job_id = r.job_id
        JOIN enrichment.content_input i
          ON i.input_id = j.input_id
        WHERE t.topic_id = ANY(%s)
    """, (list(expected_map),))

    actual_map = dict(cur.fetchall())

    if actual_map != expected_map:

        missing = (
            set(expected_map)
            - set(actual_map)
        )

        mismatched = [
            tid
            for tid in expected_map
            if tid in actual_map
            and actual_map[tid]
            != expected_map[tid]
        ]

        raise RuntimeError(
            f"토픽 소속 검증 실패: "
            f"누락={len(missing)}, "
            f"불일치={len(mismatched)}"
        )

    cur.execute("""
        SELECT content_id
        FROM public.content
        WHERE content_id = ANY(%s)
    """, (
        sorted(set(expected_map.values())),
    ))

    actual_contents = {
        row[0] for row in cur.fetchall()
    }

    if actual_contents != set(
        expected_map.values()
    ):
        raise RuntimeError("작품 ID 누락")

    print(
        "[PASS] 토픽 소속 검증:",
        f"{len(actual_map):,}개",
    )

    print(
        "[PASS] 작품 ID 검증:",
        f"{len(actual_contents):,}개",
    )


def b03_state(cur):

    cur.execute("""
        SELECT
            policy_id,
            policy_version,
            policy_stage
        FROM enrichment.concept_link_policy
        ORDER BY policy_id
    """)

    policies = cur.fetchall()

    cur.execute("""
        SELECT
            policy_id,
            status,
            COUNT(*)
        FROM enrichment.concept_link_decision
        GROUP BY policy_id, status
        ORDER BY policy_id, status
    """)

    decisions = cur.fetchall()

    cur.execute("""
        SELECT *
        FROM enrichment.concept_link_active_policy
        ORDER BY policy_id
    """)

    active = cur.fetchall()

    return {
        "policies": policies,
        "decisions": decisions,
        "active": active,
    }


# ==================================================
# 5. 실행 정보 및 정책 등록
# ==================================================

def insert_run(cur, summary, plan, report):

    cur.execute("""
        INSERT INTO enrichment.topic_relation_run (
            run_key,
            snapshot_id,
            pipeline_version,
            candidate_count,
            input_manifest,
            parameters
        )
        VALUES (%s, %s, %s, %s, %s, %s)
        RETURNING run_id
    """, (
        RUN_KEY,
        SNAPSHOT_ID,
        "b04-topic-candidates-v1",
        EXPECTED_COUNT,

        Jsonb({
            "source_candidate_sha256": (
                plan["source_candidate_sha256"]
            ),

            "evaluation_plan_sha256": (
                report["evaluation_plan_sha256"]
            ),

            "evaluation_report_sha256": (
                sha256_file(
                    RESULT_DIR
                    / "evaluation_report.json"
                )
            ),

            "review_file_sha256": (
                report["review_file_sha256"]
            ),

            "candidate_summary": summary,
        }),

        Jsonb({
            "discovery_strategy": (
                "UNION_OF_DIRECTED_TOP_K"
            ),
            "top_k": 10,
            "candidate_threshold": None,
            "human_review_completed": False,
        }),
    ))

    return cur.fetchone()[0]


def insert_policies(cur, run_id, plan, report):

    # 파일로 사전등록했던 계획을 DB에 보존.
    # DB 등록 시점 자체가 평가 이전이었다는
    # 의미는 아님.

    cur.execute("""
        INSERT INTO enrichment.topic_relation_policy (
            run_id,
            policy_version,
            policy_stage,
            rules,
            selection_criteria
        )
        VALUES (
            %s, %s, 'PREREGISTERED', %s, %s
        )
        RETURNING policy_id
    """, (
        run_id,
        "topic-relation-v1-preregistered",

        Jsonb({
            "registration_origin": (
                "IMPORTED_EXISTING_EVALUATION_PLAN"
            ),
            "evaluation_plan": plan,
        }),

        Jsonb(plan["policy_selection"]),
    ))

    parent_id = cur.fetchone()[0]

    combined = read_json(
        RESULT_DIR / "combined_reviews.json"
    )

    review_ids = {
        row["sample_id"]
        for row in combined
    }

    if (
        len(combined) != 117
        or review_ids != {
            f"T{i:03d}"
            for i in range(1, 118)
        }
    ):
        raise RuntimeError(
            "평가 원본 ID 불일치"
        )

    sample_reviews = [
        {
            "sample_id": row["sample_id"],
            "topic_a": row["candidate"]["topic_a"],
            "topic_b": row["candidate"]["topic_b"],
            "group": row["group"],
            "gpt": row["gpt"],
            "claude": row["claude"],
            "consensus": row["consensus"],
        }
        for row in combined
    ]

    cur.execute("""
        INSERT INTO enrichment.topic_relation_policy (
            run_id,
            policy_version,
            policy_stage,
            parent_policy_id,
            rules,
            selection_criteria,
            selected_parameters,
            evaluation_summary
        )
        VALUES (
            %s, %s, 'PROVISIONAL',
            %s, %s, %s, %s, %s
        )
        RETURNING policy_id
    """, (
        run_id,

        "topic-relation-v1-provisional",

        parent_id,

        Jsonb({
            "default_action": "HELD",

            "duplicate_risk_action": "HELD",

            "duplicate_risk_is_verified_identity": (
                False
            ),
        }),

        Jsonb(plan["policy_selection"]),

        Jsonb({
            "passing_groups": [],
            "accepted_count": 0,
            "held_count": EXPECTED_COUNT,
            "rejected_count": 0,

            "service_relation_enabled": False,

            "human_review_completed": False,

            "policy_finalized": False,
        }),

        Jsonb({
            "report": report,
            "sample_reviews": sample_reviews,
        }),
    ))

    policy_id = cur.fetchone()[0]

    return parent_id, policy_id


# ==================================================
# 6. 후보 적재
# ==================================================

def insert_candidates(cur, run_id, rows):

    cur.executemany("""
        INSERT INTO enrichment.topic_relation_candidate (
            run_id,
            topic_a,
            topic_b,
            content_a,
            content_b,
            name_similarity,
            name_context_similarity,
            name_reciprocal,
            context_reciprocal,
            shared_anchor_count,
            shared_b03_concept_count,
            evidence_payload
        )
        VALUES (
            %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s
        )
    """, (
        (
            run_id,
            row["topic_a"],
            row["topic_b"],
            row["content_a"],
            row["content_b"],
            row["name_similarity"],
            row["name_context_similarity"],
            row["name_reciprocal_top_k"],
            row["name_context_reciprocal_top_k"],
            row["shared_anchor_count"],
            row["shared_b03_concept_count"],
            Jsonb(row),
        )
        for row in rows
    ))

    print(
        "[OK] 후보 적재:",
        f"{len(rows):,}",
    )


# ==================================================
# 7. 정책 판정 적재
# ==================================================

def insert_decisions(
    cur,
    run_id,
    policy_id,
    decisions,
):

    cur.executemany("""
        INSERT INTO enrichment.topic_relation_decision (
            run_id,
            topic_a,
            topic_b,
            policy_id,
            status,
            group_code,
            risk_flags,
            reason,
            decision_payload
        )
        VALUES (
            %s, %s, %s, %s, %s,
            %s, %s, %s, %s
        )
    """, (
        (
            run_id,
            row["topic_a"],
            row["topic_b"],
            policy_id,
            row["status"],
            row["group"],
            Jsonb(row["risk_flags"]),
            row["reason"],

            Jsonb({
                "human_review_completed": False,

                "identity_verified": False,

                "individual_relevance_verified": (
                    False
                ),

                "decision_basis": (
                    "GROUP_LEVEL_POLICY_V1"
                ),
            }),
        )
        for row in decisions
    ))

    print(
        "[OK] 보류 정책 적재:",
        f"{len(decisions):,}",
    )


# ==================================================
# 8. DB 적재 후 검증
# ==================================================

def verify_result(
    cur,
    run_id,
    policy_id,
    decisions,
    group_counts,
):

    cur.execute("""
        SELECT COUNT(*)
        FROM enrichment.topic_relation_candidate
        WHERE run_id = %s
    """, (run_id,))

    if cur.fetchone()[0] != EXPECTED_COUNT:
        raise RuntimeError("후보 적재 수 불일치")

    cur.execute("""
        SELECT status, COUNT(*)
        FROM enrichment.topic_relation_decision
        WHERE run_id = %s
          AND policy_id = %s
        GROUP BY status
    """, (run_id, policy_id))

    statuses = dict(cur.fetchall())

    if statuses != {
        "HELD": EXPECTED_COUNT
    }:
        raise RuntimeError(
            f"판정 상태 불일치: {statuses}"
        )

    cur.execute("""
        SELECT group_code, COUNT(*)
        FROM enrichment.topic_relation_decision
        WHERE run_id = %s
          AND policy_id = %s
        GROUP BY group_code
    """, (run_id, policy_id))

    actual_groups = dict(cur.fetchall())

    if actual_groups != dict(group_counts):
        raise RuntimeError("그룹별 적재 수 불일치")

    cur.execute("""
        SELECT
            topic_a,
            topic_b,
            group_code,
            risk_flags,
            reason
        FROM enrichment.topic_relation_decision
        WHERE run_id = %s
          AND policy_id = %s
    """, (run_id, policy_id))

    actual = {
        (a, b): (group, flags, reason)
        for a, b, group, flags, reason
        in cur.fetchall()
    }

    expected = {
        (
            row["topic_a"],
            row["topic_b"],
        ): (
            row["group"],
            row["risk_flags"],
            row["reason"],
        )
        for row in decisions
    }

    if actual != expected:
        raise RuntimeError(
            "정책별 토픽 쌍 및 근거 불일치"
        )

    print("\n=== 최종 적재 검증 ===")
    print("전체 후보:", EXPECTED_COUNT)
    print("ACCEPTED:", 0)
    print("HELD:", EXPECTED_COUNT)
    print("REJECTED:", 0)
    print("G0:", actual_groups["G0_DUPLICATE_RISK"])

    print("[PASS] 전체 후보 및 판정 대응")
    print("[PASS] 그룹별 수량")
    print("[PASS] 위험 플래그 보존")


# ==================================================
# 9. Main
# ==================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--apply",
        action="store_true",
        help="실제 DB 생성 및 적재",
    )

    args = parser.parse_args()

    summary, plan, report = load_inputs()

    (
        rows,
        decisions,
        topic_content_map,
        group_counts,
    ) = load_candidates(plan)

    dsn = os.environ.get(
        "ENRICHMENT_DB_DSN"
    )

    if not dsn:
        raise RuntimeError(
            "ENRICHMENT_DB_DSN 환경변수 없음"
        )

    with psycopg.connect(dsn) as conn:

        with conn.cursor() as cur:

            cur.execute("""
                SET TRANSACTION ISOLATION LEVEL
                REPEATABLE READ
            """)

            if not args.apply:
                cur.execute(
                    "SET TRANSACTION READ ONLY"
                )

            cur.execute("""
                SET LOCAL lock_timeout = '5s'
            """)

            cur.execute("""
                SET LOCAL statement_timeout = '180s'
            """)

            check_existing_tables(cur)

            check_topic_ownership(
                cur,
                topic_content_map,
            )

            before = b03_state(cur)

            print("\n=== 기존 B03 상태 ===")

            print("Policies:", before["policies"])
            print("Decisions:", before["decisions"])
            print("Active:", before["active"])

            if not args.apply:

                print("\n=== DRY RUN 성공 ===")

                print("신규 테이블 예정:", len(TABLES))

                print("후보 적재 예정:", EXPECTED_COUNT)

                print("정책 등록 예정: 2")

                print("HELD 예정:", EXPECTED_COUNT)

                print("DB 변경 없음")

                return

            # DDL과 INSERT를 한 트랜잭션으로 처리.
            # 검증 실패 시 전체 롤백.

            for sql in DDL:
                cur.execute(sql)

            print("[OK] B04 테이블 4개 생성")

            run_id = insert_run(
                cur,
                summary,
                plan,
                report,
            )

            insert_candidates(
                cur,
                run_id,
                rows,
            )

            parent_id, policy_id = (
                insert_policies(
                    cur,
                    run_id,
                    plan,
                    report,
                )
            )

            insert_decisions(
                cur,
                run_id,
                policy_id,
                decisions,
            )

            verify_result(
                cur,
                run_id,
                policy_id,
                decisions,
                group_counts,
            )

            after = b03_state(cur)

            if before != after:
                raise RuntimeError(
                    "B03 정책 상태 변경 감지"
                )

            print("[PASS] 기존 B03 정책 상태 유지")

            print("\nRun ID:", run_id)

            print(
                "Preregistered policy:",
                parent_id,
            )

            print(
                "Provisional policy:",
                policy_id,
            )

        conn.commit()

    print("\n=== COMMIT 완료 ===")
    print("B04 v1 보류 정책 등록 완료")
    print("서비스 관계 활성화 없음")
    print("LLM API 호출 없음")


if __name__ == "__main__":
    main()
