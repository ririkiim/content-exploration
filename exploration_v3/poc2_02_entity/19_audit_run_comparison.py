
#!/usr/bin/env python3
"""Audit per-work verdict changes between LLM runs."""

import argparse
import csv
import json
import re
from collections import Counter, defaultdict
from pathlib import Path


FIELDS = [
    "staging_id",
    "qid",
    "normalized_term",
    "content_id",
    "old_verdict",
    "new_verdict",
    "transition",
    "comparison_status",
    "audit_codes",
    "audit_status",
    "old_quote",
    "new_quote",
    "old_reason",
    "new_reason",
]

SUMMARY_FIELDS = [
    "staging_id",
    "qid",
    "normalized_term",
    "total_works",
    "comparable_works",
    "changed_works",
    "change_rate",
    "old_reason_conflicts",
    "new_reason_conflicts",
    "sample_changed",
    "audit_status",
    "audit_codes",
]

DIRECT_CLAIMS = re.compile(
    r"(직접\s*(?:지칭|명시|뜻|나타|일치)|"
    r"직업(?:이|을|명)?\s*직접|"
    r"(?:QID|개념)(?:와|과|에)\s*(?:정확히\s*)?일치|"
    r"의미로\s*명시)",
)

NEGATION = re.compile(
    r"(않|아니|없|부족|불명확|확인되지|"
    r"일치하지|직접적이지)",
)


def read_csv(path):
    with path.open(
        encoding="utf-8-sig", newline=""
    ) as f:
        return list(csv.DictReader(f))


def write_csv(path, rows, fields):
    path.parent.mkdir(parents=True, exist_ok=True)

    with path.open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        writer = csv.DictWriter(
            f, fieldnames=fields,
            extrasaction="ignore",
        )
        writer.writeheader()
        writer.writerows(rows)


def reason_conflict_candidate(verdict, reason):
    """Heuristic only. Never automatically changes a verdict."""
    if verdict != "INSUFFICIENT":
        return False

    reason = str(reason or "").strip()

    if not reason:
        return False

    # Conservative: negated explanations require human interpretation.
    if NEGATION.search(reason):
        return False

    return bool(DIRECT_CLAIMS.search(reason))


def audit_rows(rows):
    details = []
    grouped = defaultdict(list)

    for row in rows:
        key = (
            row["staging_id"],
            row["qid"],
        )

        codes = []
        status = row.get("comparison_status", "")

        old_verdict = row.get("old_verdict", "")
        new_verdict = row.get("new_verdict", "")

        if status != "COMPARABLE":
            codes.append("SAMPLE_NOT_COMPARABLE")

        if status == "COMPARABLE":
            if old_verdict != new_verdict:
                codes.append("VERDICT_CHANGED")

            if reason_conflict_candidate(
                old_verdict,
                row.get("old_reason", ""),
            ):
                codes.append("OLD_REASON_CONFLICT_CANDIDATE")

            if reason_conflict_candidate(
                new_verdict,
                row.get("new_reason", ""),
            ):
                codes.append("NEW_REASON_CONFLICT_CANDIDATE")

        audit_status = (
            "REVIEW" if codes else "PASS"
        )

        result = {
            **row,
            "audit_codes": json.dumps(
                codes, ensure_ascii=False
            ),
            "audit_status": audit_status,
        }

        details.append(result)
        grouped[key].append(result)

    summaries = []

    for key, items in grouped.items():
        comparable = [
            r for r in items
            if r["comparison_status"] == "COMPARABLE"
        ]

        changed = sum(
            r["old_verdict"] != r["new_verdict"]
            for r in comparable
        )

        old_conflicts = sum(
            "OLD_REASON_CONFLICT_CANDIDATE"
            in json.loads(r["audit_codes"])
            for r in comparable
        )

        new_conflicts = sum(
            "NEW_REASON_CONFLICT_CANDIDATE"
            in json.loads(r["audit_codes"])
            for r in comparable
        )

        sample_changed = len(items) - len(comparable)

        codes = sorted({
            code
            for r in items
            for code in json.loads(r["audit_codes"])
        })

        summaries.append({
            "staging_id": key[0],
            "qid": key[1],
            "normalized_term": items[0].get(
                "normalized_term", ""
            ),
            "total_works": len(items),
            "comparable_works": len(comparable),
            "changed_works": changed,
            "change_rate": round(
                changed / len(comparable), 4
            ) if comparable else 0,
            "old_reason_conflicts": old_conflicts,
            "new_reason_conflicts": new_conflicts,
            "sample_changed": sample_changed,
            "audit_status": (
                "REVIEW" if codes else "PASS"
            ),
            "audit_codes": json.dumps(
                codes, ensure_ascii=False
            ),
        })

    return details, summaries


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--input", required=True, type=Path
    )
    parser.add_argument(
        "--output", required=True, type=Path
    )
    parser.add_argument(
        "--summary", required=True, type=Path
    )

    args = parser.parse_args()

    rows = read_csv(args.input)

    details, summaries = audit_rows(rows)

    write_csv(
        args.output, details, FIELDS
    )
    write_csv(
        args.summary, summaries, SUMMARY_FIELDS
    )

    print(f"\n상세 감사: {args.output}")
    print(f"후보별 요약: {args.summary}")

    for row in summaries:
        print(
            f"\n{row['normalized_term']} → {row['qid']}"
        )
        print(
            f"비교 가능: {row['comparable_works']}"
        )
        print(
            f"판정 변경: {row['changed_works']}"
        )
        print(
            f"변경률: {row['change_rate']:.1%}"
        )
        print(
            "이전 설명 모순 의심:",
            row["old_reason_conflicts"],
        )
        print(
            "현재 설명 모순 의심:",
            row["new_reason_conflicts"],
        )
        print(
            f"감사 상태: {row['audit_status']}"
        )


if __name__ == "__main__":
    main()
