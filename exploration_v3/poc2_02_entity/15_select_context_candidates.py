
import argparse
import csv
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / "exploration_v3" / "staging" / "entity"

CANDIDATES = BASE / "23_mapping_review.csv"
INITIAL = BASE / "26_mapping_llm_results.csv"
CONTEXT = BASE / "27_mapping_context_all.csv"
OUTPUT = BASE / "27_mapping_selection.csv"

MIN_WORKS = 3

FIELDS = [
    "staging_id",
    "qid",
    "normalized_term",
    "content_df",
    "sample_count",
    "initial_decision",
    "initial_confidence",
    "needs_content_context",
    "selection_status",
    "selection_reason_codes",
    "revisit_condition",
]


def read_csv(path):
    if not path.exists():
        raise FileNotFoundError(f"파일 없음: {path}")

    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def key(row):
    return (row["staging_id"], row["qid"])


def as_bool(value):
    return str(value).strip().lower() in {
        "true", "1", "yes"
    }


def needs_review(row):
    decision = row.get("decision", "").strip().upper()
    confidence = row.get("confidence", "").strip().lower()

    if decision == "HOLD":
        return True, "INITIAL_HOLD"

    if as_bool(row.get("needs_content_context")):
        return True, "CONTEXT_REQUIRED"

    if confidence == "low":
        return True, "LOW_CONFIDENCE"

    if decision in {"APPROVE", "REJECT"}:
        if confidence in {"high", "medium"}:
            return False, "INITIAL_DECISION_REUSED"

    return True, "UNCERTAIN_INITIAL_RESULT"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--candidates", type=Path, default=CANDIDATES
    )
    parser.add_argument(
        "--initial", type=Path, default=INITIAL
    )
    parser.add_argument(
        "--context", type=Path, default=CONTEXT
    )
    parser.add_argument(
        "--output", type=Path, default=OUTPUT
    )
    args = parser.parse_args()

    candidates = read_csv(args.candidates)
    initial_rows = read_csv(args.initial)
    context_rows = read_csv(args.context)

    if len({key(r) for r in candidates}) != len(candidates):
        raise ValueError("후보 CSV에 중복 매핑이 있습니다.")

    # 1차 검증 결과: 성공한 결과만 재사용
    initial = {}
    for row in initial_rows:
        if row.get("status") == "success":
            initial[key(row)] = row

    # 작품 문맥을 후보별로 정리
    contexts = defaultdict(list)

    for row in context_rows:
        contexts[key(row)].append(row)

    results = []

    for candidate in candidates:
        candidate_key = key(candidate)
        initial_row = initial.get(candidate_key)
        works = contexts.get(candidate_key, [])

        content_df = 0
        sample_count = 0

        if works:
            counts = {
                int(row["content_df"])
                for row in works
            }

            if len(counts) != 1:
                raise ValueError(
                    f"content_df 불일치: {candidate_key}"
                )

            content_df = counts.pop()
            sample_count = len({
                row["content_id"]
                for row in works
                if row.get("content_id")
            })

        initial_decision = ""
        initial_confidence = ""
        context_needed = ""

        if initial_row is None:
            status = "NEEDS_INITIAL_REVIEW"
            reason = "INITIAL_RESULT_MISSING"
            revisit = "RUN_INITIAL_VALIDATION"

        else:
            initial_decision = initial_row.get(
                "decision", ""
            )
            initial_confidence = initial_row.get(
                "confidence", ""
            )
            context_needed = initial_row.get(
                "needs_content_context", ""
            )

            required, reason = needs_review(initial_row)

            if not required:
                status = "REUSE_INITIAL"
                revisit = ""

            elif not works:
                status = "DEFERRED"
                reason = "CONTEXT_NOT_EXTRACTED"
                revisit = "EXTRACT_CONTEXT"

            elif content_df < MIN_WORKS:
                status = "DEFERRED"
                reason = "LOW_CONTENT_DF"
                revisit = "CONTENT_DF_GTE_3"

            elif sample_count < MIN_WORKS:
                status = "DEFERRED"
                reason = "LOW_SAMPLE_COUNT"
                revisit = "RESAMPLE_CONTEXT"

            else:
                status = "PENDING_CONTEXT_LLM"
                revisit = ""

        results.append({
            "staging_id": candidate_key[0],
            "qid": candidate_key[1],
            "normalized_term": candidate["normalized_term"],
            "content_df": content_df,
            "sample_count": sample_count,
            "initial_decision": initial_decision,
            "initial_confidence": initial_confidence,
            "needs_content_context": context_needed,
            "selection_status": status,
            "selection_reason_codes": reason,
            "revisit_condition": revisit,
        })

    args.output.parent.mkdir(parents=True, exist_ok=True)

    with args.output.open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(results)

    counts = Counter(
        row["selection_status"] for row in results
    )

    print(f"전체 후보: {len(results)}")

    for status in (
        "REUSE_INITIAL",
        "PENDING_CONTEXT_LLM",
        "DEFERRED",
        "NEEDS_INITIAL_REVIEW",
    ):
        print(f"{status}: {counts[status]}")

    print(f"저장: {args.output}")


if __name__ == "__main__":
    main()
