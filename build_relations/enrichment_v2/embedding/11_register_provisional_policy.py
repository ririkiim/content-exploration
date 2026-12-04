
import os
import json
import argparse

from collections import Counter

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


RUN_ID = 1
EVALUATION_ID = 1
PARENT_POLICY_ID = 1

POLICY_VERSION = "topic-concept-policy-v1-provisional"

EXPECTED = {
    "ACCEPTED": 778,
    "HELD": 18589,
}

RULES = {
    "R0": {
        "condition": "same_topic_id_and_concept_id",
        "action": "merge_evidence",
    },
    "R2": {
        "condition": "EXACT_OR_NORMALIZED",
        "action": "accept_provisionally",
    },
    "R1": {
        "condition": "SOURCE_KEYWORD_WITHOUT_R2",
        "action": "hold",
    },
    "R3": {
        "condition": "SEMANTIC_STRONG_WITHOUT_HIGHER_RULE",
        "action": "hold",
    },
    "R4": {
        "condition": "SEMANTIC_WEAK_WITHOUT_HIGHER_RULE",
        "action": "hold",
    },
    "R5": {
        "condition": "WIKIDATA_SEARCH_WITHOUT_HIGHER_RULE",
        "action": "hold",
    },
    "R6": {
        "condition": "SEMANTIC_BELOW_THRESHOLD_ONLY",
        "action": "hold",
    },
}

PARAMETERS = {
    "policy_status": "PROVISIONAL",
    "evidence_run_id": RUN_ID,

    "accepted_methods": [
        "EXACT",
        "NORMALIZED",
    ],

    "held_standalone_methods": [
        "SOURCE_KEYWORD",
        "SEMANTIC",
        "WIKIDATA_SEARCH",
    ],

    "decision_precedence": [
        "R2", "R1", "R3", "R4", "R5", "R6"
    ],

    "automatic_concept_merge": False,
    "semantic_top_k": None,

    "exploration": {
        "df_threshold": 100,
        "multi_concept_min": 2,
        "df_purpose": "HUB_CONTROL",
        "df_is_quality_threshold": False,
        "link_group_scope": "TOPIC_TARGET_CONTENT",
        "exclude_broad_links": False,
    },

    "reranking": {
        "status": "PROVISIONAL",
        "model_id": "BAAI/bge-m3",
        "revision": (
            "5617a9f61b028005a4858fdac845db406aefb181"
        ),
        "topic_input": "NAME_CONTEXT",
        "target_input": "OVERVIEW",
        "topic_max_seq_length": 512,
        "target_max_seq_length": 512,
        "normalize_embeddings": True,
        "similarity": "COSINE",
        "ranking_scope": "WITHIN_TOPIC",
        "absolute_similarity_threshold": None,
        "missing_overview": "UNSCORED",
        "topic_quality_monitoring": {
            "status": "DEFERRED",
            "metrics": [
                "target_count",
                "overview_coverage",
                "median_similarity",
                "max_similarity",
                "top10_mean_similarity",
            ],
        },
    },

    "service_ranking": {
        "release_year_weight": None,
        "personalization_enabled": False,
        "deduplication": "PENDING_SERVICE_DESIGN",
    },

    "human_review_completed": False,
}


# ==================================================
# 1. 기존 정책 및 평가 확인
# ==================================================

def load_parent(conn):

    parent = conn.execute("""
        SELECT *
        FROM enrichment.concept_link_policy
        WHERE policy_id = %s
    """, (PARENT_POLICY_ID,)).fetchone()

    if parent is None:
        raise RuntimeError("기존 사전등록 정책 없음")

    if parent["policy_stage"] != "PREREGISTERED":
        raise RuntimeError("상위 정책 상태 불일치")

    evaluation = conn.execute("""
        SELECT
            evaluation_id,
            run_id,
            policy_id
        FROM enrichment.concept_link_evaluation
        WHERE evaluation_id = %s
    """, (EVALUATION_ID,)).fetchone()

    if (
        evaluation is None
        or evaluation["run_id"] != RUN_ID
        or evaluation["policy_id"] != PARENT_POLICY_ID
    ):
        raise RuntimeError("평가 실험 정보 불일치")

    print("\n=== 기존 정책 및 평가 ===")
    print("Parent Policy ID:", PARENT_POLICY_ID)
    print("Evaluation ID:", EVALUATION_ID)
    print("Evidence Run ID:", RUN_ID)

    return parent


