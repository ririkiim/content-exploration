
#!/usr/bin/env python3
"""전체 키워드 Wikidata 검색. 캐시 재사용, 재개, 원본 보존."""

import argparse
import csv
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[3]
load_dotenv(PROJECT_ROOT / ".env")

contact = os.getenv("WIKIMEDIA_CONTACT")
if not contact:
    raise RuntimeError("루트 .env에 WIKIMEDIA_CONTACT가 없습니다.")

USER_AGENT = f"ContentExplorationCapstone/0.2 ({contact})"

HERE = Path(__file__).resolve().parent
V3 = HERE.parents[1]

TERMS_FILE = HERE / "results/dictionary_terms.csv"
KEYWORDS_FILE = V3 / "content_keyword_export.csv"
OLD_CACHE = V3 / "staging/entity/04_wikidata_cache.jsonl"

OUT = HERE / "results/wikidata_full"
CACHE_FILE = OUT / "search_cache.jsonl"
ERROR_FILE = OUT / "search_errors.jsonl"
CANDIDATES_FILE = OUT / "search_candidates.csv"
STATUS_FILE = OUT / "search_status.csv"
REPORT_FILE = OUT / "search_report.json"

API = "https://www.wikidata.org/w/api.php"
RESULT_LIMIT = 5

CANDIDATE_FIELDS = [
    "term", "qid", "label", "description",
    "matched_text", "match_type", "match_language",
    "search_language", "search_rank", "evidence",
]


def now():
    return datetime.now(timezone.utc).isoformat()


def key(value):
    return " ".join(str(value).split())


def load_csv(path, columns):
    if not path.is_file():
        raise FileNotFoundError(path)

    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = set(columns) - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"{path}: 누락 컬럼 {sorted(missing)}")
        return list(reader)


def append_jsonl(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def atomic_csv(path, rows, fields):
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(
            f, fieldnames=fields, extrasaction="ignore"
        )
        writer.writeheader()
        writer.writerows(rows)
    temp.replace(path)


def atomic_json(path, data):
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    temp.replace(path)


def preferred_language(term):
    if re.search(r"[가-힣ㄱ-ㅎㅏ-ㅣ]", term):
        return "ko"
    return "en"


def load_terms():
    rows = load_csv(TERMS_FILE, {"term_id", "term"})
    by_key = {}
    by_id = {}

    for row in rows:
        k = key(row["term"])
        if k in by_key:
            raise ValueError(f"키워드 정규화 충돌: {k!r}")
        if row["term_id"] in by_id:
            raise ValueError("term_id 중복")
        by_key[k] = row
        by_id[row["term_id"]] = row

    keywords = load_csv(
        KEYWORDS_FILE, {"keyword_normalized", "content_id"}
    )
    content_ids = defaultdict(set)

    for row in keywords:
        k = key(row["keyword_normalized"])
        if k in by_key and row["content_id"]:
            content_ids[k].add(row["content_id"])

    if len(rows) != len(content_ids):
        raise ValueError(
            f"키워드 df 매칭 불일치: "
            f"{len(rows)}개 중 {len(content_ids)}개"
        )

    targets = []
    for row in rows:
        term = row["term"]
        targets.append({
            "term_id": row["term_id"],
            "term": term,
            "language": preferred_language(term),
            "content_df": len(content_ids[key(term)]),
        })

    targets.sort(
        key=lambda x: (
            -x["content_df"],
            x["term"],
        )
    )
    return targets


def load_cache_file(path, cache, allowed):
    if not path.exists():
        return 0

    imported = 0
    with path.open(encoding="utf-8") as f:
        for line_no, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    f"{path}:{line_no} 캐시 손상"
                ) from exc

            if record.get("status") != "success":
                continue

            term = record.get("term", "")
            language = record.get("language", "")
            limit = record.get("result_limit")

            # 검색 조건이 다른 캐시는 재사용하지 않는다.
            if limit != RESULT_LIMIT:
                continue
            if language not in ("ko", "en"):
                continue
            if not isinstance(record.get("results"), list):
                continue

            lookup = (key(term), language)
            if lookup not in allowed:
                continue

            # 같은 조건의 이전 정상 결과만 재사용
            if lookup not in cache:
                cache[lookup] = record
                imported += 1

    return imported


