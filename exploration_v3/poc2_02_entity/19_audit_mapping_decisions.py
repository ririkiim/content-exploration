
#!/usr/bin/env python3
"""Audit keyword-to-Wikidata mapping decisions.

Read-only audit: never modifies source CSVs or database tables.
"""

import argparse
import csv
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / "exploration_v3" / "staging" / "entity"

DEFAULT_DECISIONS = BASE / "18_mapping_decisions.csv"
DEFAULT_EVIDENCE = BASE / "28_mapping_context_llm.csv"
DEFAULT_OUTPUT = BASE / "19_mapping_audit.csv"

CURRENT_PROMPT = "context_mapping_v1_2"

VERDICTS = {
    "DIRECT_SUPPORT": "direct_count",
    "CONTEXTUAL_SUPPORT": "contextual_count",
    "CONTRADICTS": "contradicts_count",
    "INSUFFICIENT": "insufficient_count",
}

OUTPUT_FIELDS = [
    "staging_id",
    "qid",
    "normalized_term",
    "decision",
    "audit_status",
    "audit_codes",
    "direct_count",
    "contextual_count",
    "contradicts_count",
    "insufficient_count",
    "direct_rate",
    "insufficient_rate",
    "llm_assessment",
    "prompt_version",
    "history_versions",
    "history_counts",
    "evidence_review_count",
    "related_sense_count",
    "mixed_meaning_count",
    "audit_notes",
    "audited_at",
]


def read_csv(path):
    if not path.exists():
        raise FileNotFoundError(f"파일 없음: {path}")

    with path.open(
        "r", encoding="utf-8-sig", newline=""
    ) as f:
        return list(csv.DictReader(f))