# ==================================================
# 2. 기존 Run 및 사전 스냅샷 확인
# ==================================================

def load_run_context(conn, parent):

    run_info = conn.execute("""
        SELECT
            run_id,
            snapshot_id,
            role_version
        FROM enrichment.concept_link_run
        WHERE run_id = %s
    """, (RUN_ID,)).fetchone()

    if run_info is None:
        raise RuntimeError("기존 Run 정보 없음")

    if run_info["role_version"] != parent["role_version"]:
        raise RuntimeError("사전 역할 버전 불일치")

    context = {
        "evidence_run_id": RUN_ID,
        "snapshot_id": (
            str(run_info["snapshot_id"])
            if run_info["snapshot_id"] is not None
            else None
        ),
        "role_version": run_info["role_version"],
        "df_source": "STORED_EVIDENCE_RUN_VALUES",
        "recalculate_df_after_catalog_expansion": True,
    }

    print("\n=== 사전 및 Run 정보 ===")

    print(json.dumps(
        context,
        ensure_ascii=False,
        indent=2,
        default=str,
    ))

    return context


# ==================================================
# 3. 정책 제약조건 확인
# ==================================================

def inspect_constraints(conn):

    rows = conn.execute("""
        SELECT
            conname,
            pg_get_constraintdef(oid) AS definition
        FROM pg_constraint
        WHERE conrelid =
            'enrichment.concept_link_policy'::regclass
          AND contype = 'c'
        ORDER BY conname
    """).fetchall()

    stage_checks = [
        row for row in rows
        if "policy_stage" in row["definition"]
    ]

    simple = [
        row for row in stage_checks
        if "parent_policy_id" not in row["definition"]
        and "selected_parameters" not in row["definition"]
    ]

    lifecycle = [
        row for row in stage_checks
        if "parent_policy_id" in row["definition"]
        and "selected_parameters" in row["definition"]
    ]

    if (
        len(stage_checks) != 2
        or len(simple) != 1
        or len(lifecycle) != 1
    ):
        raise RuntimeError(
            "예상과 다른 정책 제약조건: 자동 변경 중단"
        )

    print("\n=== 기존 정책 제약조건 ===")

    for row in stage_checks:
        print(row["conname"])
        print(row["definition"])

    migrated = [
        "PROVISIONAL" in row["definition"]
        for row in stage_checks
    ]

    if any(migrated) and not all(migrated):
        raise RuntimeError(
            "부분 마이그레이션 상태 발견"
        )

    for row in stage_checks:

        if (
            "PREREGISTERED" not in row["definition"]
            or "FINALIZED" not in row["definition"]
        ):
            raise RuntimeError(
                "기존 정책 상태 정의 불일치"
            )

    return stage_checks, all(migrated)


# ==================================================
# 4. 다른 정책 관련 제약조건 및 트리거 확인
# ==================================================

