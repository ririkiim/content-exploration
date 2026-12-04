
import os
import json
import time
import argparse
import requests

from pathlib import Path
from datetime import datetime, timezone
from collections import Counter
from dotenv import load_dotenv, find_dotenv

load_dotenv(find_dotenv())

BASE_DIR = Path(__file__).resolve().parent
RESULT_DIR = BASE_DIR / "results"
RESULT_DIR.mkdir(exist_ok=True)

INPUT = RESULT_DIR / "yes24_books_merged.jsonl"
OUTPUT = RESULT_DIR / "data4library_book_details.jsonl"
ERROR_LOG = RESULT_DIR / "data4library_detail_errors.jsonl"

API_KEY = os.environ["DATA4LIBRARY_API_KEY"]
URL = "https://data4library.kr/api/srchDtlList"


class StopCollection(Exception):
    pass


# ============================================================
# 1. JSONL 파일 읽기 및 저장
# ============================================================

def read_jsonl(path):
    if not path.exists():
        return []

    rows = []

    with path.open(encoding="utf-8-sig") as f:
        for line in f:
            if line.strip():
                rows.append(json.loads(line))

    return rows


def append_jsonl(path, row):
    with path.open("a", encoding="utf-8") as f:
        f.write(
            json.dumps(row, ensure_ascii=False) + "\n"
        )
        f.flush()


def now():
    return datetime.now(timezone.utc).isoformat()


# ============================================================
# 2. 정보나루 상세정보 조회
# ============================================================

def get_book_detail(session, isbn, retries=3):

    for attempt in range(retries):

        try:
            response = session.get(
                URL,
                params={
                    "authKey": API_KEY,
                    "isbn13": isbn,
                    "loaninfoYN": "N",
                    "format": "json",
                },
                timeout=30,
            )

            # 호출 제한 및 인증 문제
            if response.status_code in (401, 403, 429):
                raise StopCollection(
                    f"HTTP {response.status_code}"
                )

            # 일시적인 서버 오류
            if response.status_code >= 500:
                raise requests.RequestException(
                    f"HTTP {response.status_code}"
                )

            if response.status_code != 200:
                raise ValueError(
                    f"HTTP {response.status_code}"
                )

            payload = response.json()

            data = payload.get("response")

            if not isinstance(data, dict):
                raise ValueError(
                    "예상하지 못한 응답 구조"
                )

            # API 호출 한도 초과 확인
            if str(data.get("errCode", "")).lower() == "outoflimit":
                raise StopCollection("정보나루 API 호출 한도 초과")

            # HTTP 200이어도 API 오류가 있을 수 있음
            if data.get("error"):
                error = str(data["error"])
                lower = error.lower()

                stop_words = (
                    "limit", "quota", "auth",
                    "제한", "초과", "인증", "키 오류",
                    "IP 등록",
                )

                if any(w in lower for w in stop_words):
                    raise StopCollection(error)

                # 미등록 도서는 정상적인 조회 결과로 처리
                if (
                    data.get("errCode") == "isbnMpngErr"
                    or "ISBN에 해당하는 도서가 없습니다" in error
                ):
                    return None

                raise ValueError(error)
            
            if "detail" not in data:
                raise ValueError("detail 필드 누락")

            details = data.get("detail") or []

            if not details:
                return None

            # 요청 ISBN과 반환 ISBN 검증
            for entry in details:
                book = entry.get("book", entry)

                returned_isbn = str(
                    book.get("isbn13") or ""
                ).replace("-", "").strip()

                if returned_isbn == isbn:
                    return book

            raise ValueError(
                "응답 ISBN 불일치 또는 누락"
            )

        except requests.RequestException as exc:

            if attempt == retries - 1:
                raise RuntimeError(
                    f"네트워크/서버 오류: "
                    f"{type(exc).__name__}"
                ) from None

            wait = 5 * (2 ** attempt)

            print(
                f"  [RETRY] "
                f"{attempt + 1}/{retries} "
                f"대기 {wait}초"
            )

            time.sleep(wait)


# ============================================================
# 3. 수집 결과 집계
# ============================================================

