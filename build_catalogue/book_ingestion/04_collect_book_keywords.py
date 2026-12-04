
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
OUTPUT = RESULT_DIR / "data4library_book_keywords.jsonl"
ERROR_LOG = RESULT_DIR / "data4library_keyword_errors.jsonl"

API_KEY = os.environ["DATA4LIBRARY_API_KEY"]
URL = "https://data4library.kr/api/keywordList"


class StopCollection(Exception):
    pass


# ============================================================
# 1. 파일 관리
# ============================================================

def read_jsonl(path):
    if not path.exists():
        return []

    with path.open(encoding="utf-8-sig") as f:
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


def now():
    return datetime.now(timezone.utc).isoformat()


# ============================================================
# 2. 정보나루 키워드 조회
# ============================================================

def get_keywords(session, isbn, retries=3):

    for attempt in range(retries):

        try:
            response = session.get(
                URL,
                params={
                    "authKey": API_KEY,
                    "isbn13": isbn,
                    "additionalYN": "Y",
                    "format": "json",
                },
                timeout=30,
            )

            if response.status_code in (401, 403, 429):
                raise StopCollection(
                    f"HTTP {response.status_code}"
                )

            if response.status_code >= 500:
                raise requests.RequestException(
                    f"HTTP {response.status_code}"
                )

            if response.status_code != 200:
                raise ValueError(
                    f"HTTP {response.status_code}"
                )
            
            if not response.content.strip():
                raise requests.RequestException("빈 API 응답")

            payload = response.json()
            data = payload.get("response")

            if not isinstance(data, dict):
                raise ValueError("응답 구조 오류")

            if str(data.get("errCode", "")).lower() == "outoflimit":
                raise StopCollection("정보나루 API 호출 한도 초과")

            if data.get("error"):
                error = str(data["error"])

                if "ISBN에 해당하는 도서가 없습니다" in error:
                    return []

                stop_words = (
                    "limit", "quota", "auth",
                    "제한", "초과", "인증", "키 오류",
                    "IP 등록",
                    "최대 호출건수",
                    "호출 건수",
                )

                if any(
                    word in error.lower()
                    for word in stop_words
                ):
                    raise StopCollection(error)

                raise ValueError(error)

            if "items" not in data:
                if str(data.get("resultNum")) == "0":
                    return []

                raise ValueError("items 필드 누락")

            items = data.get("items") or []

            if not isinstance(items, list):
                raise ValueError("items 형식 오류")

            keywords = []

            for entry in items:
                item = entry.get("item") or {}

                word = item.get("word")
                weight = item.get("weight")

                if isinstance(word, str) and not word.strip():
                    print(f"[WARN] {isbn}: 빈 키워드 제외")
                    continue

                if not isinstance(word, str) or weight is None:
                    raise ValueError("키워드 필드 누락")

                keywords.append({
                    "word": word.strip(),
                    "weight": int(weight),
                })

            if items and not keywords:
                raise ValueError("유효 키워드 없음")

            return keywords

        except requests.RequestException as exc:

            if attempt == retries - 1:
                raise RuntimeError(
                    f"요청 실패: {type(exc).__name__}"
                ) from None

            wait = 5 * (2 ** attempt)

            print(f"[RETRY] {wait}초 대기")
            time.sleep(wait)


# ============================================================
# 3. 수집 결과 집계
# ============================================================

def print_summary():

    latest = {
        row["isbn13"]: row
        for row in read_jsonl(OUTPUT)
    }

    stats = Counter(
        row["status"]
        for row in latest.values()
    )

    keyword_count = sum(
        len(row.get("keywords") or [])
        for row in latest.values()
    )

    print("\n" + "=" * 60)
    print("정보나루 키워드 누적 수집 결과")
    print("=" * 60)

    print(f"조회 완료 도서: {len(latest)}")
    print(f"키워드 확보 도서: {stats['found']}")
    print(f"키워드 없는 도서: {stats['not_found']}")
    print(f"전체 키워드 출현 건수: {keyword_count}")

    if latest:
        print(
            f"키워드 확보율: "
            f"{stats['found'] / len(latest):.1%}"
        )

    if stats["found"]:
        print(
            f"도서당 평균 키워드: "
            f"{keyword_count / stats['found']:.2f}개"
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
    )

    parser.add_argument(
        "--delay",
        type=float,
        default=1.0,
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

    latest = {
        row["isbn13"]: row
        for row in read_jsonl(OUTPUT)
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
                    keywords = get_keywords(
                        session, isbn
                    )

                    status = (
                        "found"
                        if keywords
                        else "not_found"
                    )

                    row = {
                        "isbn13": isbn,
                        "status": status,
                        "collected_at": now(),
                        "keyword_count": len(keywords),
                        "keywords": keywords,
                    }

                    append_jsonl(OUTPUT, row)

                    stats[status] += 1
                    consecutive_errors = 0

                    print(
                        f"[{index}/{len(pending)}] "
                        f"[{status}] {isbn} | "
                        f"키워드 {len(keywords)}개"
                    )

                except StopCollection as exc:

                    print(
                        "\n[STOP]",
                        str(exc).replace(
                            API_KEY, "[REDACTED]"
                        )
                    )

                    break

                except Exception as exc:

                    stats["error"] += 1
                    consecutive_errors += 1

                    error = str(exc).replace(
                        API_KEY, "[REDACTED]"
                    )

                    append_jsonl(ERROR_LOG, {
                        "isbn13": isbn,
                        "error": error,
                        "collected_at": now(),
                    })

                    print(f"[ERROR] {isbn}: {error}")

                    if consecutive_errors >= 5:
                        print("연속 오류 5건 — 수집 중단")
                        break

                time.sleep(args.delay)

    except KeyboardInterrupt:
        print("\n사용자 중단 — 기존 결과 유지")

    finally:
        print("\n이번 실행 결과:", dict(stats))
        print_summary()


if __name__ == "__main__":
    main()