def retry_seconds(value, fallback):
    if not value:
        return fallback
    try:
        return max(1.0, float(value))
    except ValueError:
        try:
            dt = parsedate_to_datetime(value)
            return max(
                1.0,
                (dt - datetime.now(timezone.utc)).total_seconds()
            )
        except (TypeError, ValueError, OverflowError):
            return fallback


class RateLimited(Exception):
    pass

def search(term, language, delay):
    params = {
        "action": "wbsearchentities",
        "search": term,
        "language": language,
        "uselang": language,
        "type": "item",
        "limit": RESULT_LIMIT,
        "format": "json",
        "maxlag": 5,
    }

    url = API + "?" + urllib.parse.urlencode(params)

    overload_hits = 0
    transient_hits = 0

    def cooldown(reason, retry_after=None, base=60, cap=900):
        nonlocal overload_hits

        fallback = min(
            cap,
            base * (2 ** min(overload_hits, 10))
        )

        overload_hits += 1

        wait = max(
            fallback,
            retry_seconds(retry_after, fallback)
        )

        print(
            f"[{datetime.now().astimezone().isoformat(timespec='seconds')}] "
            f"[GLOBAL COOLDOWN] {reason} | "
            f"{term!r} | {wait:.0f}초 대기 후 재시도",
            flush=True,
        )

        time.sleep(wait)

    while True:
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
            },
        )

        try:
            with urllib.request.urlopen(
                request, timeout=35
            ) as response:
                data = json.load(response)
                retry_after = response.headers.get("Retry-After")

            if "error" in data:
                error = data["error"]
                error_code = error.get("code")

                if error_code == "maxlag":
                    print(
                        f"[MAXLAG] lag={error.get('lag')}, "
                        f"host={error.get('host')}",
                        flush=True,
                    )

                    cooldown(
                        "MAXLAG",
                        retry_after,
                        base=60,
                        cap=120,
                    )
                    continue

                if error_code == "cirrussearch-too-busy-error":
                    cooldown(
                        "SEARCH_BUSY",
                        retry_after,
                        base=300,
                        cap=1800,
                    )
                    continue

                raise RuntimeError(f"API error: {error}")

            if not isinstance(data.get("search"), list):
                raise RuntimeError("search 배열 없음")

            if overload_hits:
                print("[RECOVERED] 정상 수집 재개", flush=True)

            return data["search"]

        except urllib.error.HTTPError as exc:
            retry_after = exc.headers.get("Retry-After")

            if exc.code == 429:
                cooldown(
                    "HTTP 429",
                    retry_after,
                    base=900,
                    cap=3600,
                )
                continue

            if exc.code == 503:
                cooldown(
                    "HTTP 503",
                    retry_after,
                    base=120,
                    cap=1800,
                )
                continue

            if not 500 <= exc.code < 600:
                raise

            transient_hits += 1

            if transient_hits >= 6:
                raise RuntimeError(
                    "HTTP 오류 최대 재시도 초과"
                ) from exc

            wait = max(
                8,
                delay * (2 ** (transient_hits - 1)),
                retry_seconds(retry_after, 8),
            )

            print(
                f"[HTTP {exc.code}] {wait:.0f}초 대기",
                flush=True,
            )

            time.sleep(wait)

        except (urllib.error.URLError, TimeoutError) as exc:
            transient_hits += 1

            if transient_hits >= 6:
                raise RuntimeError(
                    "네트워크 오류 최대 재시도 초과"
                ) from exc

            wait = max(
                5,
                delay * (2 ** (transient_hits - 1))
            )

            print(
                f"[NETWORK] {exc}, {wait:.0f}초 대기",
                flush=True,
            )

            time.sleep(wait)


