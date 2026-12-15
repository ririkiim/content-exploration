
import argparse
import csv
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STAGING = ROOT / "staging" / "entity"

SOURCE = STAGING / "02_normalized_keywords.csv"
REPORT = STAGING / "03_2_keyword_patterns_report.json"
PATTERNS_CSV = STAGING / "03_2_keyword_patterns.csv"

# 분석용 패턴: 아직 검색 제외 규칙이 아님
PATTERNS = {
    "ORIGINAL_WORK": r"원작|based\s+on|adapted\s+from",
    "FORMAT": r"실사화|리메이크|remake|live[\s-]?action",
    "PARENTHESIS": r"\([^()]+\)|（[^（）]+）",
    "TEMPORAL": (
        r"\d{3,4}년(?:대)?"
        r"|\d{1,2}세기"
        r"|\b\d{1,2}(?:st|nd|rd|th)\s+century\b"
    ),
}

LENGTH_BUCKETS = [
    (0, 3, "1-3"),
    (4, 6, "4-6"),
    (7, 9, "7-9"),
    (10, 14, "10-14"),
    (15, float("inf"), "15+"),
]


def load_terms():
    with SOURCE.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if "term" not in (reader.fieldnames or []):
            raise ValueError("입력 CSV에 term 컬럼이 없습니다.")

        return list(dict.fromkeys(
            row["term"].strip()
            for row in reader
            if row.get("term") and row["term"].strip()
        ))


def language_type(term):
    has_ko = bool(re.search(r"[가-힣ㄱ-ㅎㅏ-ㅣ]", term))
    has_en = bool(re.search(r"[A-Za-z]", term))

    if has_ko and has_en:
        return "MIXED"
    if has_ko:
        return "KOREAN"
    if has_en:
        return "ENGLISH"
    return "OTHER"


def length_bucket(length):
    for lower, upper, label in LENGTH_BUCKETS:
        if lower <= length <= upper:
            return label
    return "UNKNOWN"


def analyze(terms, min_frequency):
    languages = Counter()
    lengths = Counter()
    english_words = Counter()
    pattern_terms = defaultdict(list)
    prefixes = Counter()
    suffixes = Counter()

    for term in terms:
        lang = language_type(term)
        languages[lang] += 1

        compact = re.sub(r"\s+", "", term)
        lengths[length_bucket(len(compact))] += 1

        if lang == "ENGLISH":
            words = len(term.split())
            english_words[
                "3+" if words >= 3 else str(words)
            ] += 1

        for name, pattern in PATTERNS.items():
            if re.search(pattern, term, re.IGNORECASE):
                pattern_terms[name].append(term)

        # 공백 제거 후 앞/뒤 2~5글자 빈도
        normalized = compact.casefold()
        for n in range(2, 6):
            if len(normalized) >= n:
                prefixes[normalized[:n]] += 1
                suffixes[normalized[-n:]] += 1

    def top_tokens(counter):
        return [
            {"token": token, "count": count}
            for token, count in counter.most_common()
            if count >= min_frequency
        ][:200]

    report = {
        "total_terms": len(terms),
        "language_counts": dict(languages),
        "length_counts": dict(lengths),
        "english_word_counts": dict(english_words),
        "pattern_counts": {
            name: len(items)
            for name, items in pattern_terms.items()
        },
        "pattern_examples": {
            name: items[:30]
            for name, items in pattern_terms.items()
        },
        "top_prefixes": top_tokens(prefixes),
        "top_suffixes": top_tokens(suffixes),
    }

    return report, pattern_terms


def save_outputs(report, pattern_terms):
    STAGING.mkdir(parents=True, exist_ok=True)

    with REPORT.open("w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    with PATTERNS_CSV.open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        writer = csv.writer(f)
        writer.writerow(["pattern", "term"])

        for pattern, terms in pattern_terms.items():
            for term in terms:
                writer.writerow([pattern, term])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--min-frequency", type=int, default=5)
    args = parser.parse_args()

    if args.min_frequency < 1:
        parser.error("--min-frequency는 1 이상이어야 합니다.")

    terms = load_terms()
    report, pattern_terms = analyze(
        terms, args.min_frequency
    )
    save_outputs(report, pattern_terms)

    print(f"전체 키워드: {report['total_terms']:,}개")

    print("\n=== 언어별 ===")
    for key, count in report["language_counts"].items():
        print(f"{key}: {count:,}")

    print("\n=== 길이별 ===")
    for key, count in report["length_counts"].items():
        print(f"{key}: {count:,}")

    print("\n=== 영어 단어 수 ===")
    for key, count in report["english_word_counts"].items():
        print(f"{key}: {count:,}")

    print("\n=== 패턴별 ===")
    for key, count in report["pattern_counts"].items():
        print(f"{key}: {count:,}")

    print(f"\n보고서: {REPORT}")
    print(f"패턴 키워드 목록: {PATTERNS_CSV}")


if __name__ == "__main__":
    main()
