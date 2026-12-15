
#!/usr/bin/env python3
"""Classify all cached keyword-QID candidates for review.

Read-only analysis of existing CSVs.
No LLM calls, database writes, or mapping approvals.
"""

import argparse
import csv
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / "exploration_v3/staging/entity"

FIELDS = [
    "staging_id", "qid", "normalized_term",
    "label_ko", "label_en",
    "description_ko", "description_en",
    "p31_types", "match_evidence", "risk_flag",
    "candidate_status", "candidate_count",
    "qid_term_count", "qid_multi_term_count",
    "review_priority", "review_group",
    "review_signals", "signal_count",
    "has_description", "has_p31",
    "mapping_review", "review_notes",
]


def read_csv(path):
    if not path.is_file():
        raise FileNotFoundError(path)
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        return list(reader), set(reader.fieldnames or [])


def write_csv(path, rows, fields):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    with temp.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(
            f, fieldnames=fields, extrasaction="ignore"
        )
        writer.writeheader()
        writer.writerows(rows)
    temp.replace(path)


def split_pipe(value):
    return {
        part.strip()
        for part in (value or "").split("|")
        if part.strip()
    }


def classify(row, status, qid_terms, qid_multi_terms):
    sid = row["staging_id"]
    qid = row["qid"]
    methods = split_pipe(row.get("match_evidence"))
    risks = split_pipe(row.get("risk_flag"))

    count = int(status["candidate_count"])
    if count < 1:
        raise ValueError(f"후보 수 오류: {sid}")

    description = bool(
        row.get("description_ko", "").strip()
        or row.get("description_en", "").strip()
    )
    p31 = bool(row.get("p31_types", "").strip())

    signals = set()

    if count > 1:
        signals.add("MULTI_QID")
    if "SHORT_KO" in risks:
        signals.add("SHORT_KO")
    if "ALIAS_KO" in methods or "ALIAS_EN" in methods:
        signals.add("ALIAS_MATCH")
    if not ({"LABEL_KO", "LABEL_EN"} & methods):
        signals.add("ALIAS_OR_NONLABEL_MATCH")
    if not description:
        signals.add("NO_DESCRIPTION")
    if not p31:
        signals.add("NO_P31")
    if len(qid_terms[qid]) > 1:
        signals.add("SHARED_QID")
    if qid_multi_terms[qid]:
        signals.add("QID_HAS_MULTI_CANDIDATE_TERM")

    # 원본에 추가 위험 플래그가 있으면 보존한다.
    for risk in risks - {"SHORT_KO"}:
        signals.add(f"SOURCE_RISK:{risk}")

    # 우선순위는 검토 순서이며 정답 확률이 아니다.
    high = {
        "MULTI_QID", "SHORT_KO"
    }
    medium = {
        "ALIAS_MATCH",
        "ALIAS_OR_NONLABEL_MATCH",
        "NO_DESCRIPTION",
        "NO_P31",
        "SHARED_QID",
        "QID_HAS_MULTI_CANDIDATE_TERM",
    }

    if signals & high or any(
        s.startswith("SOURCE_RISK:") for s in signals
    ):
        priority = "HIGH"
    elif signals & medium:
        priority = "MEDIUM"
    else:
        priority = "LOW"

    if "MULTI_QID" in signals:
        group = "AMBIGUOUS_QID"
    elif "SHORT_KO" in signals:
        group = "SHORT_TERM"
    elif "SHARED_QID" in signals:
        group = "SHARED_CONCEPT"
    elif "NO_LABEL_MATCH" in signals:
        group = "ALIAS_ONLY"
    elif not description or not p31:
        group = "INCOMPLETE_METADATA"
    else:
        group = "STANDARD_REVIEW"

    return {
        **row,
        "candidate_status": status["status"],
        "candidate_count": count,
        "qid_term_count": len(qid_terms[qid]),
        "qid_multi_term_count": len(qid_multi_terms[qid]),
        "review_priority": priority,
        "review_group": group,
        "review_signals": "|".join(sorted(signals)),
        "signal_count": len(signals),
        "has_description": int(description),
        "has_p31": int(p31),
        "mapping_review": "",
        "review_notes": "",
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--status",
        type=Path,
        default=BASE / "02_keyword_match_status.csv",
    )
    parser.add_argument(
        "--candidates",
        type=Path,
        default=BASE / "03_wikidata_candidates.csv",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=BASE / "30_mapping_candidate_classification.csv",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=BASE / "31_mapping_classification_report.json",
    )
    args = parser.parse_args()

    if args.output.resolve() in {
        args.status.resolve(), args.candidates.resolve()
    }:
        parser.error("출력이 원본 CSV를 덮어쓸 수 없습니다.")

    statuses, status_fields = read_csv(args.status)
    candidates, candidate_fields = read_csv(args.candidates)

    required_status = {
        "staging_id", "normalized_term",
        "status", "candidate_count"
    }
    required_candidate = {
        "staging_id", "qid", "normalized_term",
        "match_evidence", "risk_flag",
        "label_ko", "label_en",
        "description_ko", "description_en",
        "p31_types"
    }

    if not required_status <= status_fields:
        raise ValueError(
            f"상태 CSV 누락 컬럼: {required_status - status_fields}"
        )
    if not required_candidate <= candidate_fields:
        raise ValueError(
            f"후보 CSV 누락 컬럼: "
            f"{required_candidate - candidate_fields}"
        )

    status_map = {}
    for row in statuses:
        sid = row["staging_id"]
        if sid in status_map:
            raise ValueError(f"중복 staging_id: {sid}")
        status_map[sid] = row

    candidate_keys = set()
    term_qids = defaultdict(set)
    qid_terms = defaultdict(set)

    for row in candidates:
        sid, qid = row["staging_id"], row["qid"]
        key = (sid, qid)

        if not sid or not qid:
            raise ValueError(f"빈 후보 키: {key}")
        if key in candidate_keys:
            raise ValueError(f"중복 후보: {key}")
        if sid not in status_map:
            raise ValueError(f"상태 정보 없음: {sid}")
        if row["normalized_term"] != (
            status_map[sid]["normalized_term"]
        ):
            raise ValueError(f"키워드 불일치: {sid}")

        candidate_keys.add(key)
        term_qids[sid].add(qid)
        qid_terms[qid].add(sid)

    for sid, status in status_map.items():
        actual = len(term_qids[sid])
        expected = int(status["candidate_count"])
        if actual != expected:
            raise ValueError(
                f"{sid}: 후보 수 불일치 "
                f"(status={expected}, actual={actual})"
            )
        correct_status = (
            "NONE" if actual == 0
            else "CANDIDATE_UNIQUE" if actual == 1
            else "CANDIDATE_MULTI"
        )
        if status["status"] != correct_status:
            raise ValueError(
                f"{sid}: 상태 불일치 "
                f"({status['status']} != {correct_status})"
            )

    qid_multi_terms = defaultdict(set)
    for row in candidates:
        sid, qid = row["staging_id"], row["qid"]
        if len(term_qids[sid]) > 1:
            qid_multi_terms[qid].add(sid)

    results = [
        classify(
            row, status_map[row["staging_id"]],
            qid_terms, qid_multi_terms
        )
        for row in candidates
    ]

    priority_order = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
    results.sort(key=lambda r: (
        priority_order[r["review_priority"]],
        -int(r["signal_count"]),
        r["normalized_term"],
        r["qid"],
        r["staging_id"],
    ))

    priorities = Counter(
        r["review_priority"] for r in results
    )
    groups = Counter(r["review_group"] for r in results)
    signals = Counter(
        signal
        for r in results
        for signal in split_pipe(r["review_signals"])
    )

    none_count = sum(
        r["status"] == "NONE" for r in statuses
    )

    report = {
        "interpretation": (
            "기존 캐시의 키워드-QID 후보에 대한 "
            "규칙 기반 검토 우선순위. "
            "검증된 매핑이나 자동 승인 결과가 아님."
        ),
        "total_terms": len(statuses),
        "terms_without_candidate": none_count,
        "terms_with_candidate": len(term_qids),
        "candidate_pairs": len(results),
        "distinct_qids": len(qid_terms),
        "priority_counts": dict(priorities),
        "group_counts": dict(groups),
        "signal_counts": dict(signals),
        "classification_status": "UNVERIFIED",
        "database_writes": False,
        "llm_calls": 0,
        "created_at": datetime.now(
            timezone.utc
        ).isoformat(),
    }

    write_csv(args.output, results, FIELDS)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print("=== 전체 QID 후보 1차 분류 ===")
    print("전체 키워드:", len(statuses))
    print("후보 없는 키워드:", none_count)
    print("후보 쌍:", len(results))
    print("고유 QID:", len(qid_terms))
    print("\n우선순위:")
    for priority in ("HIGH", "MEDIUM", "LOW"):
        print(f"  {priority}: {priorities[priority]}")
    print("\n검토 그룹:")
    for group, count in groups.most_common():
        print(f"  {group}: {count}")
    print("\nCSV:", args.output)
    print("보고서:", args.report)


if __name__ == "__main__":
    main()
