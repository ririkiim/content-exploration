
import os
import json
import time
import math
import fcntl
import runpy
import argparse
from requests.exceptions import HTTPError

from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
RESULT_DIR = BASE_DIR / "results"

PAGE_DIR = RESULT_DIR / "yes24_expansion_pages"
PAGE_DIR.mkdir(parents=True, exist_ok=True)

EXISTING = RESULT_DIR / "yes24_books_merged.jsonl"
OUTPUT = RESULT_DIR / "yes24_books_expansion.jsonl"

PAGE_SIZE = 50
MAX_PAGES = 20

# 기존 수집 코드 재사용
base = runpy.run_path(
    str(BASE_DIR / "02_collect_yes24.py")
)

fetch_page = base["fetch_page"]
normalize_isbn = base["normalize_isbn"]
save_checkpoint = base["save_checkpoint"]

# 기존 18개 대분류 모두 포함
categories = {
    **base["load_categories"](expand=False),
    **base["load_categories"](expand=True),
}

PRIORITY_PREFIXES = (
    "001001046",  # 소설/시/희곡
    "001001010",  # 역사
    "001001019",  # 인문
    "001001020",  # 인물
    "001001022",  # 사회 정치
    "001001007",  # 예술
    "001001008",  # 만화/라이트노벨
    "001001047",  # 에세이
)

priority_categories = {
    cid: name
    for cid, name in categories.items()
    if cid.startswith(PRIORITY_PREFIXES)
}

# 신규 분야를 먼저 수집하고 기존 분야는 이후 확장
broad_categories = {
    **{
        cid: name
        for cid, name in categories.items()
        if not cid.startswith(PRIORITY_PREFIXES)
        and not cid.startswith((
            "001001005",  # 청소년
            "001001016",  # 어린이
        ))
    },
    **priority_categories,
}


def load_existing():
    with EXISTING.open(encoding="utf-8") as f:
        return {
            json.loads(line)["isbn13"]
            for line in f
            if line.strip()
        }


def get_page(cid, name, page, existing, delay):

    folder = PAGE_DIR / cid
    folder.mkdir(exist_ok=True)

    path = folder / f"page_{page:03d}.json"

    # 기존 페이지 결과 재사용
    if path.exists():
        with path.open(encoding="utf-8") as f:
            return json.load(f)

    # API 요청
    data = fetch_page(cid, page, PAGE_SIZE)

    items = data.get("items") or []
    total = int(data["totalCount"])

    if not items and (page - 1) * PAGE_SIZE < total:
        raise RuntimeError(
            f"예상 범위 내 빈 페이지: {cid}, {page}"
        )

    books = {}

    for item in items:

        isbn = normalize_isbn(item.get("isbn13"))

        if not isbn:
            continue

        detail = item.get("contentDetail") or {}

        toc = detail.get("tableOfContents") or ""

        if isbn not in books:
            books[isbn] = {
                "isbn13": isbn,
                "yes24_product_id": item.get("itemId"),
                "table_of_contents": toc,
                "categories": {
                    cid: name
                },
            }
        elif toc and not books[isbn]["table_of_contents"]:
            books[isbn]["table_of_contents"] = toc

    result = {
        "category_id": cid,
        "category_name": name,
        "page": page,
        "page_size": PAGE_SIZE,
        "total_count": total,
        "returned_items": len(items),
        "books": list(books.values()),
    }

    # 페이지 단위 Atomic Write
    save_checkpoint(result, path)

    new_count = len(set(books) - existing)

    print(
        f"[PAGE {page:02d}] "
        f"반환={len(items)} | "
        f"전체={total} | "
        f"유효 ISBN={len(books)} | "
        f"기존 미수집={new_count}",
        flush=True,
    )

    time.sleep(delay)

    return result


