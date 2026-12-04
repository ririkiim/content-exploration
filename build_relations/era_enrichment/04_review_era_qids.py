"""H04-1. 시대 QID 검토 후보 축소.

- 기존 Wikidata 수집 결과 활용
- 명칭 및 P31 유형 검토
- 시간정보 보유 여부 확인
- 자동 확정 및 DB 변경 없음
"""

import csv
import json
import re

from pathlib import Path
from collections import defaultdict, Counter


ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data/enrichment/era_enrichment"

REVIEW = OUT / "03_era_qid_review.csv"
SUMMARY = OUT / "03_era_group_summary.csv"


# P31 유형명을 이용한 1차 후보 선별.
# 실제 승인 시에는 검증된 유형 QID를 사용한다.

TYPE_PATTERN = re.compile(
    r"historical country|historical state|"
    r"former country|former state|"
    r"sovereign state|"
    r"historical kingdom|"
    r"kingdom|dynasty|empire|"
    r"historical period|historical era|"
    r"time period|historical event|"
    r"war|military conflict|"
    r"massacre|invasion|"
    r"archaeological period|"
    r"economic crisis|"
    r"역사적 국가|옛 국가|"
    r"왕국|왕조|제국|"
    r"역사적 시대|역사 시대|"
    r"시대|시기|"
    r"전쟁|군사 분쟁|"
    r"역사적 사건|학살",
    re.I,
)

TIME_PROPERTIES = [
    "P580", "P582",
    "P571", "P576",
    "P585",
]


def read_csv(path):

    with path.open(
        encoding="utf-8-sig",
        newline="",
    ) as f:

        return list(csv.DictReader(f))


def save_csv(path, rows, fields):

    if path.exists():
        raise FileExistsError(path)

    with path.open(
        "w",
        encoding="utf-8-sig",
        newline="",
    ) as f:

        writer = csv.DictWriter(
            f, fieldnames=fields
        )

        writer.writeheader()
        writer.writerows(rows)


def load_time_values(row):

    values = {}

    for pid in TIME_PROPERTIES:

        values[pid] = json.loads(
            row.get(pid) or "[]"
        )

    return values


def classify_candidate(row):

    exact_name = (
        row["label_validation"]
        == "EXACT_NAME_MATCH"
    )

    type_hint = bool(
        TYPE_PATTERN.search(
            row["p31_labels"]
        )
    )

    times = load_time_values(row)

    has_start = bool(
        times["P580"] or times["P571"]
    )

    has_end = bool(
        times["P582"] or times["P576"]
    )

    has_point = bool(times["P585"])

    has_complete_range = (
        has_start and has_end
    )

    usable_time_hint = (
        has_complete_range
        or (
            row["era_kind"] == "EVENT"
            and has_point
        )
    )

    if row["entity_status"] != "COLLECTED":

        priority = 5

    elif (
        exact_name
        and type_hint
        and usable_time_hint
    ):

        priority = 1

    elif exact_name and type_hint:

        priority = 2

    elif exact_name:

        priority = 3

    elif type_hint:

        priority = 4

    else:

        priority = 5

    return {
        **row,
        "type_hint": type_hint,
        "has_start": has_start,
        "has_end": has_end,
        "has_point": has_point,
        "usable_time_hint": usable_time_hint,
        "review_priority": priority,
    }


def main():

    rows = read_csv(REVIEW)
    groups = read_csv(SUMMARY)

    classified = [
        classify_candidate(row)
        for row in rows
    ]

    by_group = defaultdict(list)

    for row in classified:

        by_group[
            row["era_code"]
        ].append(row)

    shortlist = []
    decisions = []

    for group in groups:

        code = group["era_code"]

        candidates = sorted(
            by_group.get(code, []),
            key=lambda r: (
                r["review_priority"],
                r["qid"],
            ),
        )

        strong = [
            r for r in candidates
            if r["review_priority"] == 1
        ]

        if len(strong) == 1:

            status = "LIKELY_SINGLE"

            proposed_qid = strong[0]["qid"]

        elif len(strong) > 1:

            status = "MULTIPLE_STRONG"

            proposed_qid = ""

        elif not candidates:

            status = "SEARCH_REQUIRED"

            proposed_qid = ""

        else:

            status = "REVIEW_REQUIRED"

            proposed_qid = ""

        # 유력 후보를 표시할 뿐,
        # 사람이 승인하기 전까지 확정하지 않는다.

        decisions.append({
            "era_code": code,
            "search_query": group["search_query"],
            "candidate_count": len(candidates),
            "strong_candidate_count": len(strong),
            "proposed_qid": proposed_qid,
            "selected_qid": "",
            "review_status": status,
            "review_note": "",
        })

        # 명칭 또는 유형이 일치하는 후보 보존
        relevant = [
            row for row in candidates
            if row["review_priority"] <= 4
        ]

        # 관련 후보가 전혀 없으면
        # 기존 후보 전체를 검토 대상으로 유지

        shortlist.extend(
            relevant or candidates
        )

    type_counts = Counter()

    for row in classified:

        for value in row["p31_labels"].split("|"):

            value = value.strip()

            if value:

                type_counts[value] += 1

    type_rows = [
        {
            "p31_type": name,
            "candidate_count": count,
            "allowed": "",
            "review_note": "",
        }
        for name, count
        in type_counts.most_common()
    ]

    outputs = [

        (
            "04_era_qid_shortlist.csv",
            shortlist,
            list(classified[0]),
        ),

        (
            "04_era_qid_decisions.csv",
            decisions,
            list(decisions[0]),
        ),

        (
            "04_p31_type_inventory.csv",
            type_rows,
            [
                "p31_type",
                "candidate_count",
                "allowed",
                "review_note",
            ],
        ),
    ]

    report_path = OUT / "04_review_report.json"

    if report_path.exists() or any(
        (OUT / name).exists()
        for name, _, _ in outputs
    ):

        raise FileExistsError(
            "기존 H04 검토 결과 존재"
        )

    for name, data, fields in outputs:

        save_csv(
            OUT / name,
            data,
            fields,
        )

    report = {
        "total_candidate_rows": len(rows),
        "shortlist_rows": len(shortlist),
        "total_groups": len(groups),
        "unique_p31_types": len(type_rows),
        "review_status": dict(Counter(
            r["review_status"]
            for r in decisions
        )),
        "approved_qids": 0,
    }

    report_path.write_text(
        json.dumps(
            report,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    print("\n=== QID 검토 결과 ===")

    print(json.dumps(
        report,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n=== 대표 시대별 후보 ===")

    for row in decisions:

        print(
            row["era_code"],
            "|", row["review_status"],
            "|", row["proposed_qid"],
            "| 전체:", row["candidate_count"],
            "| 유력:", row["strong_candidate_count"],
        )

    print("\nAPI 호출 없음 / DB 변경 없음")


if __name__ == "__main__":
    main()