def inspect_dependencies(conn):

    constraints = conn.execute("""
        SELECT
            conrelid::regclass::text AS table_name,
            conname,
            pg_get_constraintdef(oid) AS definition
        FROM pg_constraint
        WHERE contype = 'c'
          AND conrelid IN (
            'enrichment.concept_link_decision'::regclass,
            'enrichment.concept_link_active_policy'::regclass,
            'enrichment.concept_link_evaluation'::regclass
          )
        ORDER BY table_name, conname
    """).fetchall()

    suspicious = [
        row for row in constraints
        if (
            "policy_stage" in row["definition"].lower()
            or "FINALIZED" in row["definition"].upper()
        )
    ]

    print("\n=== 관련 테이블의 정책 상태 제약조건 ===")

    print(json.dumps(
        suspicious,
        ensure_ascii=False,
        indent=2,
    ))

    if suspicious:
        raise RuntimeError(
            "관련 테이블 정책 상태 제약조건 확인 필요"
        )

    triggers = conn.execute("""
        SELECT
            tgrelid::regclass::text AS table_name,
            tgname,
            pg_get_triggerdef(oid) AS definition
        FROM pg_trigger
        WHERE NOT tgisinternal
          AND tgenabled <> 'D'
          AND tgrelid IN (
            'enrichment.concept_link_policy'::regclass,
            'enrichment.concept_link_decision'::regclass,
            'enrichment.concept_link_active_policy'::regclass,
            'enrichment.concept_link_evaluation'::regclass
          )
        ORDER BY table_name, tgname
    """).fetchall()

    print("\n=== 정책 관련 사용자 정의 트리거 ===")

    print(json.dumps(
        triggers,
        ensure_ascii=False,
        indent=2,
        default=str,
    ))

    if triggers:
        raise RuntimeError(
            "사용자 정의 트리거 확인 필요"
        )

    print("정책 관련 제약조건 및 트리거 검사: PASS")


# ==================================================
# 5. PROVISIONAL 상태 추가
# ==================================================

def migrate_constraints(conn, constraints):

    for row in constraints:

        conn.execute(
            sql.SQL("""
                ALTER TABLE enrichment.concept_link_policy
                DROP CONSTRAINT {}
            """).format(
                sql.Identifier(row["conname"])
            )
        )

    conn.execute("""
        ALTER TABLE enrichment.concept_link_policy
        ADD CONSTRAINT concept_link_policy_stage_v2_check
        CHECK (
            policy_stage IN (
                'PREREGISTERED',
                'PROVISIONAL',
                'FINALIZED'
            )
        )
    """)

    conn.execute("""
        ALTER TABLE enrichment.concept_link_policy
        ADD CONSTRAINT concept_link_policy_lifecycle_v2_check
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
    """)

    print("\n[OK] PROVISIONAL 상태 허용")


# ==================================================
# 6. 기존 Run의 전체 후보 및 근거 조회
# ==================================================

def load_candidates(conn):

    rows = conn.execute("""
        SELECT
            e.candidate_id,

            ARRAY_AGG(
                DISTINCT e.method::text
                ORDER BY e.method::text
            ) AS methods,

            ARRAY_AGG(
                DISTINCT e.candidate_tier::text
                ORDER BY e.candidate_tier::text
            ) FILTER (
                WHERE e.method = 'SEMANTIC'
                  AND e.candidate_tier IS NOT NULL
            ) AS semantic_tiers,

            ARRAY_AGG(
                DISTINCT e.concept_df
                ORDER BY e.concept_df
            ) FILTER (
                WHERE e.concept_df IS NOT NULL
            ) AS evidence_df_values,

            COUNT(*) AS evidence_count

        FROM enrichment.topic_concept_evidence e

        WHERE e.run_id = %s

        GROUP BY e.candidate_id
        ORDER BY e.candidate_id

    """, (RUN_ID,)).fetchall()

    if len(rows) != sum(EXPECTED.values()):
        raise RuntimeError(
            f"후보 수 불일치: {len(rows):,}"
        )

    print("\n전체 조회 후보:", f"{len(rows):,}")

    return rows


# ==================================================
# 7. 후보별 정책 적용
# ==================================================

