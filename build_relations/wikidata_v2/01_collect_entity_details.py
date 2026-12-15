
import argparse
import csv
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from collections import Counter
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env")

CONTACT = os.getenv("WIKIMEDIA_CONTACT")

API = "https://www.wikidata.org/w/api.php"
BATCH_SIZE = 50

SOURCE = (
    ROOT / "exploration_v3/experiments/"
    "keyword_relations/results/wikidata_full/"
    "search_candidates.csv"
)

STATUS = SOURCE.parent / "search_status.csv"

LEGACY_CACHE = (
    ROOT / "exploration_v3/staging/entity/"
    "05_wikidata_cache.jsonl"
)

OUT = ROOT / "data/wikidata_v2/raw"

CACHE = OUT / "entity_cache.jsonl"
ERRORS = OUT / "entity_errors.jsonl"

VERSION = "wikidata_entity_v2"


class StopCollection(Exception):
    pass


def now():
    return datetime.now(timezone.utc).isoformat()


def append_records(path, records):
    with path.open("a", encoding="utf-8") as f:
        for record in records:
            f.write(
                json.dumps(record, ensure_ascii=False)
                + "\n"
            )

        f.flush()
        os.fsync(f.fileno())


def load_cache(path):
    records = {}

    if not path.exists():
        return records

    with path.open(encoding="utf-8") as f:
        for i, line in enumerate(f, 1):
            if not line.strip():
                continue

            try:
                r = json.loads(line)
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    f"{path}:{i} JSON 손상"
                ) from exc

            qid = r.get("qid")
            status = r.get("status")
            entity = r.get("entity") or {}

            if not qid:
                continue

            if (
                status == "success"
                and entity.get("id")
                and "missing" not in entity
                and "claims" in entity
            ):
                records[qid] = r

            elif status == "missing":
                records[qid] = r

    return records


def load_targets():
    term_df = {}

    with STATUS.open(
        encoding="utf-8-sig", newline=""
    ) as f:
        for row in csv.DictReader(f):
            term_df[row["term"]] = int(
                row["content_df"] or 0
            )

    qid_priority = {}

    with SOURCE.open(
        encoding="utf-8-sig", newline=""
    ) as f:
        for row in csv.DictReader(f):
            qid = row["qid"]

            if not re.fullmatch(r"Q[1-9]\d*", qid):
                continue

            priority = (
                term_df.get(row["term"], 0),
                -int(row["search_rank"] or 999),
            )

            if (
                qid not in qid_priority
                or priority > qid_priority[qid]
            ):
                qid_priority[qid] = priority

    return sorted(
        qid_priority,
        key=lambda q: (
            -qid_priority[q][0],
            -qid_priority[q][1],
            q
        )
    )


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
                (
                    dt - datetime.now(timezone.utc)
                ).total_seconds()
            )
        except (TypeError, ValueError, OverflowError):
            return fallback


def request_entities(qids):
    params = {
        "action": "wbgetentities",
        "ids": "|".join(qids),
        "props": (
            "info|labels|aliases|descriptions|"
            "claims|sitelinks"
        ),
        "languages": "ko|en",
        "sitefilter": "kowiki|enwiki",
        "redirects": "yes",
        "format": "json",
        "maxlag": 5,
    }

    url = API + "?" + urllib.parse.urlencode(params)

    for attempt in range(5):
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": (
                    "ContentExplorationCapstone/0.3 "
                    f"({CONTACT})"
                ),
                "Accept": "application/json",
            },
        )

        try:
            with urllib.request.urlopen(
                request, timeout=90
            ) as response:

                data = json.load(response)
                headers = response.headers

            error = data.get("error")

            if error:
                code = error.get("code")

                if code == "maxlag":
                    wait = retry_seconds(
                        headers.get("Retry-After"),
                        max(10, 10 * 2 ** attempt)
                    )

                    print(
                        f"[MAXLAG] {wait:.0f}초 대기",
                        flush=True
                    )

                    time.sleep(wait)
                    continue

                raise StopCollection(
                    f"API error: {error}"
                )

            if not isinstance(
                data.get("entities"), dict
            ):
                raise StopCollection(
                    "entities 필드 누락"
                )

            if data.get("warnings"):
                print(
                    "[API WARNING]",
                    data["warnings"],
                    flush=True
                )

            return data

        except urllib.error.HTTPError as exc:
            if exc.code == 429 or 500 <= exc.code < 600:
                wait = retry_seconds(
                    exc.headers.get("Retry-After"),
                    max(10, 10 * 2 ** attempt)
                )

                print(
                    f"[HTTP {exc.code}] "
                    f"{wait:.0f}초 대기",
                    flush=True
                )

                time.sleep(wait)
                continue

            raise StopCollection(
                f"HTTP {exc.code}"
            ) from exc

        except (urllib.error.URLError, TimeoutError) as exc:
            wait = max(10, 10 * 2 ** attempt)

            print(
                f"[NETWORK] {exc} | {wait}초 대기",
                flush=True
            )

            time.sleep(wait)

    raise StopCollection("최대 재시도 초과")


