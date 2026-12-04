import os
import re
import json

from pathlib import Path
from collections import Counter

BASE_DIR = Path(__file__).resolve().parent
RESULT_DIR = BASE_DIR / "results"

YES24_FILE = RESULT_DIR / "yes24_books_merged.jsonl"
DETAIL_FILE = RESULT_DIR / "data4library_book_details.jsonl"
KEYWORD_FILE = RESULT_DIR / "data4library_book_keywords.jsonl"

OUTPUT = RESULT_DIR / "book_catalogue_v1.jsonl"


def normalize_isbn(value):
    isbn = re.sub(r"[\s-]", "", str(value or ""))

    if not re.fullmatch(r"[0-9]{13}", isbn):
        return None

    checksum = sum(
        int(digit) * (1 if i % 2 == 0 else 3)
        for i, digit in enumerate(isbn[:12])
    )

    if (10 - checksum % 10) % 10 != int(isbn[-1]):
        return None

    return isbn


def load_by_isbn(path):
    rows = {}
    stats = Counter()

    with path.open(encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue

            row = json.loads(line)
            isbn = normalize_isbn(row.get("isbn13"))

            stats["total"] += 1

            if not isbn:
                stats["invalid_isbn"] += 1
                continue

            existing = rows.get(isbn)

            if existing is not None:
                stats["duplicate"] += 1

                # 재수집 실패로 기존 성공 데이터를
                # 덮어쓰지 않도록 보호
                if (
                    existing.get("status") == "found"
                    and row.get("status") != "found"
                ):
                    continue

            rows[isbn] = row

    print(f"\n[LOAD] {path.name}")
    print(f"고유 ISBN: {len(rows):,}")
    print(dict(stats))

    return rows


def clean_toc(text):
    text = str(text or "")
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</?[^>]+>", "", text)
    text = text.replace("\r\n", "\n")

    return text.strip()


def parse_year(value):
    match = re.match(r"^\s*(\d{4})", str(value or ""))

    if not match:
        return None

    return int(match.group(1))


def build_record(isbn, yes24, detail_row, keyword_row):

    book = (
        detail_row.get("book") or {}
        if detail_row.get("status") == "found"
        else {}
    )

    # 다른 ISBN의 상세 정보가 잘못 연결되는지 검사
    if book.get("isbn13"):
        if normalize_isbn(book["isbn13"]) != isbn:
            raise ValueError(f"상세 정보 ISBN 불일치: {isbn}")

    keywords = (
        keyword_row.get("keywords") or []
        if keyword_row.get("status") == "found"
        else []
    )

    title = str(book.get("bookname") or "").strip()
    authors = str(book.get("authors") or "").strip()

    return {
        "isbn13": isbn,
        "yes24_product_id": yes24.get("yes24_product_id"),

        "title": title or None,
        "authors_raw": authors or None,
        "publisher": book.get("publisher"),

        "pub_year": parse_year(
            book.get("publication_year")
            or book.get("publication_date")
        ),

        "publication_date": book.get("publication_date"),
        "volume": book.get("vol"),
        "addition_symbol": book.get("addition_symbol"),

        "description": book.get("description"),
        "table_of_contents": clean_toc(
            yes24.get("table_of_contents")
        ),

        "categories": yes24.get("categories") or {},
        "kdc_code": book.get("class_no"),
        "kdc_name": book.get("class_nm"),

        "image_url": book.get("bookImageURL"),
        "keywords": keywords,
        "keyword_count": len(keywords),

        "detail_status": detail_row.get(
            "status", "not_collected"
        ),
        "keyword_status": keyword_row.get(
            "status", "not_collected"
        ),

        # 제목이 확보돼야 작품 생성 가능
        "catalogue_ready": bool(title),

        # 자동 판본 통합의 최소 조건
        "matching_ready": bool(title and authors),
    }


def main():

    yes24 = load_by_isbn(YES24_FILE)
    details = load_by_isbn(DETAIL_FILE)
    keywords = load_by_isbn(KEYWORD_FILE)

    stats = Counter()

    temp = OUTPUT.with_suffix(".jsonl.tmp")

    with temp.open("w", encoding="utf-8") as f:

        for isbn, yes24_row in yes24.items():

            record = build_record(
                isbn,
                yes24_row,
                details.get(isbn, {}),
                keywords.get(isbn, {}),
            )

            stats["total"] += 1

            for field in [
                "title",
                "authors_raw",
                "description",
                "table_of_contents",
                "keywords",
                "volume",
                "kdc_code",
                "image_url",
                "catalogue_ready",
                "matching_ready",
            ]:
                if record[field]:
                    stats[field] += 1

            stats[
                f"detail:{record['detail_status']}"
            ] += 1

            stats[
                f"keyword:{record['keyword_status']}"
            ] += 1

            stats["keyword_occurrences"] += (
                record["keyword_count"]
            )

            f.write(
                json.dumps(
                    record,
                    ensure_ascii=False,
                ) + "\n"
            )

        f.flush()
        os.fsync(f.fileno())

    os.replace(temp, OUTPUT)

    print("\n" + "=" * 60)
    print("도서 데이터 통합 결과")
    print("=" * 60)

    for key, value in stats.items():
        print(f"{key:<30} {value:>10,}")

    print(f"\n저장 완료: {OUTPUT}")


if __name__ == "__main__":
    main()