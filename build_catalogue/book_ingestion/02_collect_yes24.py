import os
import csv
import json
import time
import fcntl
import argparse
import requests

from pathlib import Path
from collections import Counter
from dotenv import load_dotenv, find_dotenv

load_dotenv(find_dotenv())

BASE_DIR = Path(__file__).resolve().parent
RESULT_DIR = BASE_DIR / "results"
RESULT_DIR.mkdir(exist_ok=True)

URL = "https://apis.yes24.com/v1/category/bestsellerSteady"

HEADERS = {
    "X-Api-Key": os.environ["YES24_API_KEY"]
}

TEST_CATEGORIES = {
    "001001046001": "한국소설",
    "001001010005": "한국사/한국문화",
}

TARGET_PREFIXES = (
    "001001046",  # 소설/시/희곡
    "001001010",  # 역사
)

EXTENDED_PREFIXES = (
    "001001001",  # 가정 살림
    "001001002",  # 자연과학
    "001001003",  # IT 모바일
    "001001005",  # 청소년
    "001001007",  # 예술
    "001001008",  # 만화/라이트노벨
    "001001009",  # 여행
    "001001011",  # 건강 취미
    "001001016",  # 어린이
    "001001019",  # 인문
    "001001020",  # 인물
    "001001021",  # 종교
    "001001022",  # 사회 정치
    "001001025",  # 경제 경영
    "001001026",  # 자기계발
    "001001047",  # 에세이
)

EXCLUDED_CATEGORIES = {
    "001001003029",
    "001001003030",
    "001001005003",
    "001001005013",
    "001001008019",
    "001001009008",
    "001001011018",
    "001001011019",
    "001001011023",
    "001001016002",
    "001001016012",
    "001001016020",
    "001001016021",
    "001001025006",
    "001001025012",
}


def normalize_isbn(value):
    isbn = str(value or "").replace("-", "").strip()

    if len(isbn) != 13 or not isbn.isdigit():
        return None

    total = sum(
        int(digit) * (1 if i % 2 == 0 else 3)
        for i, digit in enumerate(isbn[:12])
    )

    if (10 - total % 10) % 10 != int(isbn[-1]):
        return None

    return isbn


def load_categories(expand=False):
    path = RESULT_DIR / "yes24_categories.csv"

    with path.open(encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))

    prefixes = (
        EXTENDED_PREFIXES
        if expand
        else TARGET_PREFIXES
    )

    return {
        row["category_id"]: row["category_name"]
        for row in rows
        if len(row["category_id"]) == 12
        and row["category_id"].startswith(prefixes)
        and row["category_id"] not in EXCLUDED_CATEGORIES
    }

def fetch_page(category_id, page, page_size):
    response = requests.get(
        URL,
        headers=HEADERS,
        params={
            "categoryId": category_id,
            "page": page,
            "pageSize": page_size,
            "detail": "Y",
        },
        timeout=30,
    )

    response.raise_for_status()
    payload = response.json()

    if payload.get("success") is not True:
        raise RuntimeError(payload.get("message"))

    return payload.get("data") or {}

def save_checkpoint(data, path):
    temp = path.with_suffix(path.suffix + ".tmp")

    with temp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())

    os.replace(temp, path)