def parse_response(batch, data):
    entities = data["entities"]

    redirects = {
        r["from"]: r["to"]
        for r in data.get("redirects", [])
        if "from" in r and "to" in r
    }

    records = []
    errors = []

    for qid in batch:
        resolved = qid
        seen = set()

        while resolved in redirects:
            if resolved in seen:
                break

            seen.add(resolved)
            resolved = redirects[resolved]

        entity = (
            entities.get(resolved)
            or entities.get(qid)
        )

        if entity is None:
            errors.append({
                "qid": qid,
                "status": "unresolved_response",
                "saved_at": now(),
            })
            continue

        if "missing" in entity:
            records.append({
                "qid": qid,
                "resolved_qid": resolved,
                "status": "missing",
                "saved_at": now(),
                "version": VERSION,
            })
            continue

        if not entity.get("id") or "claims" not in entity:
            errors.append({
                "qid": qid,
                "status": "incomplete_response",
                "saved_at": now(),
            })
            continue

        records.append({
            "qid": qid,
            "resolved_qid": entity["id"],
            "status": "success",
            "saved_at": now(),
            "version": VERSION,
            "lastrevid": entity.get("lastrevid"),
            "entity": entity,
        })

    return records, errors


def report(targets, cache):
    counts = Counter(
        cache.get(qid, {}).get("status", "pending")
        for qid in targets
    )

    print("\n=== 전체 상세 정보 수집 현황 ===")
    print(f"대상: {len(targets):,}")
    print(f"성공: {counts['success']:,}")
    print(f"삭제/존재하지 않음: {counts['missing']:,}")
    print(f"미수집: {counts['pending']:,}")


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--limit", type=int, default=0
    )
    parser.add_argument(
        "--delay", type=float, default=2.0
    )
    parser.add_argument(
        "--batch-size", type=int, default=BATCH_SIZE
    )
    parser.add_argument(
        "--dry-run", action="store_true"
    )

    args = parser.parse_args()

    if args.delay < 1:
        parser.error("delay는 1초 이상")

    if not 1 <= args.batch_size <= 50:
        parser.error("batch-size는 1~50")

    if args.limit < 0:
        parser.error("limit는 0 이상")

    targets = load_targets()

    legacy = load_cache(LEGACY_CACHE)
    current = load_cache(CACHE)

    cache = {**legacy, **current}

    pending = [
        qid for qid in targets
        if qid not in cache
    ]

    print(f"전체 대상: {len(targets):,}")
    print(f"기존 상세 캐시: {len(legacy):,}")
    print(f"신규 상세 캐시: {len(current):,}")
    print(f"미수집 대상: {len(pending):,}")

    if args.limit:
        pending = pending[:args.limit]

    batches = [
        pending[i:i + args.batch_size]
        for i in range(
            0, len(pending), args.batch_size
        )
    ]

    print(f"이번 실행 대상: {len(pending):,}")
    print(f"이번 실행 배치: {len(batches):,}")

    if args.dry_run:
        print("DRY RUN: API 호출 및 파일 변경 없음")
        return

    if not CONTACT:
        raise RuntimeError(
            ".env에 WIKIMEDIA_CONTACT가 없습니다."
        )

    OUT.mkdir(parents=True, exist_ok=True)

    started = time.monotonic()

    try:
        for i, batch in enumerate(batches, 1):
            batch_started = time.monotonic()

            data = request_entities(batch)

            records, errors = parse_response(
                batch, data
            )

            append_records(CACHE, records)

            if errors:
                append_records(ERRORS, errors)

            for r in records:
                cache[r["qid"]] = r

            counts = Counter(
                r["status"] for r in records
            )

            print(
                f"[{i}/{len(batches)}] "
                f"성공={counts['success']} "
                f"missing={counts['missing']} "
                f"error={len(errors)} "
                f"| 응답 및 저장 "
                f"{time.monotonic()-batch_started:.1f}초",
                flush=True
            )

            if i < len(batches):
                time.sleep(args.delay)

    except KeyboardInterrupt:
        print("\n[중단] 완료된 캐시는 보존됩니다.")

    except StopCollection as exc:
        print(f"\n[수집 중단] {exc}")

        append_records(ERRORS, [{
            "status": "collection_stopped",
            "error": str(exc),
            "saved_at": now(),
        }])

    finally:
        report(targets, cache)

        print(
            f"실행 시간: "
            f"{(time.monotonic()-started)/60:.1f}분"
        )

        print(f"저장 위치: {CACHE}")
        print("DB 변경 없음")


if __name__ == "__main__":
    main()
