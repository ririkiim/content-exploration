import json
import re
import time

from pathlib import Path
from collections import Counter

import requests
from bs4 import BeautifulSoup


ROOT = Path(__file__).resolve().parent
RESULTS = ROOT / "results"

INPUT = RESULTS / "yes24_adaptation_catalogue.json"

CHECKPOINT = RESULTS / "yes24_adaptation_detail_checkpoint.jsonl"
OUTPUT = RESULTS / "yes24_books_adaptation.jsonl"
ERRORS = RESULTS / "yes24_adaptation_detail_errors.jsonl"

DELAY = 1.0
TIMEOUT = 30

CATEGORY_ID = "001001046012008"
CATEGORY_NAME = "영화와 드라마 원작"


def read_jsonl(path):

    if not path.exists():
        return []

    with path.open(encoding="utf-8") as f:
        return [
            json.loads(line)
            for line in f
            if line.strip()
        ]


def append_jsonl(path, row):

    with path.open("a", encoding="utf-8") as f:
        f.write(
            json.dumps(row, ensure_ascii=False) + "\n"
        )
        f.flush()


def normalize_isbn(value):

    isbn = re.sub(
        r"[\s-]", "", str(value or "")
    )

    if not re.fullmatch(r"97[89]\d{10}", isbn):
        return None

    checksum = sum(
        int(n) * (1 if i % 2 == 0 else 3)
        for i, n in enumerate(isbn)
    )

    return isbn if checksum % 10 == 0 else None


def extract_book(session, pid):

    url = f"https://www.yes24.com/product/goods/{pid}"

    response = session.get(
        url,
        timeout=TIMEOUT
    )

    response.raise_for_status()

    soup = BeautifulSoup(
        response.text,
        "html.parser"
    )

    title_tag = soup.select_one(".gd_name")

    if not title_tag:
        raise ValueError("상품 제목 확인 불가")

    title = title_tag.get_text(strip=True)

    # 1. ISBN 메타데이터
    meta = soup.select_one(
        'meta[property="books:isbn"]'
    )

    meta_isbn = normalize_isbn(
        meta.get("content") if meta else None
    )

    # 2. 상품 정보 테이블 교차 확인
    table_isbns = set()

    for tr in soup.select("tr"):

        text = tr.get_text(" ", strip=True)

        match = re.search(
            r"ISBN\s*13\s*[:：]?\s*"
            r"([0-9][0-9\s-]{11,20}[0-9])",
            text,
            re.I
        )

        if match:

            value = normalize_isbn(
                match.group(1)
            )

            if value:
                table_isbns.add(value)

    candidates = set(table_isbns)

    if meta_isbn:
        candidates.add(meta_isbn)

    if len(candidates) > 1:
        raise ValueError(
            f"ISBN 불일치: {sorted(candidates)}"
        )

    if not candidates:
        raise ValueError("유효한 ISBN13 없음")

    isbn = next(iter(candidates))

    # 3. 목차 추출
    toc_tag = soup.select_one(
        "#infoset_toc .infoWrap_txt"
    )

    toc = None

    if toc_tag:

        toc = toc_tag.get_text(
            "\n", strip=True
        )

        toc = re.sub(
            r"<br\s*/?>",
            "\r\n",
            toc,
            flags=re.I
        ).strip()

        toc = toc or None

    return {
        "isbn13": isbn,
        "yes24_product_id": int(pid),
        "table_of_contents": toc,
        "categories": {
            CATEGORY_ID: CATEGORY_NAME,
        },
        "_title": title,
    }


def export_results():

    rows = read_jsonl(CHECKPOINT)

    products = {
        str(r["yes24_product_id"]): r
        for r in rows
    }

    books = {}

    for row in products.values():

        isbn = row["isbn13"]

        clean = {
            k: v for k, v in row.items()
            if not k.startswith("_")
        }

        if isbn not in books:

            books[isbn] = clean

        elif (
            not books[isbn].get("table_of_contents")
            and clean.get("table_of_contents")
        ):

            books[isbn]["table_of_contents"] = (
                clean["table_of_contents"]
            )

    tmp = OUTPUT.with_suffix(".jsonl.tmp")

    with tmp.open("w", encoding="utf-8") as f:

        for isbn in sorted(books):

            f.write(
                json.dumps(
                    books[isbn],
                    ensure_ascii=False
                ) + "\n"
            )

    tmp.replace(OUTPUT)

    print("\n=== 수집 결과 ===")
    print("상품 수집 성공:", len(products))
    print("고유 ISBN:", len(books))

    print(
        "목차 있음:",
        sum(
            bool(r.get("table_of_contents"))
            for r in books.values()
        )
    )

    print("저장:", OUTPUT)


def main():

    data = json.loads(
        INPUT.read_text(encoding="utf-8")
    )

    ids = list(dict.fromkeys(
        str(pid)
        for pid in data["new_product_ids"]
    ))

    assert len(ids) == 1082

    completed = {
        str(r["yes24_product_id"])
        for r in read_jsonl(CHECKPOINT)
    }

    pending = [
        pid for pid in ids
        if pid not in completed
    ]

    print("=== 수집 대상 ===")
    print("전체:", len(ids))
    print("기존 완료:", len(completed))
    print("남은 상품:", len(pending))

    session = requests.Session()

    session.headers.update({
        "User-Agent": "Mozilla/5.0",
        "Accept-Language": "ko-KR,ko;q=0.9",
    })

    counts = Counter()

    try:

        for i, pid in enumerate(pending, 1):

            try:

                row = extract_book(session, pid)

                append_jsonl(CHECKPOINT, row)

                counts["SUCCESS"] += 1

                print(
                    f"[{i}/{len(pending)}] "
                    f"{row['isbn13']} | "
                    f"{row['_title']} | "
                    f"TOC={bool(row['table_of_contents'])}",
                    flush=True
                )

            except Exception as e:

                counts["ERROR"] += 1

                append_jsonl(ERRORS, {
                    "yes24_product_id": pid,
                    "error": str(e),
                })

                print(
                    f"[{i}/{len(pending)}] "
                    f"ERROR {pid}: {e}",
                    flush=True
                )

                # 접근 제한이 발생하면 실행 중단
                if isinstance(e, requests.HTTPError):

                    status = (
                        e.response.status_code
                        if e.response is not None
                        else None
                    )

                    if status in {403, 429, 503}:
                        print("접근 제한 또는 서비스 오류. 수집 중단.")
                        break

            time.sleep(DELAY)

    except KeyboardInterrupt:

        print("\n사용자 중단. 기존 수집 결과 보존.")

    finally:

        session.close()

        export_results()

        print("\n이번 실행:", dict(counts))
        print("유료 API 호출 없음")
        print("기존 수집 파일 변경 없음")
        print("DB 변경 없음")


if __name__ == "__main__":
    main()
