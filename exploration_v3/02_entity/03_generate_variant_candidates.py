
import csv
import json
import re
from collections import defaultdict
from itertools import combinations
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STAGING = ROOT / "staging" / "entity"

SOURCE = STAGING / "02_normalized_keywords.csv"
CANDIDATES_OUT = STAGING / "03_variant_candidates.csv"
ANOMALIES_OUT = STAGING / "03_malformed_keywords.csv"
REPORT_OUT = STAGING / "03_variant_report.json"


def load_terms():
    with SOURCE.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)

        required = {"term", "comparison_key"}
        if not required.issubset(reader.fieldnames or []):
            raise ValueError("필수 컬럼이 없습니다.")

        rows = list(reader)

    if any(not row["term"] or not row["comparison_key"] for row in rows):
        raise ValueError("빈 키워드 또는 비교 키가 있습니다.")

    return rows


def add_candidate(candidates, a, b, evidence):
    if a == b:
        return

    term_a, term_b = sorted((a, b))
    key = (term_a, term_b, evidence)
    candidates.add(key)


def find_spacing_candidates(rows, candidates):
    groups = defaultdict(list)

    for row in rows:
        groups[row["comparison_key"]].append(row["term"])

    for terms in groups.values():
        if len(terms) < 2:
            continue

        for a, b in combinations(sorted(set(terms)), 2):
            add_candidate(candidates, a, b, "SPACING_ONLY")


def find_parenthetical_candidates(rows, candidates):
    known_terms = {row["term"] for row in rows}

    pattern = re.compile(r"^(.+?)\s*\(([^()]+)\)$")

    for row in rows:
        term = row["term"]
        match = pattern.match(term)

        if not match:
            continue

        main = match.group(1).strip()
        alias = match.group(2).strip()

        for candidate in (main, alias):
            if candidate in known_terms:
                add_candidate(
                    candidates,
                    term,
                    candidate,
                    "PAREN_ALIAS"
                )


def find_malformed_repeats(rows):
    anomalies = []

    # 예: 5.185.18민주화운동
    pattern = re.compile(r"(5\.18|518){2,}")

    for row in rows:
        term = row["term"]

        if pattern.search(term):
            anomalies.append({
                "term": term,
                "reason": "MALFORMED_REPEAT"
            })

    return anomalies


def save_csv(path, fieldnames, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def main():
    rows = load_terms()
    candidates = set()

    find_spacing_candidates(rows, candidates)
    find_parenthetical_candidates(rows, candidates)

    anomalies = find_malformed_repeats(rows)

    candidate_rows = [
        {
            "term_a": a,
            "term_b": b,
            "evidence": evidence,
            "status": "CANDIDATE"
        }
        for a, b, evidence in sorted(candidates)
    ]

    save_csv(
        CANDIDATES_OUT,
        ["term_a", "term_b", "evidence", "status"],
        candidate_rows
    )

    save_csv(
        ANOMALIES_OUT,
        ["term", "reason"],
        anomalies
    )

    evidence_counts = defaultdict(int)
    for row in candidate_rows:
        evidence_counts[row["evidence"]] += 1

    report = {
        "input_terms": len(rows),
        "total_candidates": len(candidate_rows),
        "evidence_counts": dict(sorted(evidence_counts.items())),
        "malformed_count": len(anomalies)
    }

    with REPORT_OUT.open("w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print("=== 03 표기 변형 후보 생성 ===")
    print(f"입력 키워드: {len(rows):,}")
    print(f"후보 쌍: {len(candidate_rows):,}")
    print(f"반복 이상 문자열: {len(anomalies):,}")

    for evidence, count in sorted(evidence_counts.items()):
        print(f"  {evidence}: {count:,}")

    print(f"후보 파일: {CANDIDATES_OUT}")
    print(f"이상 문자열: {ANOMALIES_OUT}")
    print(f"통계 리포트: {REPORT_OUT}")


if __name__ == "__main__":
    main()
