import os
import json

from pathlib import Path
from collections import Counter

BASE_DIR = Path(__file__).resolve().parent
RESULT_DIR = BASE_DIR / "results"

INPUT_FILES = [
    RESULT_DIR / "yes24_books_full.jsonl",
    RESULT_DIR / "yes24_books_extended.jsonl",
    RESULT_DIR / "yes24_books_expansion.jsonl",
]

OUTPUT = RESULT_DIR / "yes24_books_merged.jsonl"


def main():

    books = {}
    stats = Counter()

    # 1. 기존 및 추가 수집 파일 불러오기
    for path in INPUT_FILES:

        print(f"\n[LOAD] {path.name}")

        file_count = 0
        new_count = 0
        duplicate_count = 0

        with path.open(encoding="utf-8") as f:

            for line in f:

                if not line.strip():
                    continue

                book = json.loads(line)
                isbn = book["isbn13"]

                file_count += 1

                # 신규 ISBN
                if isbn not in books:

                    books[isbn] = book
                    new_count += 1

                # 기존 ISBN
                else:

                    duplicate_count += 1
                    stats["duplicate_isbn"] += 1

                    existing = books[isbn]

                    # 카테고리 합집합
                    existing.setdefault("categories", {}).update(
                        book.get("categories") or {}
                    )

                    # 기존 목차가 없으면 보완
                    if (
                        not existing.get("table_of_contents")
                        and book.get("table_of_contents")
                    ):
                        existing["table_of_contents"] = (
                            book["table_of_contents"]
                        )
                        stats["toc_updated"] += 1

                    # 상품 ID 누락 보완
                    if (
                        not existing.get("yes24_product_id")
                        and book.get("yes24_product_id")
                    ):
                        existing["yes24_product_id"] = (
                            book["yes24_product_id"]
                        )

        stats["input_rows"] += file_count

        print(f"전체 ISBN: {file_count:,}")
        print(f"신규 ISBN: {new_count:,}")
        print(f"중복 ISBN: {duplicate_count:,}")
        print(f"누적 ISBN: {len(books):,}")

    # 2. 병합 데이터 저장 (Atomic Write)
    temp = OUTPUT.with_suffix(".jsonl.tmp")

    with temp.open("w", encoding="utf-8") as f:

        for book in books.values():

            f.write(
                json.dumps(book, ensure_ascii=False) + "\n"
            )

        f.flush()
        os.fsync(f.fileno())

    os.replace(temp, OUTPUT)

    # 3. 통계 집계
    toc_count = sum(
        bool(str(book.get("table_of_contents") or "").strip())
        for book in books.values()
    )

    category_counts = Counter()
    parent_counts = Counter()
    category_names = {}

    for book in books.values():

        categories = book.get("categories") or {}

        for category_id, category_name in categories.items():

            category_counts[category_id] += 1
            category_names[category_id] = category_name

        # 동일 대분류 내부에서는 ISBN 한 번만 집계
        parents = {
            category_id[:9]
            for category_id in categories
        }

        parent_counts.update(parents)

    # 4. 최종 결과 출력
    print("\n" + "=" * 60)
    print("YES24 전체 ISBN 병합 결과")
    print("=" * 60)

    print(f"병합 전 전체 행: {stats['input_rows']:,}")
    print(f"중복 제거: {stats['duplicate_isbn']:,}")
    print(f"최종 고유 ISBN: {len(books):,}")
    print(f"목차 확보: {toc_count:,}")
    print(f"목차 추가 보완: {stats['toc_updated']:,}")
    print(f"목차 미확보: {len(books) - toc_count:,}")

    if books:
        print(f"목차 확보율: {toc_count / len(books):.1%}")

    print(f"하위 카테고리: {len(category_counts):,}")
    print(f"대분류: {len(parent_counts):,}")

    print("\n[대분류별 고유 ISBN]")

    for category_id, count in parent_counts.most_common():
        print(f"{category_id}: {count:,}")

    print("\n[하위 카테고리별 고유 ISBN]")

    for category_id, count in category_counts.most_common():
        print(
            f"{category_id} | "
            f"{category_names[category_id]}: {count:,}"
        )

    print(f"\n저장 완료: {OUTPUT}")


if __name__ == "__main__":
    main()