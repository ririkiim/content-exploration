
import argparse
import csv
import time
from collections import Counter
from pathlib import Path

from dotenv import load_dotenv

from importlib import import_module

# 숫자로 시작하는 파일명은 일반 import가 불가능하므로
# importlib를 사용한다.
llm = import_module("12_mapping_llm")

load_dotenv()

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / "exploration_v3/staging/entity"

INPUT = BASE / "23_mapping_review_full.csv"
OUTPUT = BASE / "26_mapping_llm_results_full.csv"

RESULT_FIELDS = [
    "staging_id",
    "qid",
    "normalized_term",
    "match_evidence",
    "risk_flag",
    "sample_types",
    "decision",
    "confidence",
    "reason",
    "keyword_meaning",
    "qid_meaning",
    "needs_content_context",
    "model",
    "prompt_version",
    "input_tokens",
    "put_tokens",
    "status",
    "error",
]


def read_csv(path):
    if not path.exists():
        return []

    with path.open(
        encoding="utf-8-sig", newline=""
    ) as f:
        return list(csv.DictReader(f))


def save_csv(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)

    temporary = path.with_suffix(".tmp")

    with temporary.open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        writer = csv.DictWriter(
            f,
            fieldnames=RESULT_FIELDS,
            extrasaction="ignore",
        )
        writer.writeheader()
        writer.writerows(rows)

    temporary.replace(path)


def key(row):
    return (row["staging_id"], row["qid"])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--delay", type=float, default=1.0)
    parser.add_argument("--model", default=llm.MODEL_NAME)
    parser.add_argument("--terms", nargs="+", default=None)
    args = parser.parse_args()

    if args.limit < 0 or args.delay < 0:
        parser.error("--limit과 --delay는 음수일 수 없습니다.")

    source = read_csv(INPUT)
    if not source:
        raise ValueError(f"입력 파일이 없거나 비었습니다: {INPUT}")

    if len({key(row) for row in source}) != len(source):
        raise ValueError("입력에 중복된 매핑 키가 있습니다.")

    previous = read_csv(OUTPUT)
    results = {key(row): row for row in previous}

    pending = [
        row for row in source
        if key(row) not in results
        or results[key(row)]["status"] != "success"
    ]

    # 특정 키워드만 검증
    if args.terms:
        selected = set(args.terms)
        pending = [
            row for row in pending
            if row["normalized_term"] in selected
        ]

    if args.limit:
        pending = pending[:args.limit]

    print(f"전체 매핑: {len(source)}")
    print(f"이번 실행 대상: {len(pending)}")

    if not pending:
        return

    client = llm.get_client()

    for index, row in enumerate(pending, 1):
        print(
            f"[{index}/{len(pending)}] "
            f"{row['normalized_term']} → {row['qid']}"
        )

        try:
            prediction = llm.validate_mapping(
                row, client, args.model
            )

            result = {
                **row,
                **prediction,
                "status": "success",
                "error": "",
            }

            print(
                f"  {prediction['decision']} "
                f"({prediction['confidence']})"
            )

        except Exception as exc:
            result = {
                **row,
                "decision": "",
                "confidence": "",
                "reason": "",
                "keyword_meaning": "",
                "qid_meaning": "",
                "needs_content_context": "",
                "model": args.model,
                "prompt_version": llm.PROMPT_VERSION,
                "status": "failed",
                "error": repr(exc),
            }
            print(f"  FAILED: {exc}")

        results[key(row)] = result

        # 매 호출 후 저장
        save_csv(
            OUTPUT,
            [
                results[key(item)]
                for item in source
                if key(item) in results
            ],
        )

        if index < len(pending):
            time.sleep(args.delay)

    counts = Counter(
        row["decision"]
        for row in results.values()
        if row["status"] == "success"
    )

    print("\n자동 검증 결과:", dict(counts))
    print("저장:", OUTPUT)


if __name__ == "__main__":
    main()
