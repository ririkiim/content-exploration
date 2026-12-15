
#!/usr/bin/env python3
"""24. 기존 문맥 LLM 매핑 판정의 재사용 범위 및 추가 실행 대상 분석.

읽기 전용 분석:
- 38번의 전체 매핑 후보(S/M 참여 + 경쟁 후보)를 사용
- 28/29번의 기존 판정을 연결
- 프롬프트, 모델, 표본 조건 확인
- CTRL_ 합성 ID는 자동 연결하지 않음
- 재사용 불확실한 결과는 HOLD
- 추가 LLM 비용 추정
- 관계 승인 및 DB 변경 없음
"""

import argparse
import csv
import json
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / "exploration_v3/staging/entity"

COMPETITORS = BASE / "38_relation_competing_mappings.csv"
PRIORITIES = BASE / "43_mapping_review_priority.csv"
LLM_RESULTS = BASE / "28_mapping_context_llm.csv"
DECISIONS = BASE / "29_mapping_decisions.csv"
CONTEXT = BASE / "27_mapping_context.csv"

OUTPUT = BASE / "45_mapping_decision_scope.csv"
REPORT = BASE / "46_mapping_decision_scope_report.json"

PROMPT_VERSION = "context_mapping_v1_2"
VALID_DECISIONS = {"APPROVE", "HOLD", "REJECT"}

FIELDS = [
    "staging_id", "qid", "normalized_term",
    "content_df", "candidate_count",
    "relation_participation",
    "s_participation", "m_participation",
    "review_score",
    "mapping_decision", "integration_status",
    "integration_reason",
    "old_decision", "old_prompt_version",
    "old_model", "old_sample_count",
    "current_sample_count",
    "old_sampling_method", "current_sampling_method",
    "old_sampling_seed", "current_sampling_seed",
    "existing_run_id",
    "reason_codes",
    "next_action",
    "relation_decision",
    "service_eligible",
]


def read_csv(path, required=True):
    if not path.exists():
        if required:
            raise FileNotFoundError(path)
        return []

    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path, rows):
    temp = path.with_name(path.name + ".tmp")

    with temp.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(
            f, fieldnames=FIELDS, extrasaction="ignore"
        )
        writer.writeheader()
        writer.writerows(rows)

    temp.replace(path)


