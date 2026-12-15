
import csv
import json
from collections import Counter
from pathlib import Path

# 1. 경로 설정

ROOT = Path(__file__).resolve().parents[1]

SOURCE = ROOT / "content_keyword_export.csv"

OUTPUT_DIR = ROOT / "exploration_v3/staging/entity"
REPORT_DIR = OUTPUT_DIR / "reports"

OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
REPORT_DIR.mkdir(parents=True, exist_ok=True)

OUTPUT = OUTPUT_DIR / "01_keywords.csv"
REPORT = REPORT_DIR / "01_keyword_collection_report.json"


# 2. 전체 키워드 읽기
def collect_keywords():
    with SOURCE.open(
        "r", encoding="utf-8-sig", newline=""
    ) as f:
        reader = csv.DictReader(f)

        if not reader.fieldnames:
            raise ValueError("입력 CSV에 헤더가 없습니다.")

        required = {
            "keyword_id",
            "content_id",
            "source_name",
            "keyword_name",
            "keyword_normalized",
        }

        if not required.issubset(reader.fieldnames):
            raise ValueError(
                f"필수 컬럼 누락: {required - set(reader.fieldnames)}"
            )

        rows = list(reader)

    return rows, reader.fieldnames


# 3. 수집 결과 검증
def inspect_keywords(rows):
    ids = [r["keyword_id"].strip() for r in rows]
    terms = [r["keyword_normalized"] for r in rows]

    id_counts = Counter(ids)

    duplicate_ids = {
        key: count
        for key, count in id_counts.items()
        if count > 1
    }

    report = {
        "total_rows": len(rows),
        "unique_staging_ids": len(set(ids)),
        "unique_terms": len(set(terms)),
        "empty_ids": sum(not x for x in ids),
        "empty_terms": sum(not x.strip() for x in terms),
        "duplicate_id_count": len(duplicate_ids),
        "duplicate_ids_sample": dict(
            list(duplicate_ids.items())[:20]
        ),
    }

    return report


# 4. 원본 컬럼 그대로 저장
def save_keywords(rows, columns):
    with OUTPUT.open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


# 5. 실행
def main():
    rows, columns = collect_keywords()
    # 02번에서 사용할 고유 키워드 목록 저장
    output_path = (
        Path(__file__).resolve().parents[1]
        / "staging/entity/01_keywords.csv"
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)

    unique_terms = sorted({
        row["keyword_normalized"].strip()
        for row in rows
        if row["keyword_normalized"].strip()
    })

    with output_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["keyword_normalized"])

        for term in unique_terms:
            writer.writerow([term])

    print(f"고유 키워드 CSV 저장: {output_path}")
    print(f"저장된 키워드: {len(unique_terms):,}개")

    report = inspect_keywords(rows)

    # 입력 자체가 비정상이면 출력하지 않음
    if report["empty_ids"] or report["duplicate_id_count"]:
        raise ValueError(
            "staging_id 누락 또는 중복이 발견되었습니다. "
            f"보고 내용: {report}"
        )

    save_keywords(rows, columns)

    with REPORT.open("w", encoding="utf-8") as f:
        json.dump(
            report, f, ensure_ascii=False, indent=2
        )

    print("=== 키워드 전체 수집 ===")
    print("전체 행:", report["total_rows"])
    print("고유 ID:", report["unique_staging_ids"])
    print("고유 문자열:", report["unique_terms"])
    print("빈 키워드:", report["empty_terms"])
    print("중복 ID:", report["duplicate_id_count"])
    print()
    print("CSV:", OUTPUT)
    print("보고서:", REPORT)


if __name__ == "__main__":
    main()