def decide(row):

    methods = set(row["methods"])
    tiers = set(row["semantic_tiers"] or [])

    # R2 우선 적용
    if methods & {"EXACT", "NORMALIZED"}:

        status = "ACCEPTED"
        rule_id = "R2"
        reason = "EXACT_OR_NORMALIZED_PROVISIONAL"

    elif "SOURCE_KEYWORD" in methods:

        status = "HELD"
        rule_id = "R1"
        reason = "SOURCE_KEYWORD_WITHOUT_EXACT_MATCH"

    elif "STRONG" in tiers:

        status = "HELD"
        rule_id = "R3"
        reason = "SEMANTIC_STRONG_NOT_APPROVED"

    elif "WEAK" in tiers:

        status = "HELD"
        rule_id = "R4"
        reason = "SEMANTIC_WEAK_NOT_APPROVED"

    elif "WIKIDATA_SEARCH" in methods:

        status = "HELD"
        rule_id = "R5"
        reason = "WIKIDATA_MAPPING_NOT_VERIFIED"

    elif "BELOW_THRESHOLD" in tiers:

        status = "HELD"
        rule_id = "R6"
        reason = "SEMANTIC_BELOW_THRESHOLD"

    else:

        # 예상하지 못한 후보를 임의로 보류하지 않음
        raise RuntimeError(
            f"분류 불가능 후보: {row}"
        )

    df_values = row["evidence_df_values"] or []

    payload = {
        "policy_status": "PROVISIONAL",
        "evidence_run_id": RUN_ID,
        "methods": sorted(methods),
        "semantic_tiers": sorted(tiers),
        "evidence_count": row["evidence_count"],

        "concept_df": (
            df_values[0]
            if len(df_values) == 1
            else None
        ),

        "evidence_df_values": df_values,
        "human_review_completed": False,
        "automatic_concept_merge": False,
    }

    return {
        "candidate_id": row["candidate_id"],
        "status": status,
        "rule_id": rule_id,
        "reason": reason,
        "decision_payload": payload,
    }


# ==================================================
# 8. 정책 적용 결과 집계
# ==================================================

def summarize(decisions):

    status_counts = Counter(
        row["status"]
        for row in decisions
    )

    rule_counts = Counter(
        (row["rule_id"], row["status"])
        for row in decisions
    )

    print("\n=== 정책 적용 결과 ===")

    for status, count in sorted(status_counts.items()):
        print(f"{status}: {count:,}")

    print("\n=== 규칙별 결정 ===")

    for (rule, status), count in sorted(
        rule_counts.items()
    ):
        print(f"{rule} | {status}: {count:,}")

    if dict(status_counts) != EXPECTED:
        raise RuntimeError(
            "예상한 채택·보류 수와 불일치"
        )

    return {
        "total_candidates": len(decisions),
        "status_counts": dict(status_counts),
        "rule_counts": {
            f"{rule}_{status}": count
            for (rule, status), count
            in rule_counts.items()
        },
    }


# ==================================================
# 9. 후보 ID 집합 정합성 검증
# ==================================================

def verify_candidate_sets(conn, decisions):

    # 기존 B03 분석의 채택 조건을 SQL로 재현
    accepted_rows = conn.execute("""
        SELECT DISTINCT candidate_id
        FROM enrichment.topic_concept_evidence
        WHERE run_id = %s
          AND method IN ('EXACT', 'NORMALIZED')
    """, (RUN_ID,)).fetchall()

    expected_accepted = {
        row["candidate_id"]
        for row in accepted_rows
    }

    actual_accepted = {
        row["candidate_id"]
        for row in decisions
        if row["status"] == "ACCEPTED"
    }

    # 기존 Run 전체 후보
    candidate_rows = conn.execute("""
        SELECT DISTINCT candidate_id
        FROM enrichment.topic_concept_evidence
        WHERE run_id = %s
    """, (RUN_ID,)).fetchall()

    expected_all = {
        row["candidate_id"]
        for row in candidate_rows
    }

    actual_ids = [
        row["candidate_id"]
        for row in decisions
    ]

    actual_all = set(actual_ids)

    missing = expected_all - actual_all
    unexpected = actual_all - expected_all

    duplicates = len(actual_ids) - len(actual_all)

    accepted_missing = (
        expected_accepted - actual_accepted
    )

    accepted_unexpected = (
        actual_accepted - expected_accepted
    )

    expected_held = (
        expected_all - expected_accepted
    )

    actual_held = {
        row["candidate_id"]
        for row in decisions
        if row["status"] == "HELD"
    }

    print("\n=== 후보 집합 정합성 검증 ===")

    print(
        "기존 분석 조건의 채택 후보:",
        len(expected_accepted),
    )

    print(
        "이번 정책 채택 후보:",
        len(actual_accepted),
    )

    print("누락 후보:", len(missing))
    print("예상 외 후보:", len(unexpected))
    print("중복 결정:", duplicates)

    print(
        "누락 채택 후보:",
        len(accepted_missing),
    )

    print(
        "예상 외 채택 후보:",
        len(accepted_unexpected),
    )

    print(
        "보류 후보 집합 일치:",
        expected_held == actual_held,
    )

    if (
        missing
        or unexpected
        or duplicates
        or accepted_missing
        or accepted_unexpected
        or expected_held != actual_held
    ):
        raise RuntimeError("후보 집합 불일치")

    print("후보 집합 검증: PASS")

    return {
        "candidate_set_verified": True,
        "accepted_set_verified": True,
        "held_set_verified": True,
        "missing_candidates": 0,
        "unexpected_candidates": 0,
        "duplicate_decisions": 0,
        "missing_accepted_candidates": 0,
        "unexpected_accepted_candidates": 0,
        "verification_source": (
            "RUN_EVIDENCE_SQL_RECOMPUTATION"
        ),
    }