def export_results(existing):

    books = {}
    page_count = 0

    for path in sorted(PAGE_DIR.glob("*/page_*.json")):

        with path.open(encoding="utf-8") as f:
            data = json.load(f)

        page_count += 1

        for book in data["books"]:

            isbn = book["isbn13"]

            if isbn not in books:
                books[isbn] = book
                continue

            old = books[isbn]

            old["categories"].update(
                book.get("categories") or {}
            )

            if (
                not old.get("table_of_contents")
                and book.get("table_of_contents")
            ):
                old["table_of_contents"] = (
                    book["table_of_contents"]
                )

            if (
                not old.get("yes24_product_id")
                and book.get("yes24_product_id")
            ):
                old["yes24_product_id"] = (
                    book["yes24_product_id"]
                )

    temp = OUTPUT.with_suffix(".jsonl.tmp")

    with temp.open("w", encoding="utf-8") as f:

        for book in books.values():
            f.write(
                json.dumps(book, ensure_ascii=False)
                + "\n"
            )

        f.flush()
        os.fsync(f.fileno())

    os.replace(temp, OUTPUT)

    new_isbns = set(books) - existing

    print("\n" + "=" * 60)
    print("YES24 확장 수집 누적 결과")
    print("=" * 60)

    print("기존 ISBN:", f"{len(existing):,}")
    print("저장 완료 페이지:", f"{page_count:,}")
    print("확장 수집 ISBN:", f"{len(books):,}")
    print("기존과 중복:", f"{len(set(books) & existing):,}")
    print("실제 신규 ISBN:", f"{len(new_isbns):,}")
    print("병합 예상 ISBN:", f"{len(existing | set(books)):,}")

    print(
        "신규 도서 목차 확보:",
        sum(
            bool(books[isbn].get("table_of_contents"))
            for isbn in new_isbns
        ),
    )

    print("저장:", OUTPUT)
    print("기존 병합 파일 변경 없음")
    print("DB 변경 없음")


def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--delay",
        type=float,
        default=1.0,
    )

    parser.add_argument(
        "--max-pages",
        type=int,
        default=MAX_PAGES,
    )

    parser.add_argument(
        "--scope",
        choices=["priority", "broad"],
        default="priority",
    )

    args = parser.parse_args()

    if args.max_pages < 1:
        parser.error("--max-pages는 1 이상이어야 합니다.")

    categories = (
        broad_categories
        if args.scope == "broad"
        else priority_categories
    )

    if args.delay < 0:
        parser.error("--delay는 0 이상이어야 합니다.")

    existing = load_existing()

    print("기존 ISBN:", f"{len(existing):,}")
    print("대상 카테고리:", len(categories))
    print("카테고리당 최대 페이지:", args.max_pages)

    lock_path = RESULT_DIR / "yes24_expansion.lock"

    with lock_path.open("a") as lock:

        try:
            fcntl.flock(
                lock.fileno(),
                fcntl.LOCK_EX | fcntl.LOCK_NB,
            )
        except BlockingIOError:
            raise SystemExit("확장 수집 작업이 이미 실행 중입니다.")

        try:

            for index, (cid, name) in enumerate(
                categories.items(), 1
            ):

                print(
                    f"\n[{index}/{len(categories)}] "
                    f"{name} | {cid}",
                    flush=True,
                )

                try:
                    first = get_page(
                        cid, name, 1, existing, args.delay
                    )
                except HTTPError as exc:
                    if exc.response is not None and exc.response.status_code == 404:
                        print(
                            f"[SKIP 404] {cid} | {name} | page=1",
                            flush=True,
                        )
                        time.sleep(args.delay)
                        continue
                    raise

                total = first["total_count"]

                available_pages = math.ceil(
                    total / PAGE_SIZE
                )

                last_page = min(
                    available_pages,
                    args.max_pages,
                )

                # 신규 ISBN이 많을 것으로 예상되는
                # 11페이지 이후를 우선 수집
                pages = (
                    list(range(11, last_page + 1))
                    + list(range(2, min(last_page, 10) + 1))
                )

                print(
                    f"전체 상품: {total:,} | "
                    f"수집 페이지: {last_page}",
                    flush=True,
                )

                failed_pages = []

                for page in pages:
                    try:
                        get_page(
                            cid,
                            name,
                            page,
                            existing,
                            args.delay,
                        )
                    except HTTPError as exc:
                        if exc.response is not None and exc.response.status_code == 404:
                            print(
                                f"[SKIP 404] {cid} | {name} | page={page}",
                                flush=True,
                            )
                            failed_pages.append(page)
                            time.sleep(args.delay)
                            continue
                        raise

                if failed_pages:
                    print("[CATEGORY PARTIAL]", name, failed_pages)
                else:
                    print("[CATEGORY COMPLETE]", name)

        except KeyboardInterrupt:
            print("\n[STOP] 사용자 중단")

        except Exception as exc:
            print(f"\n[STOP] 수집 오류: {exc}")
            raise

        finally:
            # 중단되더라도 완료 페이지의 결과 보존
            export_results(existing)


if __name__ == "__main__":
    main()
