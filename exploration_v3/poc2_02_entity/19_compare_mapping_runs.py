
#!/usr/bin/env python3
"""Compare per-work QID mapping verdicts across LLM runs."""

import argparse
import csv
import json
from collections import Counter
from pathlib import Path


FIELDS = [
    "staging_id",
    "qid",
    "normalized_term",
    "content_id",
    "old_run_id",
    "new_run_id",
    "old_prompt_version",
    "new_prompt_version",
    "old_verdict",
    "new_verdict",
    "changed",
    "transition",
    "old_quote",
    "new_quote",
    "old_reason",
    "new_reason",
    "old_inferred_meaning",
    "new_inferred_meaning",
    "comparison_status",
]


def read_csv(path):
    with path.open(
        encoding="utf-8-sig", newline=""
    ) as f:
        return list(csv.DictReader(f))


def parse_works(row):
    works = json.loads(
        row.get("work_evidence_json") or "[]"
    )

    if not isinstance(works, list):
        raise ValueError("work_evidence_json is not a list")

    result = {}

    for work in works:
        if not isinstance(work, dict):
            raise ValueError("Invalid work evidence")

        content_id = str(work.get("content_id", "")).strip()

        if not content_id:
            raise ValueError("Missing content_id")

        if content_id in result:
            raise ValueError(
                f"Duplicate content_id: {content_id}"
            )

        result[content_id] = work

    return result


def index_runs(rows):
    result = {}

    for row in rows:
        key = (
            str(row["staging_id"]).strip(),
            str(row["qid"]).strip(),
        )

        if key in result:
            raise ValueError(
                f"Duplicate candidate in one run: {key}"
            )

        result[key] = row

    return result


def compare(old_rows, new_rows):
    old_index = index_runs(old_rows)
    new_index = index_runs(new_rows)

    results = []

    for key in sorted(
        old_index.keys() & new_index.keys()
    ):
        old = old_index[key]
        new = new_index[key]

        old_works = parse_works(old)
        new_works = parse_works(new)

        same_sample = (
            set(old_works) == set(new_works)
        )

        for content_id in sorted(
            set(old_works) | set(new_works)
        ):
            a = old_works.get(content_id)
            b = new_works.get(content_id)

            if a is None:
                status = "NEW_WORK"
            elif b is None:
                status = "REMOVED_WORK"
            elif not same_sample:
                status = "SAMPLE_CHANGED"
            else:
                status = "COMPARABLE"

            old_verdict = (
                a.get("verdict", "") if a else ""
            )
            new_verdict = (
                b.get("verdict", "") if b else ""
            )

            changed = (
                old_verdict != new_verdict
                if a is not None and b is not None
                else ""
            )

            results.append({
                "staging_id": key[0],
                "qid": key[1],
                "normalized_term": new.get(
                    "normalized_term", ""
                ),
                "content_id": content_id,
                "old_run_id": old.get("run_id", ""),
                "new_run_id": new.get("run_id", ""),
                "old_prompt_version": old.get(
                    "prompt_version", ""
                ),
                "new_prompt_version": new.get(
                    "prompt_version", ""
                ),
                "old_verdict": old_verdict,
                "new_verdict": new_verdict,
                "changed": changed,
                "transition": (
                    f"{old_verdict} -> {new_verdict}"
                    if a is not None and b is not None
                    else ""
                ),
                "old_quote": (
                    a.get("evidence_quote", "") if a else ""
                ),
                "new_quote": (
                    b.get("evidence_quote", "") if b else ""
                ),
                "old_reason": (
                    a.get("reason", "") if a else ""
                ),
                "new_reason": (
                    b.get("reason", "") if b else ""
                ),
                "old_inferred_meaning": (
                    a.get("inferred_meaning", "") if a else ""
                ),
                "new_inferred_meaning": (
                    b.get("inferred_meaning", "") if b else ""
                ),
                "comparison_status": status,
            })

    return results


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--old", required=True, type=Path
    )
    parser.add_argument(
        "--new", required=True, type=Path
    )
    parser.add_argument(
        "--output", required=True, type=Path
    )

    args = parser.parse_args()

    old_rows = read_csv(args.old)
    new_rows = read_csv(args.new)

    results = compare(old_rows, new_rows)

    args.output.parent.mkdir(
        parents=True, exist_ok=True
    )

    with args.output.open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        writer = csv.DictWriter(
            f, fieldnames=FIELDS
        )
        writer.writeheader()
        writer.writerows(results)

    comparable = [
        row for row in results
        if row["comparison_status"] == "COMPARABLE"
    ]

    transitions = Counter(
        row["transition"]
        for row in comparable
        if row["changed"]
    )

    print(f"\n출력: {args.output}")
    print(f"전체 작품 행: {len(results)}")
    print(f"비교 가능: {len(comparable)}")
    print(
        "판정 변경:",
        sum(transitions.values())
    )

    print("\n변경 유형:")
    for transition, count in transitions.most_common():
        print(f"  {transition}: {count}")

    noncomparable = Counter(
        row["comparison_status"]
        for row in results
        if row["comparison_status"] != "COMPARABLE"
    )

    if noncomparable:
        print("\n비교 제한:")
        for status, count in noncomparable.items():
            print(f"  {status}: {count}")

    print(
        "\n주의: 작품 ID가 같아도 입력 문맥이 "
        "동일한지는 별도 확인해야 합니다."
    )


if __name__ == "__main__":
    main()