# ==================================================
# 10. 평가 결과 요약
# ==================================================

def build_evaluation_summary(conn, summary):

    reviews = conn.execute("""
        SELECT
            r.reviewer_type,
            COUNT(*) AS review_count

        FROM enrichment.concept_link_review r

        JOIN enrichment.concept_link_sample s
          ON s.sample_id = r.sample_id

        WHERE s.evaluation_id = %s

        GROUP BY r.reviewer_type

    """, (EVALUATION_ID,)).fetchall()

    review_counts = {
        row["reviewer_type"]: row["review_count"]
        for row in reviews
    }

    if review_counts.get("LLM", 0) != 200:
        raise RuntimeError(
            f"기존 LLM 평가 건수 불일치: {review_counts}"
        )

    return {
        **summary,

        "evaluation_id": EVALUATION_ID,
        "evidence_run_id": RUN_ID,
        "review_counts": review_counts,

        "human_review_completed": False,
        "policy_finalized": False,

        "selection_reason": (
            "EXACT_NORMALIZED_PROVISIONAL_BASELINE"
        ),

        "policy_changes": {
            "previous_precedence": [
                "R1", "R2", "R3", "R4", "R5", "R6"
            ],
            "selected_precedence": [
                "R2", "R1", "R3", "R4", "R5", "R6"
            ],
            "semantic_only_accepted": False,
            "source_keyword_only_accepted": False,
            "unverified_wikidata_only_accepted": False,
            "absolute_similarity_cutoff_applied": False,
        },

        "known_limitations": [
            "KEYWORD_SENSE_MISMATCH",
            "TOPIC_CENTRALITY_NOT_VERIFIED",
            "SOURCE_TEXT_ROLE_MIXTURE",
            "HUB_CONCENTRATION",
            "CATALOG_SAMPLE_BIAS",
            "HUMAN_REVIEW_INCOMPLETE",
            "RERANK_DIAGNOSTIC_SMALL_SAMPLE",
        ],

        "context_rerank_diagnostic": {
            "case_count": 30,
            "overview_labeled_cases": 14,
            "keyword_only_labeled_cases": 16,
            "hub_topic_count": 3,
            "hub_topic_target_pairs": 1545,
            "unique_overviews": 546,
            "name_context_512_auc_gpt": 0.825,
            "name_context_512_auc_claude": 0.844444,
            "diagnostic_only": True,
            "absolute_cutoff_validated": False,
            "independent_ranking_evaluation": False,
        },
    }


# ==================================================
# 11. 정책 등록 정보 구성
# ==================================================

def build_policy_values(
    parent,
    parameters,
    evaluation_summary,
):

    criteria = {
        **parent["selection_criteria"],

        "preregistered_decision_precedence": (
            parent["selection_criteria"][
                "decision_precedence"
            ]
        ),

        "decision_precedence": (
            parameters["decision_precedence"]
        ),

        "provisional_policy": True,
        "production_activation": False,
    }

    return {
        "policy_stage": "PROVISIONAL",
        "parent_policy_id": PARENT_POLICY_ID,
        "role_version": parent["role_version"],
        "rules": RULES,
        "selection_criteria": criteria,
        "selected_parameters": parameters,
        "evaluation_summary": evaluation_summary,
    }