def print_summary():

    rows = read_jsonl(OUTPUT)

    latest = {
        row["isbn13"]: row
        for row in rows
    }

    stats = Counter(
        row["status"]
        for row in latest.values()
    )

    found = [
        row for row in latest.values()
        if row["status"] == "found"
    ]

    description_count = sum(
        bool(str(
            row["book"].get("description") or ""
        ).strip())
        for row in found
    )

    class_count = sum(
        bool(str(
            row["book"].get("class_no") or ""
        ).strip())
        for row in found
    )

    print("\n" + "=" * 65)
    print("정보나루 상세정보 누적 수집 결과")
    print("=" * 65)

    print(f"조회 완료: {len(latest)}")
    print(f"상세정보 확보: {stats['found']}")
    print(f"조회 결과 없음: {stats['not_found']}")
    print(f"책 소개 확보: {description_count}")
    print(f"KDC 분류번호 확보: {class_count}")

    if latest:
        print(
            f"상세정보 확보율: "
            f"{len(found) / len(latest):.1%}"
        )

    if found:
        print(
            f"책 소개 확보율: "
            f"{description_count / len(found):.1%}"
        )

    print(f"\n저장 파일: {OUTPUT}")


# ============================================================
# 4. 메인 수집 로직
# ============================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="이번 실행의 최대 처리 ISBN 수 (0=전체)",
    )

    parser.add_argument(
        "--delay",
        type=float,
        default=0.5,
    )

    parser.add_argument(
        "--retry-not-found",
        action="store_true",
    )

    parser.add_argument(
        "--input",
        type=Path,
        default=INPUT,
        help="수집 대상 ISBN JSONL 파일",
    )

    args = parser.parse_args()

    if not args.input.exists():
        raise FileNotFoundError(args.input)

    source = read_jsonl(args.input)
    previous = read_jsonl(OUTPUT)

    latest = {
        row["isbn13"]: row
        for row in previous
    }

    completed = {
        isbn
        for isbn, row in latest.items()
        if row["status"] == "found"
        or (
            row["status"] == "not_found"
            and not args.retry_not_found
        )
    }

    isbns = list(dict.fromkeys(
        row["isbn13"]
        for row in source
    ))

    pending = [
        isbn for isbn in isbns
        if isbn not in completed
    ]

    if args.limit > 0:
        pending = pending[:args.limit]

    print(f"전체 ISBN: {len(isbns)}")
    print(f"기존 완료: {len(completed)}")
    print(f"이번 수집 대상: {len(pending)}")

    stats = Counter()
    consecutive_errors = 0

    try:
        with requests.Session() as session:

            for index, isbn in enumerate(pending, 1):

                try:
                    book = get_book_detail(session, isbn)

                    status = (
                        "found" if book else "not_found"
                    )

                    row = {
                        "isbn13": isbn,
                        "status": status,
                        "collected_at": now(),
                        "book": book,
                    }

                    append_jsonl(OUTPUT, row)

                    stats[status] += 1
                    consecutive_errors = 0

                    title = (
                        book.get("bookname", "")
                        if book else ""
                    )

                    description_length = len(
                        (book or {}).get("description") or ""
                    )

                    print(
                        f"[{index}/{len(pending)}] "
                        f"[{status}] {isbn} | "
                        f"{title} | "
                        f"소개 {description_length}자"
                    )

                except StopCollection as exc:

                    print(f"\n[STOP] {exc}")
                    print("기존 수집 데이터는 저장되어 있음")

                    break

                except Exception as exc:

                    stats["error"] += 1
                    consecutive_errors += 1

                    append_jsonl(ERROR_LOG, {
                        "isbn13": isbn,
                        "error": str(exc).replace(
                            API_KEY, "[REDACTED]"
                        ),
                        "collected_at": now(),
                    })

                    print(
                        f"[ERROR] {isbn}: "
                        f"{str(exc).replace(API_KEY, '[REDACTED]')}"
                    )

                    if consecutive_errors >= 5:
                        print(
                            "\n연속 오류 5건 발생 — "
                            "수집 중단"
                        )
                        break

                time.sleep(args.delay)

    except KeyboardInterrupt:
        print("\n사용자 중단 — 기존 결과 저장 완료")

    finally:
        print("\n이번 실행 결과:", dict(stats))
        print_summary()


if __name__ == "__main__":
    main()
