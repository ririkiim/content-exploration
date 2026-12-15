import csv
import re
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STAGING = ROOT / "staging" / "entity"

SOURCE = STAGING / "01_keywords.csv"
OUTPUT = STAGING / "02_normalized_keywords.csv"


def normalize_term(term: str) -> str:
    # 유니코드 표기 통일
    term = unicodedata.normalize("NFKC", term)

    # 앞뒤 공백 제거 및 소문자화
    term = term.strip().casefold()

    # 공백 제거
    term = re.sub(r"\s+", "", term)

    return term


def main():
    with SOURCE.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)

        if not reader.fieldnames:
            raise ValueError("CSV 헤더가 없습니다.")

        if "normalized_term" in reader.fieldnames:
            term_column = "normalized_term"
        elif "keyword_normalized" in reader.fieldnames:
            term_column = "keyword_normalized"
        else:
            raise ValueError(
                f"키워드 컬럼을 찾을 수 없습니다: {reader.fieldnames}"
            )

        terms = sorted({
            row[term_column].strip()
            for row in reader
            if row[term_column] and row[term_column].strip()
        })

    rows = [
        {
            "term": term,
            "comparison_key": normalize_term(term),
        }
        for term in terms
    ]

    OUTPUT.parent.mkdir(parents=True, exist_ok=True)

    with OUTPUT.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(
            f, fieldnames=["term", "comparison_key"]
        )
        writer.writeheader()
        writer.writerows(rows)

    unique_keys = len({row["comparison_key"] for row in rows})

    print("=== 키워드 정규화 ===")
    print(f"입력 고유 문자열: {len(rows):,}")
    print(f"정규화 후 고유 비교 키: {unique_keys:,}")
    print(f"표기 중복 감소: {len(rows) - unique_keys:,}")
    print(f"출력: {OUTPUT}")


if __name__ == "__main__":
    main()