def main():
    parser = argparse.ArgumentParser()

    parser.add_argument("--all", action="store_true")
    parser.add_argument("--expand", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--pages", type=int, default=2)
    parser.add_argument("--page-size", type=int, default=50)
    parser.add_argument("--delay", type=float, default=0.5)

    args = parser.parse_args()

    if args.expand:
        categories = load_categories(expand=True)
    elif args.all:
        categories = load_categories()
    else:
        categories = TEST_CATEGORIES

    if args.dry_run:
        print(f"수집 대상 카테고리: {len(categories)}개")

        for category_id, category_name in categories.items():
            print(f"{category_id} | {category_name}")

        print(
            f"\n최대 반환 상품 수: "
            f"{len(categories) * args.pages * args.page_size:,}"
        )
        return

    mode = (
        "extended" if args.expand
        else "full" if args.all
        else "test"
    )

    checkpoint_path = RESULT_DIR / (
        f"yes24_checkpoint_{mode}.json"
    )

    lock = checkpoint_path.with_suffix(".lock").open("a")

    try:
        fcntl.flock(
            lock.fileno(),
            fcntl.LOCK_EX | fcntl.LOCK_NB,
        )
    except BlockingIOError:
        raise SystemExit("이미 수집 작업이 실행 중입니다.")

    books = {}
    completed_categories = set()

    if checkpoint_path.exists():
        with checkpoint_path.open(encoding="utf-8") as f:
            checkpoint = json.load(f)

        books = checkpoint["books"]
        completed_categories = set(
            checkpoint["completed_categories"]
        )

        print(f"[RESUME] 기존 ISBN: {len(books):,}개")
        print(
            f"[RESUME] 완료 카테고리: "
            f"{len(completed_categories)}개"
        )

    stats = Counter()
    goods_types = Counter()
    failed_pages = []
    stats = Counter()
    goods_types = Counter()
    failed_pages = []

    for category_id, category_name in categories.items():

        if category_id in completed_categories:
            print(f"[SKIP] {category_name}")
            continue

        category_failed = False

        print(f"\n{'=' * 60}")
        print(f"{category_name} | {category_id}")

        category_seen = set()

        for page in range(1, args.pages + 1):

            try:
                data = fetch_page(
                    category_id,
                    page,
                    args.page_size,
                )

            except Exception as exc:
                category_failed = True
                print(f"[ERROR] page={page}: {exc}")
                failed_pages.append({
                    "category_id": category_id,
                    "page": page,
                    "error": str(exc),
                })
                break

            items = data.get("items") or []
            total_count = data.get("totalCount")

            print(
                f"[PAGE {page}] "
                f"반환={len(items)} | "
                f"전체={total_count}"
            )

            if not items:
                break

            new_count = 0

            for item in items:

                stats["total_items"] += 1

                goods_type = item.get("goodsType")
                goods_types[str(goods_type)] += 1

                isbn = normalize_isbn(
                    item.get("isbn13")
                )

                if not isbn:
                    stats["invalid_isbn"] += 1
                    continue

                if isbn not in category_seen:
                    new_count += 1
                    category_seen.add(isbn)

                detail = item.get("contentDetail") or {}
                toc = detail.get("tableOfContents") or ""

                if isbn not in books:

                    books[isbn] = {
                        "isbn13": isbn,
                        "yes24_product_id": item.get("itemId"),
                        "table_of_contents": toc,
                        "categories": {},
                    }

                else:
                    stats["duplicate_isbn"] += 1

                    if toc and not books[isbn]["table_of_contents"]:
                        books[isbn]["table_of_contents"] = toc

                books[isbn]["categories"][
                    category_id
                ] = category_name

            print(f"카테고리 신규 ISBN: {new_count}")

            if new_count == 0:
                print("신규 ISBN 없음 — 페이지 종료")
                break

            if len(items) < args.page_size:
                break

            time.sleep(args.delay)

        print(f"카테고리 고유 ISBN: {len(category_seen)}")
        if not category_failed:
            completed_categories.add(category_id)

        save_checkpoint(
            {
                "books": books,
                "completed_categories": sorted(
                    completed_categories
                ),
            },
            checkpoint_path,
        )

        print(
            f"[CHECKPOINT] "
            f"완료 {len(completed_categories)}/{len(categories)} | "
            f"누적 ISBN {len(books):,}개"
        )

    if args.expand:
        filename = "yes24_books_extended.jsonl"
    elif args.all:
        filename = "yes24_books_full.jsonl"
    else:
        filename = "yes24_books_test.jsonl"


    output = RESULT_DIR / filename

    with output.open("w", encoding="utf-8") as f:

        for book in books.values():
            f.write(
                json.dumps(book, ensure_ascii=False) + "\n"
            )

    error_path = RESULT_DIR / "yes24_failed_pages.json"

    with error_path.open("w", encoding="utf-8") as f:
        json.dump(
            failed_pages,
            f,
            ensure_ascii=False,
            indent=2,
        )

    toc_count = sum(
        bool(str(book["table_of_contents"]).strip())
        for book in books.values()
    )

    print("\n" + "=" * 60)
    print("YES24 수집 결과")
    print("=" * 60)

    print(f"수집 카테고리: {len(categories)}")
    print(f"전체 반환 상품: {stats['total_items']}")
    print(f"유효 고유 ISBN: {len(books)}")
    print(f"잘못된 ISBN: {stats['invalid_isbn']}")
    print(f"중복 ISBN: {stats['duplicate_isbn']}")
    print(f"목차 확보: {toc_count}")
    print(f"실패 페이지: {len(failed_pages)}")

    if books:
        print(f"목차 확보율: {toc_count / len(books):.1%}")

    print("\n[상품 유형별 집계]")

    for name, count in goods_types.most_common():
        print(f"{name}: {count}")

    print(f"\n저장 완료: {output}")


if __name__ == "__main__":
    main()