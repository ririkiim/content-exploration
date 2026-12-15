
#!/usr/bin/env python3
"""03-1. 일반 키워드 층화 표본 추출.

기본 입력:
    02_normalized_keywords.csv

출력:
    03_1_sample_keywords.csv
    03_1_excluded_keywords.csv
    03_1_sample_report.json

기존 파일은 수정하지 않는다.
"""

import argparse
import csv
import json
import random
import re
import unicodedata
from collections import Counter
from pathlib import Path


SCRIPT_DIR = Path(__file__).resolve().parents[1]

DEFAULT_INPUT = SCRIPT_DIR / "staging" / "entity" / "02_normalized_keywords.csv"
DEFAULT_OUTPUT = SCRIPT_DIR / "staging" / "entity" / "03_1_sample_keywords.csv"
DEFAULT_FREQUENCY_FILE = (
    SCRIPT_DIR / "content_keyword_export.csv"
)

TARGETS = {
    "KOREAN": 180,
    "ENGLISH": 90,
    "MIXED_OTHER": 30,
}


def normalize(term):
    return unicodedata.normalize("NFKC", term).strip()


def classify_exclusion(term):
    """제외 이유를 반환. 포함 대상이면 None."""
    s = normalize(term)
    compact = re.sub(r"\s+", "", s)
    lower = compact.casefold()

    if not compact:
        return "EMPTY"

    if not any(ch.isalpha() for ch in compact):
        return "NO_LETTERS"

    # 역사적 사건 이름은 숫자가 포함되어도 유지한다.
    event_words = (
        "사건", "운동", "혁명", "전쟁", "전투",
        "항쟁", "봉기", "학살", "사태", "참사",
        "독립운동", "민주화",
    )

    if any(word in compact for word in event_words):
        return None

    # 연도, 연대, 세기
    if re.fullmatch(r"\d{3,4}년(?:대)?", lower):
        return "TEMPORAL"

    if re.fullmatch(r"\d{4}s", lower):
        return "TEMPORAL"

    if re.fullmatch(r"\d+(?:st|nd|rd|th) century", lower):
        return "TEMPORAL"

    if re.fullmatch(r"\d+세기", lower):
        return "TEMPORAL"

    # 추가한 한국사 시대 표현 검사
    if re.fullmatch(
        r"(?:고려|조선|삼국|통일신라|일제강점|근현대|현대|선사|원시)시대",
        lower,
    ):
        return "TEMPORAL"

    # 기간, 나이, 시각
    if re.fullmatch(
        r"\d+(일|주|개월|달|시간|분|초|세|살|시|주기)",
        lower,
    ):
        return "QUANTITY_OR_TIME"

    # 숫자·기호만으로 이루어진 표현
    if not any(ch.isalpha() for ch in compact):
        return "NUMERIC_SYMBOL"

    # 숫자와 단위만으로 구성된 일반 수량 표현
    if re.fullmatch(
        r"\d+(?:원|만원|억원|명|개|번|억|만|천|백|십|퍼센트|%)",
        lower,
    ):
        return "QUANTITY"

    return None


def classify_language(term):
    has_ko = bool(re.search(r"[가-힣]", term))
    has_en = bool(re.search(r"[a-zA-Z]", term))

    if has_ko and not has_en:
        return "KOREAN"

    if has_en and not has_ko:
        return "ENGLISH"

    return "MIXED_OTHER"


def load_terms(path):
    if not path.exists():
        raise FileNotFoundError(f"입력 파일 없음: {path}")

    with path.open(
        "r", encoding="utf-8-sig", newline=""
    ) as f:
        reader = csv.DictReader(f)

        if "term" not in (reader.fieldnames or []):
            raise ValueError("입력 CSV에 term 열이 필요합니다.")

        terms = {
            row["term"].strip()
            for row in reader
            if row.get("term", "").strip()
        }

    return sorted(terms)


def load_frequencies(path):
    if path is None:
        return {}

    from collections import defaultdict

    contents_by_term = defaultdict(set)

    with path.open(
        "r", encoding="utf-8-sig", newline=""
    ) as f:
        reader = csv.DictReader(f)

        required = {
            "keyword_normalized",
            "content_id",
            "source_name",
        }

        missing = required - set(reader.fieldnames or [])

        if missing:
            raise ValueError(
                f"필수 컬럼 누락: {sorted(missing)}"
            )

        for row in reader:
            term = row["keyword_normalized"].strip()
            content_id = row["content_id"].strip()
            source = row["source_name"].strip()

            if not term or not content_id or not source:
                continue

            # 서로 다른 출처에서 ID가 겹칠 수 있으므로
            # (source_name, content_id) 조합으로 구분
            contents_by_term[term].add(
                (source, content_id)
            )

    return {
        term: len(contents)
        for term, contents in contents_by_term.items()
    }


def frequency_band(count):
    """실험용 빈도 구간. 실제 분포를 보고 조정 가능."""
    if count <= 2:
        return "LOW"
    if count <= 10:
        return "MID"
    return "HIGH"


