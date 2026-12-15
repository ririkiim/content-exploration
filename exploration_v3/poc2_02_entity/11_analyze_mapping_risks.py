
import csv
import json
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / "exploration_v3/staging/entity"

INPUT = BASE / "23_mapping_review.csv"
REPORT = BASE / "24_mapping_risk_report.json"
DETAIL = BASE / "25_mapping_risk_details.csv"

METHODS = (
    "LABEL_KO", "ALIAS_KO",
    "LABEL_EN", "ALIAS_EN",
)


def load_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def save_csv(path, rows, columns):
    with path.open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def split_flags(value):
    return {
        part.strip()
        for part in (value or "").split("|")
        if part.strip()
    }


def main():
    rows = load_csv(INPUT)

    if not rows:
        raise ValueError("매핑 검토표가 비어 있습니다.")

    keys = {
        (r["staging_id"], r["qid"])
        for r in rows
    }
    assert len(keys) == len(rows), "매핑 키 중복 발생"

    method_counts = Counter()
    risk_counts = Counter()
    edge_flag_counts = Counter()
    qid_terms = defaultdict(set)

    missing_description = 0
    missing_p31 = 0
    details = []

    for row in rows:
        methods = split_flags(row["match_evidence"])
        risks = split_flags(row["risk_flag"])
        edge_flags = split_flags(row["edge_flags"])

        for method in methods:
            method_counts[method] += 1

        for risk in risks:
            risk_counts[risk] += 1

        for flag in edge_flags:
            edge_flag_counts[flag] += 1

        has_description = bool(
            row["description_ko"].strip()
            or row["description_en"].strip()
        )
        has_p31 = bool(row["p31_types"].strip())

        missing_description += not has_description
        missing_p31 += not has_p31

        qid_terms[row["qid"]].add(row["staging_id"])

        signals = []

        if "ALIAS_KO" in methods:
            signals.append("ALIAS_KO")
        if "ALIAS_EN" in methods:
            signals.append("ALIAS_EN")
        if "SHORT_KO" in risks:
            signals.append("SHORT_KO")
        if not has_description:
            signals.append("NO_DESCRIPTION")
        if not has_p31:
            signals.append("NO_P31")
        if "HUB" in edge_flags:
            signals.append("HUB")
        if "META" in edge_flags:
            signals.append("META")

        details.append({
            **row,
            "has_description": int(has_description),
            "has_p31": int(has_p31),
            "diagnostic_signals": "|".join(signals),
            "signal_count": len(signals),
        })

    multi_qids = {
        qid: len(terms)
        for qid, terms in qid_terms.items()
        if len(terms) > 1
    }

    for row in details:
        row["qid_mapping_count"] = len(
            qid_terms[row["qid"]]
        )

    details.sort(
        key=lambda r: (
            -r["signal_count"],
            -r["qid_mapping_count"],
            r["normalized_term"],
        )
    )

    report = {
        "total_mapping_keys": len(rows),
        "unique_qids": len(qid_terms),
        "match_method_counts": dict(method_counts),
        "risk_flag_counts": dict(risk_counts),
        "edge_flag_counts": dict(edge_flag_counts),
        "missing_description": missing_description,
        "missing_p31": missing_p31,
        "qids_with_multiple_mappings": len(multi_qids),
        "mappings_in_multi_qids": sum(
            multi_qids.values()
        ),
        "top_multi_qids": sorted(
            multi_qids.items(),
            key=lambda item: (-item[1], item[0])
        )[:20],
        "note": (
            "진단 신호는 자동 승인 또는 제외 판정이 아님. "
            "매핑과 관계의 정확도는 별도 검증 필요."
        ),
    }

    REPORT.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    save_csv(DETAIL, details, list(details[0]))

    print("전체 고유 매핑:", len(rows))
    print("고유 QID:", len(qid_terms))
    print("매칭 방식:", dict(method_counts))
    print("위험 플래그:", dict(risk_counts))
    print("간선 플래그:", dict(edge_flag_counts))
    print("설명 누락:", missing_description)
    print("P31 누락:", missing_p31)
    print("복수 키워드 QID:", len(multi_qids))
    print("결과:", REPORT, DETAIL, sep="\n")


if __name__ == "__main__":
    main()