# ==================================================
# 12. 신규 잠정 정책 등록
# ==================================================

def register_policy(conn, values):

    row = conn.execute("""
        INSERT INTO enrichment.concept_link_policy (
            policy_version,
            policy_stage,
            parent_policy_id,
            role_version,
            rules,
            selection_criteria,
            selected_parameters,
            evaluation_summary
        )

        VALUES (
            %s, %s, %s, %s,
            %s, %s, %s, %s
        )

        RETURNING policy_id

    """, (
        POLICY_VERSION,
        values["policy_stage"],
        values["parent_policy_id"],
        values["role_version"],
        Jsonb(values["rules"]),
        Jsonb(values["selection_criteria"]),
        Jsonb(values["selected_parameters"]),
        Jsonb(values["evaluation_summary"]),
    )).fetchone()

    print("\n[OK] 잠정 정책 등록:", row["policy_id"])

    return row["policy_id"]


# ==================================================
# 13. 전체 후보 결정 적재
# ==================================================

def insert_decisions(conn, policy_id, decisions):

    values = [
        (
            row["candidate_id"],
            policy_id,
            RUN_ID,
            row["status"],
            row["rule_id"],
            row["reason"],
            Jsonb(row["decision_payload"]),
        )
        for row in decisions
    ]

    with conn.cursor() as cur:

        cur.executemany("""
            INSERT INTO enrichment.concept_link_decision (
                candidate_id,
                policy_id,
                evidence_run_id,
                status,
                rule_id,
                reason,
                decision_payload
            )

            VALUES (
                %s, %s, %s, %s,
                %s, %s, %s
            )

        """, values)

    print(
        "\n[OK] 관계 결정 적재:",
        f"{len(values):,}개",
    )


# ==================================================
# 14. DB 적재 결과 검증
# ==================================================

def verify(conn, policy_id, decisions):

    rows = conn.execute("""
        SELECT
            candidate_id,
            evidence_run_id,
            status,
            rule_id,
            reason,
            decision_payload

        FROM enrichment.concept_link_decision

        WHERE policy_id = %s

    """, (policy_id,)).fetchall()

    expected = {
        row["candidate_id"]: (
            RUN_ID,
            row["status"],
            row["rule_id"],
            row["reason"],
            row["decision_payload"],
        )
        for row in decisions
    }

    actual = {
        row["candidate_id"]: (
            row["evidence_run_id"],
            row["status"],
            row["rule_id"],
            row["reason"],
            row["decision_payload"],
        )
        for row in rows
    }

    if len(rows) != len(decisions):
        raise RuntimeError("적재 건수 불일치")

    if len(actual) != len(rows):
        raise RuntimeError("중복 결정 발견")

    if actual != expected:
        raise RuntimeError(
            "적재된 후보별 결정 데이터 불일치"
        )

    print("\n=== 최종 적재 검증 ===")
    print("Policy ID:", policy_id)
    print("정책 버전:", POLICY_VERSION)
    print("결정 수:", f"{len(rows):,}")

    counts = Counter(
        row["status"]
        for row in rows
    )

    for status, count in sorted(counts.items()):
        print(f"{status}: {count:,}")

    print("전체 후보별 결정 검증: PASS")


# ==================================================
# 15. 현재 서비스 활성 정책 조회
# ==================================================

def load_active_policy(conn):

    return conn.execute("""
        SELECT *
        FROM enrichment.concept_link_active_policy
        ORDER BY singleton_id
    """).fetchall()


