
import argparse
import csv
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STAGING = ROOT / "staging" / "entity"

SOURCE = STAGING / "03_1_sample_keywords.csv"
OUTPUT = STAGING / "04_wikidata_candidates_sample300.csv"
REPORT = STAGING / "04_wikidata_report_sample300.json"
CACHE = STAGING / "04_wikidata_cache.jsonl"

API_URL = "https://www.wikidata.org/w/api.php"
USER_AGENT = "ContentExplorationCapstone/0.1 (academic research)"

LANGUAGES = ("ko", "en")
RESULT_LIMIT = 5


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


def load_cache():
    cache = {}

    if not CACHE.exists():
        return cache

    with CACHE.open("r", encoding="utf-8") as f:
        for line_number, line in enumerate(f, start=1):
            if not line.strip():
                continue

            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    f"캐시 {line_number}번째 줄 손상: {exc}"
                ) from exc

            if record.get("status") != "success":
                continue

            key = (record["term"], record["language"])
            cache[key] = record

    return cache


def append_cache(term, language, results):
    record = {
        "term": term,
        "language": language,
        "status": "success",
        "result_limit": RESULT_LIMIT,
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "results": results,
    }

    with CACHE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
        f.flush()

    return record


def search_wikidata(term, language):
    params = {
        "action": "wbsearchentities",
        "search": term,
        "language": language,
        "uselang": language,
        "type": "item",
        "limit": RESULT_LIMIT,
        "format": "json",
    }

    url = API_URL + "?" + urllib.parse.urlencode(params)

    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT},
    )

    for attempt in range(5):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                data = json.load(response)

            if "error" in data:
                raise RuntimeError(f"Wikidata API 오류: {data['error']}")

            if "search" not in data:
                raise RuntimeError("Wikidata 응답에 search 필드가 없습니다.")

            return data["search"]

        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                retry_after = exc.headers.get("Retry-After")

                try:
                    wait = (
                        float(retry_after)
                        if retry_after
                        else 20 * (2 ** attempt)
                    )
                except ValueError:
                    wait = 20 * (2 ** attempt)

                wait = max(wait, 1.0)

                print(
                    f"[RATE LIMIT] {term} ({language}): "
                    f"{wait:.0f}초 대기"
                )
                time.sleep(wait)
                continue

            if 500 <= exc.code < 600 and attempt < 4:
                wait = 5 * (2 ** attempt)
                print(f"[SERVER ERROR] {exc.code}: {wait}초 대기")
                time.sleep(wait)
                continue

            raise

        except (urllib.error.URLError, TimeoutError):
            if attempt == 4:
                raise

            time.sleep(2 ** attempt)

    raise RuntimeError(f"재시도 횟수 초과: {term} ({language})")


def build_candidates(terms, cache):
    columns = [
        "term",
        "qid",
        "label",
        "description",
        "matched_text",
        "match_type",
        "match_language",
        "search_language",
        "search_rank",
        "evidence",
    ]

    candidates = []
    matched_terms = set()
    completed_terms = set()

    for term in terms:
        if not all((term, lang) in cache for lang in LANGUAGES):
            continue

        completed_terms.add(term)

        for language in LANGUAGES:
            record = cache[(term, language)]

            for rank, result in enumerate(record["results"], start=1):
                qid = result.get("id")
                if not qid:
                    continue

                matched_terms.add(term)
                match = result.get("match") or {}

                candidates.append({
                    "term": term,
                    "qid": qid,
                    "label": result.get("label", ""),
                    "description": result.get("description", ""),
                    "matched_text": match.get("text", ""),
                    "match_type": match.get("type", ""),
                    "match_language": match.get("language", ""),
                    "search_language": language,
                    "search_rank": rank,
                    "evidence": "WIKIDATA_SEARCH",
                })

    return columns, candidates, matched_terms, completed_terms


def save_outputs(terms, cache, failed):
    columns, candidates, matched_terms, completed_terms = (
        build_candidates(terms, cache)
    )

    with OUTPUT.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        writer.writerows(candidates)

    unique_pairs = {
        (row["term"], row["qid"])
        for row in candidates
    }

    report = {
        "selected_terms": len(terms),
        "completed_terms": len(completed_terms),
        "matched_terms": len(matched_terms),
        "unmatched_terms": len(completed_terms - matched_terms),
        "pending_terms": len(terms) - len(completed_terms),
        "candidate_evidence_rows": len(candidates),
        "unique_term_qid_pairs": len(unique_pairs),
        "failed_requests": failed,
    }

    with REPORT.open("w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="처리할 표본 키워드 수. 0이면 전체 표본",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=28.0,
        help="API 요청 사이 최소 대기시간(초)",
    )
    args = parser.parse_args()

    if args.limit < 0:
        parser.error("--limit은 0 이상이어야 합니다.")
    if args.delay < 0:
        parser.error("--delay는 0 이상이어야 합니다.")

    STAGING.mkdir(parents=True, exist_ok=True)

    all_terms = load_terms()
    terms = all_terms if args.limit == 0 else all_terms[:args.limit]
    cache = load_cache()
    failed = []

    print(f"대상 키워드: {len(terms):,}개")
    print(f"기존 캐시: {len(cache):,}개 요청")
    print(f"요청 간격: {args.delay}초")

    last_request_at = None

    try:
        for index, term in enumerate(terms, start=1):
            for language in LANGUAGES:
                key = (term, language)

                if key in cache:
                    continue

                if last_request_at is not None:
                    elapsed = time.monotonic() - last_request_at
                    wait = max(0, args.delay - elapsed)

                    if wait > 0:
                        time.sleep(wait)

                # 실패한 요청도 요청 간격 계산에 포함
                last_request_at = time.monotonic()

                try:
                    results = search_wikidata(term, language)

                    record = append_cache(term, language, results)
                    cache[key] = record

                except Exception as exc:
                    print(
                        f"[ERROR] {term} ({language}): "
                        f"{type(exc).__name__}: {exc}"
                    )
                    failed.append({
                        "term": term,
                        "language": language,
                        "error": str(exc),
                    })

            records = [
                cache[(term, lang)]
                for lang in LANGUAGES
                if (term, lang) in cache
            ]

            qids = {
                result["id"]
                for record in records
                for result in record["results"]
                if result.get("id")
            }

            completed = len(records) == len(LANGUAGES)
            status = "완료" if completed else "미완료"

            print(
                f"[{index}/{len(terms)}] {term} "
                f"→ {len(qids)}개 후보 ({status})"
            )

    except KeyboardInterrupt:
        print("\n[중단] 저장된 요청 결과는 캐시에 유지됩니다.")

    finally:
        report = save_outputs(terms, cache, failed)

        print("\n=== 04 Wikidata 검색 결과 ===")
        print(f"선택 키워드: {report['selected_terms']:,}")
        print(f"완료 키워드: {report['completed_terms']:,}")
        print(f"후보 발견 키워드: {report['matched_terms']:,}")
        print(f"후보 없는 키워드: {report['unmatched_terms']:,}")
        print(f"미완료 키워드: {report['pending_terms']:,}")
        print(
            f"후보 근거 행: "
            f"{report['candidate_evidence_rows']:,}"
        )
        print(
            f"고유 키워드-QID 쌍: "
            f"{report['unique_term_qid_pairs']:,}"
        )
        print(f"요청 실패: {len(failed):,}")
        print(f"CSV 저장: {OUTPUT}")
        print(f"캐시 저장: {CACHE}")


if __name__ == "__main__":
    main()