def write_csv(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")

    with temp.open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        writer = csv.DictWriter(
            f, fieldnames=OUTPUT_FIELDS,
            extrasaction="ignore",
        )
        writer.writeheader()
        writer.writerows(rows)

    temp.replace(path)


def key_of(row):
    return (
        str(row.get("staging_id", "")).strip(),
        str(row.get("qid", "")).strip(),
    )


def counts_of(row):
    return {
        name: int(row.get(name, 0))
        for name in VERDICTS.values()
    }


def evidence_items(row):
    raw = row.get("work_evidence_json") or "[]"
    result = json.loads(raw)

    if not isinstance(result, list):
        raise ValueError(
            "work_evidence_json must be a list"
        )

    return result


def add_flag(flags, code, note=None, severity="REVIEW"):
    current = flags.get(code)

    if current is None or (
        current["severity"] == "REVIEW"
        and severity == "BLOCK"
    ):
        flags[code] = {
            "severity": severity,
            "note": note or code,
        }


def build_index(rows):
    index = defaultdict(list)

    for row in rows:
        index[key_of(row)].append(row)

    return index


def audit_one(decision, evidence, history_rows):
    flags = {}

    key = key_of(decision)
    decision_type = decision.get("decision", "")
    current_counts = counts_of(decision)

    d = current_counts["direct_count"]
    c = current_counts["contextual_count"]
    x = current_counts["contradicts_count"]
    i = current_counts["insufficient_count"]

    total = d + c + x + i
    decidable = d + c + x

    direct_rate = d / decidable if decidable else 0
    insufficient_rate = i / total if total else 0

    related_sense_count = 0
    mixed_meaning_count = 0
    evidence_review_count = 0

    if evidence is None:
        add_flag(
            flags,
            "MISSING_EVIDENCE",
            "28번 근거 결과가 없습니다.",
            "BLOCK",
        )
        items = []
    else:
        if evidence.get("error"):
            add_flag(
                flags,
                "LLM_ERROR",
                "28번 결과에 LLM 오류가 있습니다.",
                "BLOCK",
            )

        if (
            decision.get("run_id")
            != evidence.get("run_id")
        ):
            add_flag(
                flags,
                "RUN_ID_MISMATCH",
                "18번과 28번 실행 ID가 다릅니다.",
                "BLOCK",
            )

        if (
            decision.get("prompt_version")
            != evidence.get("prompt_version")
        ):
            add_flag(
                flags,
                "PROMPT_VERSION_MISMATCH",
                "18번과 28번 프롬프트 버전이 다릅니다.",
                "BLOCK",
            )

        try:
            evidence_counts = counts_of(evidence)

            if evidence_counts != current_counts:
                add_flag(
                    flags,
                    "COUNT_MISMATCH",
                    "18번과 28번 집계가 다릅니다.",
                    "BLOCK",
                )

            items = evidence_items(evidence)

        except (ValueError, TypeError, KeyError) as exc:
            add_flag(
                flags,
                "INVALID_EVIDENCE",
                f"근거 파싱 오류: {exc}",
                "BLOCK",
            )
            items = []

        if items:
            actual = Counter(
                str(item.get("verdict", ""))
                for item in items
                if isinstance(item, dict)
            )

            for verdict, count_field in VERDICTS.items():
                if actual[verdict] != current_counts[count_field]:
                    add_flag(
                        flags,
                        "WORK_COUNT_MISMATCH",
                        "작품별 verdict와 집계가 다릅니다.",
                        "BLOCK",
                    )
                    break

            if len(items) != total:
                add_flag(
                    flags,
                    "WORK_TOTAL_MISMATCH",
                    "작품별 근거 개수와 총합이 다릅니다.",
                    "BLOCK",
                )

            seen_content_ids = set()

            for item in items:
                if not isinstance(item, dict):
                    add_flag(
                        flags,
                        "INVALID_WORK",
                        "작품 근거 항목 형식 오류",
                        "BLOCK",
                    )
                    continue

                content_id = str(
                    item.get("content_id", "")
                )

                if content_id in seen_content_ids:
                    add_flag(
                        flags,
                        "DUPLICATE_WORK",
                        "동일 작품이 중복 집계되었습니다.",
                        "BLOCK",
                    )
                seen_content_ids.add(content_id)

                verdict = item.get("verdict")
                quote = str(
                    item.get("evidence_quote") or ""
                ).strip()

                codes = item.get("reason_codes") or []

                if not isinstance(codes, list):
                    codes = []
                    add_flag(
                        flags,
                        "INVALID_REASON_CODES",
                        "작품별 이유 코드 형식 오류",
                        "BLOCK",
                    )

                if (
                    verdict in {
                        "DIRECT_SUPPORT",
                        "CONTEXTUAL_SUPPORT",
                        "CONTRADICTS",
                    }
                    and not quote
                ):
                    evidence_review_count += 1
                    add_flag(
                        flags,
                        "MISSING_QUOTE",
                        "판단 가능한 작품의 근거 인용이 비어 있습니다.",
                        "BLOCK",
                    )

                if any(
                    code in codes
                    for code in (
                        "QUOTE_NOT_IN_INPUT",
                        "MISSING_WORK",
                        "INVALID_VERDICT",
                    )
                ):
                    evidence_review_count += 1
                    add_flag(
                        flags,
                        "VALIDATION_WARNING",
                        "16번 검증에서 경고가 발생했습니다.",
                        "BLOCK",
                    )

                if (
                    verdict in {
                        "DIRECT_SUPPORT",
                        "CONTEXTUAL_SUPPORT",
                    }
                    and item.get("keyword_in_quote") is False
                ):
                    evidence_review_count += 1

                if "RELATED_SENSE" in codes:
                    related_sense_count += 1

                if "MULTIPLE_SENSES" in codes:
                    mixed_meaning_count += 1

    # Decision-level checks
    if decision_type == "APPROVE":
        if x > 0:
            add_flag(
                flags,
                "APPROVE_WITH_CONFLICT",
                "APPROVE인데 충돌 작품이 있습니다.",
                "BLOCK",
            )

        if d == 0:
            add_flag(
                flags,
                "APPROVE_WITHOUT_DIRECT",
                "APPROVE인데 직접 지지가 없습니다.",
                "BLOCK",
            )

        if insufficient_rate > 0.4:
            add_flag(
                flags,
                "APPROVE_HIGH_INSUFFICIENT",
                "APPROVE인데 근거 부족률이 높습니다.",
                "BLOCK",
            )

        if direct_rate < 0.6:
            add_flag(
                flags,
                "APPROVE_LOW_DIRECT_RATE",
                "APPROVE인데 직접 지지율이 낮습니다.",
                "BLOCK",
            )

        if d < 3 or decidable < 5:
            add_flag(
                flags,
                "APPROVE_LOW_SAMPLE",
                "APPROVE 최소 표본 기준 미달",
                "BLOCK",
            )

    elif decision_type == "REJECT":
        if d > 0 or c > 0:
            add_flag(
                flags,
                "REJECT_WITH_SUPPORT",
                "REJECT인데 지지 작품이 있습니다.",
                "BLOCK",
            )

        if x < 5 or decidable < 5:
            add_flag(
                flags,
                "REJECT_LOW_SAMPLE",
                "REJECT 최소 충돌 표본 기준 미달",
                "BLOCK",
            )

    elif decision_type != "HOLD":
        add_flag(
            flags,
            "UNKNOWN_DECISION",
            "알 수 없는 판정입니다.",
            "BLOCK",
        )

    # Overall LLM assessment is advisory, not authoritative.
    assessment = decision.get("llm_assessment", "")

    if (
        assessment == "DIRECT_MATCH"
        and (d == 0 or d < c or insufficient_rate > 0.5)
    ):
        add_flag(
            flags,
            "ASSESSMENT_COUNT_TENSION",
            "DIRECT_MATCH 요약과 작품별 지지 분포에 차이가 있습니다.",
        )

    if (
        assessment == "MISMATCH"
        and (d > 0 or c > 0)
    ):
        add_flag(
            flags,
            "ASSESSMENT_COUNT_TENSION",
            "MISMATCH 요약인데 지지 작품이 존재합니다.",
        )

    if d > 0 and x > 0:
        add_flag(
            flags,
            "MIXED_EVIDENCE",
            "직접 지지와 충돌이 혼재합니다.",
        )

    if d == 0 and c > 0:
        add_flag(
            flags,
            "CONTEXTUAL_ONLY",
            "문맥 지지만 존재해 관련 개념 여부를 검토해야 합니다.",
        )

    if insufficient_rate > 0.4:
        add_flag(
            flags,
            "HIGH_INSUFFICIENT",
            "근거 부족률이 40%를 초과합니다.",
        )

    if (
        decision.get("prompt_version")
        != CURRENT_PROMPT
    ):
        add_flag(
            flags,
            "LEGACY_PROMPT",
            "현재 프롬프트가 아닌 결과입니다.",
            "BLOCK" if decision_type == "APPROVE"
            else "REVIEW",
        )

    if evidence_review_count:
        add_flag(
            flags,
            "QUOTE_REVIEW",
            f"인용 또는 대체 표현 확인 대상 {evidence_review_count}건",
        )

    if related_sense_count:
        add_flag(
            flags,
            "RELATED_SENSE",
            "관련 개념 표시가 존재합니다.",
        )

    if mixed_meaning_count:
        add_flag(
            flags,
            "MULTIPLE_SENSES",
            "작품 내 다중 의미 표시가 존재합니다.",
        )

    # Historical comparison: descriptive, not automatic rejection.
    history_versions = []
    history_counts = []

    for old in history_rows:
        old_version = old.get("prompt_version", "")

        history_versions.append(old_version)

        try:
            old_counts = counts_of(old)
        except (ValueError, TypeError):
            add_flag(
                flags,
                "INVALID_HISTORY",
                "과거 결과 집계값 오류",
            )
            continue

        history_counts.append({
            "prompt_version": old_version,
            **old_counts,
        })

        if old_counts != current_counts:
            add_flag(
                flags,
                "HISTORY_VERDICT_SHIFT",
                "프롬프트 또는 실행별 작품 판정 집계가 달라졌습니다.",
            )

        if (
            old_counts["direct_count"] != d
            and abs(old_counts["direct_count"] - d) >= 3
        ):
            add_flag(
                flags,
                "LARGE_DIRECT_SHIFT",
                "직접 지지 개수가 3개 이상 달라졌습니다.",
            )

    if any(
        flag["severity"] == "BLOCK"
        for flag in flags.values()
    ):
        status = "BLOCK"
    elif flags:
        status = "REVIEW"
    else:
        status = "PASS"

    return {
        "staging_id": key[0],
        "qid": key[1],
        "normalized_term": decision.get(
            "normalized_term", ""
        ),
        "decision": decision_type,
        "audit_status": status,
        "audit_codes": json.dumps(
            sorted(flags), ensure_ascii=False
        ),
        "direct_count": d,
        "contextual_count": c,
        "contradicts_count": x,
        "insufficient_count": i,
        "direct_rate": round(direct_rate, 4),
        "insufficient_rate": round(
            insufficient_rate, 4
        ),
        "llm_assessment": assessment,
        "prompt_version": decision.get(
            "prompt_version", ""
        ),
        "history_versions": json.dumps(
            history_versions, ensure_ascii=False
        ),
        "history_counts": json.dumps(
            history_counts, ensure_ascii=False
        ),
        "evidence_review_count": evidence_review_count,
        "related_sense_count": related_sense_count,
        "mixed_meaning_count": mixed_meaning_count,
        "audit_notes": json.dumps(
            [v["note"] for v in flags.values()],
            ensure_ascii=False,
        ),
        "audited_at": datetime.now(
            timezone.utc
        ).isoformat(),
    }


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--decisions",
        type=Path,
        default=DEFAULT_DECISIONS,
    )
    parser.add_argument(
        "--evidence",
        type=Path,
        default=DEFAULT_EVIDENCE,
    )
    parser.add_argument(
        "--history",
        type=Path,
        action="append",
        default=[],
        help="과거 28번 결과 CSV, 여러 번 지정 가능",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
    )

    args = parser.parse_args()

    decisions = read_csv(args.decisions)
    evidence_index = build_index(
        read_csv(args.evidence)
    )

    history_index = defaultdict(list)

    for path in args.history:
        for row in read_csv(path):
            history_index[key_of(row)].append(row)

    output_rows = []

    for decision in decisions:
        key = key_of(decision)

        matching = evidence_index.get(key, [])

        if len(matching) > 1:
            # Ambiguous run: do not select arbitrarily.
            result = audit_one(
                decision, None,
                history_index.get(key, []),
            )

            codes = json.loads(result["audit_codes"])
            codes.append("DUPLICATE_EVIDENCE_RUN")

            result["audit_codes"] = json.dumps(
                sorted(set(codes)),
                ensure_ascii=False,
            )
            result["audit_status"] = "BLOCK"

        else:
            result = audit_one(
                decision,
                matching[0] if matching else None,
                history_index.get(key, []),
            )

        output_rows.append(result)

    write_csv(args.output, output_rows)

    counts = Counter(
        row["audit_status"]
        for row in output_rows
    )

    print(f"\n출력: {args.output}")
    print(f"전체 감사: {len(output_rows)}")
    print(f"PASS: {counts['PASS']}")
    print(f"REVIEW: {counts['REVIEW']}")
    print(f"BLOCK: {counts['BLOCK']}")

    print("\n후보별 감사:")
    for row in output_rows:
        print(
            f"{row['normalized_term']} "
            f"→ {row['qid']} "
            f"[{row['decision']}] "
            f"AUDIT={row['audit_status']} "
            f"{row['audit_codes']}"
        )


if __name__ == "__main__":
    main()