# ==================================================
# 16. Main
# ==================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--run",
        action="store_true",
        help="실제 DB 반영",
    )

    args = parser.parse_args()

    print(
        "실행 모드:",
        "WRITE" if args.run else "DRY RUN"
    )

    with psycopg.connect(
        os.environ["ENRICHMENT_DB_DSN"],
        row_factory=dict_row,
    ) as conn:

        conn.execute("""
            SET TRANSACTION ISOLATION LEVEL
            REPEATABLE READ
        """)

        if not args.run:
            conn.execute(
                "SET TRANSACTION READ ONLY"
            )

        conn.execute(
            "SET LOCAL lock_timeout = '5s'"
        )

        # ------------------------------------------
        # 기존 정책 및 스키마 확인
        # ------------------------------------------

        parent = load_parent(conn)

        dictionary_context = load_run_context(
            conn,
            parent,
        )

        parameters = {
            **PARAMETERS,
            "dictionary_context": dictionary_context,
        }

        constraints, migrated = inspect_constraints(
            conn
        )

        inspect_dependencies(conn)

        active_before = load_active_policy(conn)

        # ------------------------------------------
        # 정책 적용 및 후보 집합 검증
        # ------------------------------------------

        candidates = load_candidates(conn)

        decisions = [
            decide(row)
            for row in candidates
        ]

        summary = summarize(decisions)

        summary["set_verification"] = (
            verify_candidate_sets(
                conn,
                decisions,
            )
        )

        evaluation_summary = build_evaluation_summary(
            conn,
            summary,
        )

        print("\n=== 평가 요약 ===")

        print(json.dumps(
            evaluation_summary,
            ensure_ascii=False,
            indent=2,
            default=str,
        ))

        policy_values = build_policy_values(
            parent,
            parameters,
            evaluation_summary,
        )

        # ------------------------------------------
        # 동일 버전 등록 여부 확인
        # ------------------------------------------

        existing = conn.execute("""
            SELECT *
            FROM enrichment.concept_link_policy
            WHERE policy_version = %s
        """, (POLICY_VERSION,)).fetchone()

        if existing:

            mismatches = [
                key
                for key, value in policy_values.items()
                if existing[key] != value
            ]

            if mismatches:
                raise RuntimeError(
                    "동일 버전 정책의 설정이 다릅니다: "
                    + ", ".join(mismatches)
                )

            if not migrated:
                raise RuntimeError(
                    "잠정 정책은 존재하지만 "
                    "제약조건 변경 상태 불일치"
                )

            verify(
                conn,
                existing["policy_id"],
                decisions,
            )

            print("\n이미 동일 정책이 등록되어 있습니다.")
            print("DB 변경 없음")

            return

        # ------------------------------------------
        # Dry Run
        # ------------------------------------------

        if not args.run:

            print("\n=== 예정 작업 ===")

            if not migrated:
                print("1. PROVISIONAL 제약조건 추가")
            else:
                print("1. 기존 제약조건 재사용")

            print("2. 신규 잠정 정책 등록")
            print("3. 전체 관계 결정 등록")
            print("4. 후보별 적재 결과 검증")
            print("5. 활성 정책 변경하지 않음")

            print("\n=== 현재 활성 정책 ===")
            print(active_before)

            print("\nDRY RUN 완료")
            print("DB 변경 없음")

            return

        # ------------------------------------------
        # 실제 등록
        # ------------------------------------------

        if not migrated:

            migrate_constraints(
                conn,
                constraints,
            )

            _, migration_verified = (
                inspect_constraints(conn)
            )

            if not migration_verified:
                raise RuntimeError(
                    "제약조건 변경 검증 실패"
                )

        policy_id = register_policy(
            conn,
            policy_values,
        )

        insert_decisions(
            conn,
            policy_id,
            decisions,
        )

        verify(
            conn,
            policy_id,
            decisions,
        )

        # ------------------------------------------
        # 활성 정책 보존 확인
        # ------------------------------------------

        active_after = load_active_policy(conn)

        if active_before != active_after:
            raise RuntimeError("활성 정책 변경 발견")

        print("\n=== 현재 활성 정책 ===")
        print(active_after)

        print("활성 정책 보존 검증: PASS")

    # with 블록 정상 종료 시 COMMIT
    # 예외 발생 시 전체 트랜잭션 ROLLBACK

    print("\n=== COMMIT 완료 ===")
    print("잠정 정책 등록 완료")
    print("기존 사전등록 정책 보존")
    print("기존 후보 및 근거 보존")
    print("서비스 활성 정책 변경 없음")
    print("LLM API 호출 없음")


if __name__ == "__main__":
    main()