def save_snapshot(targets, cache):
    candidates = []
    status_rows = []
    completed = 0
    matched = 0
    no_results = 0
    unique_pairs = set()

    for target in targets:
        term = target["term"]
        language = target["language"]
        record = cache.get((key(term), language))

        if record is None:
            status = "PENDING"
            results = []
        else:
            completed += 1
            results = record["results"]
            status = "SUCCESS" if results else "NO_RESULTS"
            if results:
                matched += 1
            else:
                no_results += 1

        status_rows.append({
            **target,
            "status": status,
            "result_count": len(results),
        })

        for rank, result in enumerate(results, 1):
            qid = result.get("id")
            if not qid:
                continue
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
            unique_pairs.add((term, qid))

    report = {
        "updated_at": now(),
        "total_terms": len(targets),
        "completed_terms": completed,
        "matched_terms": matched,
        "no_results_terms": no_results,
        "pending_terms": len(targets) - completed,
        "candidate_rows": len(candidates),
        "unique_term_qid_pairs": len(unique_pairs),
        "result_limit": RESULT_LIMIT,
        "search_policy": "single_preferred_language",
    }

    atomic_csv(
        CANDIDATES_FILE, candidates, CANDIDATE_FIELDS
    )
    atomic_csv(
        STATUS_FILE, status_rows,
        ["term_id", "term", "language", "content_df",
         "status", "result_count"],
    )
    atomic_json(REPORT_FILE, report)
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--delay", type=float, default=3.0)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--checkpoint", type=int, default=250)
    args = parser.parse_args()

    if args.delay < 1 or args.limit < 0 or args.checkpoint < 1:
        parser.error("delay>=1, limit>=0, checkpoint>=1 필요")

    OUT.mkdir(parents=True, exist_ok=True)
    targets = load_terms()
    if args.limit:
        targets = targets[:args.limit]

    allowed = {
        (key(t["term"]), t["language"])
        for t in targets
    }
    cache = {}

    # 새 캐시를 먼저 로드해 최신 실행 결과 우선
    new_count = load_cache_file(CACHE_FILE, cache, allowed)
    old_count = load_cache_file(OLD_CACHE, cache, allowed)

    print(f"대상: {len(targets):,}개", flush=True)
    print(
        f"캐시: 신규 {new_count}, 기존 {old_count}",
        flush=True,
    )

    previous_request = None
    attempted = 0

    try:
        for i, target in enumerate(targets, 1):
            term = target["term"]
            language = target["language"]
            lookup = (key(term), language)

            if lookup in cache:
                continue

            if previous_request is not None:
                elapsed = time.monotonic() - previous_request
                time.sleep(max(0, args.delay - elapsed))

            previous_request = time.monotonic()

            try:
                results = search(term, language, args.delay)
                record = {
                    "term": term,
                    "language": language,
                    "status": "success",
                    "result_limit": RESULT_LIMIT,
                    "saved_at": now(),
                    "results": results,
                }
                append_jsonl(CACHE_FILE, record)
                cache[lookup] = record

            except RateLimited as exc:
                append_jsonl(ERROR_FILE, {
                    "term": term,
                    "language": language,
                    "error": repr(exc),
                    "failed_at": now(),
                })
                print(f"[수집 중단] {exc}", flush=True)
                break
            
            except Exception as exc:
                append_jsonl(ERROR_FILE, {
                    "term": term,
                    "language": language,
                    "error": repr(exc),
                    "failed_at": now(),
                })
                print(f"[ERROR] {term!r}: {exc}", flush=True)

            attempted += 1
            if attempted % 25 == 0:
                done = sum(
                    (key(t["term"]), t["language"]) in cache
                    for t in targets
                )
                print(
                    f"[{i}/{len(targets)}] 완료 {done:,}, "
                    f"남음 {len(targets)-done:,}",
                    flush=True,
                )

            if attempted % args.checkpoint == 0:
                save_snapshot(targets, cache)

    except KeyboardInterrupt:
        print("\n[중단] 캐시 저장됨", flush=True)

    finally:
        report = save_snapshot(targets, cache)
        print("\n=== 전체 Wikidata 검색 현황 ===")
        print(
            json.dumps(
                report, ensure_ascii=False, indent=2
            ),
            flush=True,
        )
        print(f"캐시: {CACHE_FILE}", flush=True)


if __name__ == "__main__":
    main()