def allocate_targets(capacities, target):
    """각 그룹의 보유량을 넘지 않도록 목표 수를 배분."""
    allocation = {key: 0 for key in capacities}

    keys = list(capacities)
    remaining = min(target, sum(capacities.values()))

    while remaining > 0:
        available = [
            key for key in keys
            if allocation[key] < capacities[key]
        ]

        if not available:
            break

        for key in available:
            if remaining == 0:
                break

            allocation[key] += 1
            remaining -= 1

    return allocation


def sample_group(rows, target, rng, use_frequency):
    if not use_frequency:
        return rng.sample(rows, min(target, len(rows)))

    by_band = {
        "LOW": [],
        "MID": [],
        "HIGH": [],
    }

    for row in rows:
        by_band[row["frequency_band"]].append(row)

    capacities = {
        band: len(items)
        for band, items in by_band.items()
    }

    allocation = allocate_targets(capacities, target)

    selected = []

    for band, n in allocation.items():
        selected.extend(rng.sample(by_band[band], n))

    return selected


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--input", type=Path, default=DEFAULT_INPUT
    )
    parser.add_argument(
        "--output", type=Path, default=DEFAULT_OUTPUT
    )
    parser.add_argument(
        "--frequency-file",
        type=Path,
        default=DEFAULT_FREQUENCY_FILE,
    )
    parser.add_argument(
        "--seed", type=int, default=42
    )

    args = parser.parse_args()

    rng = random.Random(args.seed)
    terms = load_terms(args.input)

    frequencies = load_frequencies(args.frequency_file)
    use_frequency = args.frequency_file is not None

    eligible = []
    excluded = []

    for term in terms:
        reason = classify_exclusion(term)

        if reason is not None:
            excluded.append({
                "term": term,
                "reason": reason,
            })
            continue

        language = classify_language(term)
        count = frequencies.get(term)

        eligible.append({
            "term": term,
            "language_group": language,
            "content_count": count if count is not None else "",
            "frequency_band": (
                frequency_band(count)
                if count is not None
                else "UNKNOWN"
            ),
        })

    if use_frequency:
        missing = [
            row["term"] for row in eligible
            if row["content_count"] == ""
        ]
        if missing:
            raise ValueError(
                f"빈도 누락 {len(missing)}개. "
                f"예시: {missing[:5]}"
            )

    selected = []
    shortages = {}

    for group, target in TARGETS.items():
        pool = [
            row for row in eligible
            if row["language_group"] == group
        ]

        chosen = sample_group(
            pool, target, rng, use_frequency
        )
        selected.extend(chosen)

        shortages[group] = target - len(chosen)

    selected.sort(
        key=lambda row: (
            row["language_group"], row["term"]
        )
    )

    args.output.parent.mkdir(
        parents=True, exist_ok=True
    )

    with args.output.open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "term",
                "language_group",
                "content_count",
                "frequency_band",
            ],
        )
        writer.writeheader()
        writer.writerows(selected)

    excluded_path = args.output.with_name(
        "03_1_excluded_keywords.csv"
    )

    with excluded_path.open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        writer = csv.DictWriter(
            f, fieldnames=["term", "reason"]
        )
        writer.writeheader()
        writer.writerows(excluded)

    report = {
        "input_terms": len(terms),
        "eligible_terms": len(eligible),
        "excluded_terms": len(excluded),
        "sample_size": len(selected),
        "seed": args.seed,
        "frequency_stratified": use_frequency,
        "sample_language_counts": dict(
            Counter(
                row["language_group"]
                for row in selected
            )
        ),
        "sample_frequency_counts": dict(
            Counter(
                row["frequency_band"]
                for row in selected
            )
        ),
        "exclusion_reasons": dict(
            Counter(
                row["reason"]
                for row in excluded
            )
        ),
        "shortages": shortages,
    }

    report_path = args.output.with_name(
        "03_1_sample_report.json"
    )

    with report_path.open(
        "w", encoding="utf-8"
    ) as f:
        json.dump(
            report, f,
            ensure_ascii=False, indent=2
        )

    print("\n=== 일반 키워드 표본 추출 ===")
    print(f"전체: {len(terms):,}")
    print(f"제외: {len(excluded):,}")
    print(f"추출 가능: {len(eligible):,}")
    print(f"선택: {len(selected):,}")

    print("\n[언어별 추출]")
    for group, count in report[
        "sample_language_counts"
    ].items():
        print(f"  {group}: {count}")

    print("\n[제외 사유]")
    for reason, count in report[
        "exclusion_reasons"
    ].items():
        print(f"  {reason}: {count}")

    if any(shortages.values()):
        print("\n주의: 일부 그룹의 후보가 부족합니다.")
        print(shortages)

    print(f"\n표본: {args.output}")
    print(f"제외 목록: {excluded_path}")
    print(f"보고서: {report_path}")


if __name__ == "__main__":
    main()