def integer(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def index_unique(rows, label):
    result = {}
    duplicates = []

    for row in rows:
        key = (
            (row.get("staging_id") or "").strip(),
            (row.get("qid") or "").strip(),
        )

        if not all(key):
            continue

        if key in result:
            duplicates.append(key)
        else:
            result[key] = row

    if duplicates:
        raise ValueError(
            f"{label} 중복 키 {len(duplicates)}개: "
            f"{duplicates[:5]}"
        )

    return result

def index_context(rows):
    """27번 작품별 문맥 행을 매핑 후보 단위로 집계."""
    grouped = defaultdict(list)

    for row in rows:
        key = (
            (row.get("staging_id") or "").strip(),
            (row.get("qid") or "").strip(),
        )

        if all(key):
            grouped[key].append(row)

    result = {}

    for key, works in grouped.items():
        methods = {
            (r.get("sampling_method") or "").strip()
            for r in works
            if r.get("sampling_method")
        }
        seeds = {
            (r.get("sampling_seed") or "").strip()
            for r in works
            if r.get("sampling_seed")
        }

        result[key] = {
            "sample_count": str(len(works)),
            "sampling_method": (
                next(iter(methods)) if len(methods) == 1 else ""
            ),
            "sampling_seed": (
                next(iter(seeds)) if len(seeds) == 1 else ""
            ),
            "context_fingerprint": "",
        }

    return result


def classify(candidate, old, llm, context, expected_model,
             min_samples):
    """재사용 판정. 검증 불가능한 조건은 안전하게 보류."""

    if old is None:
        return "NOT_EVALUATED", "NO_EXISTING_DECISION"

    if llm is None:
        return "NEEDS_RERUN", "MISSING_LLM_PROVENANCE"

    if old.get("decision") not in VALID_DECISIONS:
        return "NEEDS_RERUN", "INVALID_DECISION"

    if old.get("prompt_version") != PROMPT_VERSION:
        return "NEEDS_RERUN", "PROMPT_VERSION_MISMATCH"

    if llm.get("prompt_version") != PROMPT_VERSION:
        return "NEEDS_RERUN", "LLM_PROMPT_VERSION_MISMATCH"

    if old.get("model") != llm.get("model"):
        return "NEEDS_RERUN", "MODEL_PROVENANCE_MISMATCH"

    if not expected_model:
        return "NEEDS_POLICY_CHECK", "EXPECTED_MODEL_NOT_SET"

    if llm.get("model") != expected_model:
        return "NEEDS_RERUN", "MODEL_MISMATCH"

    if llm.get("error"):
        return "NEEDS_RERUN", "LLM_ERROR"

    if old.get("run_id") != llm.get("run_id"):
        return "NEEDS_RERUN", "RUN_ID_MISMATCH"

    old_n = integer(llm.get("sample_count"), -1)

    if old_n < min_samples:
        return "NEEDS_RERUN", "INSUFFICIENT_SAMPLE"

    if context is None:
        return "NEEDS_CONTEXT_CHECK", "CURRENT_CONTEXT_NOT_FOUND"

    current_n = integer(context.get("sample_count"), -1)

    if current_n < 0:
        return "NEEDS_CONTEXT_CHECK", "CURRENT_SAMPLE_UNKNOWN"

    if old_n < current_n:
        return "NEEDS_RERUN", "SAMPLE_SIZE_INCREASED"

    # 표본 방식과 seed가 달라지면 기존 결과를 그대로 사용하지 않음.
    for field in ("sampling_method", "sampling_seed"):
        previous = str(llm.get(field) or "").strip()
        current = str(context.get(field) or "").strip()

        if not previous or not current:
            return "NEEDS_CONTEXT_CHECK", f"{field.upper()}_UNKNOWN"

        if previous != current:
            return "NEEDS_RERUN", f"{field.upper()}_CHANGED"

    # 표본 수, 방법, seed가 같더라도 작품 집합이
    # 완전히 동일하다는 보장은 없다.
    # 검증 가능한 작품 ID fingerprint가 없으면 자동 재사용 금지.
    old_fingerprint = str(
        llm.get("context_fingerprint") or ""
    ).strip()
    current_fingerprint = str(
        context.get("context_fingerprint") or ""
    ).strip()

    if not old_fingerprint or not current_fingerprint:
        return "NEEDS_CONTEXT_CHECK", "CONTEXT_FINGERPRINT_MISSING"

    if old_fingerprint != current_fingerprint:
        return "NEEDS_RERUN", "CONTEXT_FINGERPRINT_CHANGED"

    return "REUSABLE", "MATCHED_PROVENANCE"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--expected-model",
        default="",
        help="재사용을 허용할 기존 LLM 모델명(정확히 일치)",
    )
    parser.add_argument(
        "--min-samples",
        type=int,
        default=3,
    )
    parser.add_argument(
        "--input-tokens",
        type=int,
        default=5000,
        help="추가 LLM 후보당 예상 입력 토큰",
    )
    parser.add_argument(
        "--output-tokens",
        type=int,
        default=1000,
        help="추가 LLM 후보당 예상 출력 토큰",
    )
    parser.add_argument(
        "--max-batch",
        type=int,
        default=100,
        help="우선 실행 대상으로 표시할 최대 후보 수",
    )
    parser.add_argument(
        "--min-df",
        type=int,
        default=1,
    )
    args = parser.parse_args()

    if args.min_samples < 1 or args.max_batch < 1:
        parser.error("min-samples, max-batch는 1 이상이어야 합니다")

    competitors = read_csv(COMPETITORS)
    priorities = index_unique(read_csv(PRIORITIES), "43번")
    old_llm = read_csv(LLM_RESULTS, required=False)
    old_decisions = read_csv(DECISIONS, required=False)
    contexts = read_csv(CONTEXT, required=False)

    # 통제 사례는 실제 staging_id 대응표가 검증되기 전까지
    # 일반 후보 판정으로 재사용하지 않는다.
    controls = [
        r for r in old_llm + old_decisions
        if (r.get("staging_id") or "").startswith("CTRL_")
    ]

    llm_index = index_unique(
        [r for r in old_llm
         if not (r.get("staging_id") or "").startswith("CTRL_")],
        "28번",
    )
    decision_index = index_unique(
        [r for r in old_decisions
         if not (r.get("staging_id") or "").startswith("CTRL_")],
        "29번",
    )
    context_index = index_context(
        [r for r in contexts
         if not (r.get("staging_id") or "").startswith("CTRL_")]
    )

    candidate_keys = {
        (r["staging_id"], r["qid"]) for r in competitors
    }
    if len(candidate_keys) != len(competitors):
        raise ValueError("38번에 중복 staging_id/QID가 있습니다")

    participating = {
        (r["staging_id"], r["qid"])
        for r in competitors
        if r["relation_participation"] == "PARTICIPATING"
    }

    counts = Counter()
    rows = []

    for candidate in competitors:
        sid = candidate["staging_id"]
        qid = candidate["qid"]
        key = (sid, qid)

        old = decision_index.get(key)
        llm = llm_index.get(key)
        context = context_index.get(key)
        priority = priorities.get(key, {})

        status, reason = classify(
            candidate, old, llm, context,
            args.expected_model, args.min_samples,
        )

        # 과거 HOLD/REJECT/APPROVE를 재사용할 수 있는지와
        # 판정값 자체를 구분한다.
        reusable = status == "REUSABLE"
        old_decision = old.get("decision", "") if old else ""

        if reusable:
            mapping_decision = old_decision
        else:
            mapping_decision = "HOLD"

        df = integer(candidate.get("content_df"))

        # 추가 LLM 대상 선정 기준:
        # S층 우선 / df 하한 / 높은 관계 참여 영향도
        # 단, HOLD도 기존 근거가 충분하면 재실행을 강제하지 않는다.
        if reusable:
            next_action = "REUSE"
        elif status == "NEEDS_CONTEXT_CHECK":
            next_action = "CHECK_CONTEXT_PROVENANCE"
        elif status == "NEEDS_POLICY_CHECK":
            next_action = "SET_EXPECTED_MODEL"
        elif df < args.min_df:
            next_action = "DEFER_LOW_DF"
        else:
            next_action = "LLM_CANDIDATE"

        rows.append({
            "staging_id": sid,
            "qid": qid,
            "normalized_term": candidate.get("normalized_term", ""),
            "content_df": df,
            "candidate_count": candidate.get("candidate_count", ""),
            "relation_participation": candidate.get(
                "relation_participation", ""
            ),
            "s_participation": priority.get("s_participation", "0"),
            "m_participation": priority.get("m_participation", "0"),
            "review_score": priority.get("review_score", ""),
            "mapping_decision": mapping_decision,
            "integration_status": status,
            "integration_reason": reason,
            "old_decision": old_decision,
            "old_prompt_version": old.get(
                "prompt_version", ""
            ) if old else "",
            "old_model": llm.get("model", "") if llm else "",
            "old_sample_count": llm.get(
                "sample_count", ""
            ) if llm else "",
            "current_sample_count": context.get(
                "sample_count", ""
            ) if context else "",
            "old_sampling_method": llm.get(
                "sampling_method", ""
            ) if llm else "",
            "current_sampling_method": context.get(
                "sampling_method", ""
            ) if context else "",
            "old_sampling_seed": llm.get(
                "sampling_seed", ""
            ) if llm else "",
            "current_sampling_seed": context.get(
                "sampling_seed", ""
            ) if context else "",
            "existing_run_id": old.get(
                "run_id", ""
            ) if old else "",
            "reason_codes": old.get(
                "reason_codes", ""
            ) if old else "",
            "next_action": next_action,
            "relation_decision": "NOT_EVALUATED",
            "service_eligible": "0",
        })
        counts[status] += 1

    def rank(row):
        return (
            0 if row["s_participation"] == "1" else 1,
            0 if row["relation_participation"] == "PARTICIPATING" else 1,
            -number(row["review_score"]),
            -integer(row["content_df"]),
            row["staging_id"],
            row["qid"],
        )

    candidates_to_run = sorted(
        [r for r in rows if r["next_action"] == "LLM_CANDIDATE"],
        key=rank,
    )

    # 선정은 전체 후보의 비용 분석과 별도로 수행.
    # 이 파일은 실제 LLM을 실행하지 않는다.
    selected = {
        (r["staging_id"], r["qid"])
        for r in candidates_to_run[:args.max_batch]
    }

    for row in rows:
        key = (row["staging_id"], row["qid"])
        if key in selected:
            row["next_action"] = "LLM_BATCH_PRIORITY"

    rows.sort(key=rank)
    write_csv(OUTPUT, rows)

    token_per_candidate = (
        args.input_tokens + args.output_tokens
    )

    report = {
        "scope": {
            "total_mapping_candidates": len(rows),
            "participating": len(participating),
            "competing_only": len(rows) - len(participating),
            "synthetic_control_rows_excluded": len(controls),
            "unmatched_existing_decisions": sum(
                key not in candidate_keys for key in decision_index
            ),
        },
        "integration_status_counts": dict(counts),
        "reused_decision_counts": dict(Counter(
            r["mapping_decision"]
            for r in rows
            if r["integration_status"] == "REUSABLE"
        )),
        "next_action_counts": dict(Counter(
            r["next_action"] for r in rows
        )),
        "cost_estimate": {
            "candidate_count": len(candidates_to_run),
            "tokens_per_candidate": token_per_candidate,
            "estimated_total_tokens": (
                len(candidates_to_run) * token_per_candidate
            ),
            "priority_batch_count": len(selected),
            "estimated_priority_batch_tokens": (
                len(selected) * token_per_candidate
            ),
            "note": (
                "토큰 추정치이며 실제 API 비용이 아님. "
                "모델별 입력/출력 단가 별도 적용 필요."
            ),
        },
        "safety": {
            "database_writes": False,
            "network_calls": 0,
            "llm_calls": 0,
            "relationship_approval": False,
            "service_activation": False,
        },
    }

    REPORT.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"\n출력: {OUTPUT}")
    print(f"출력: {REPORT}")


if __name__ == "__main__":
    main()
