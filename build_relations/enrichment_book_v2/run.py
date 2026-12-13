"""도서 토픽 v2 실행기.

- DB 는 읽기 전용으로만 연다. enrichment 테이블에 쓰지 않는다.
- 결과는 --out/<content_id>/ 아래 파일로만 저장한다.
- 이미 validation.json 이 있는 작품은 건너뛴다 (재시작 가능).

예:
  .venv/bin/python -m build_relations.enrichment_book_v2.run \
      --ids-csv ../content-exploration-exp/book_topic_v2/sample/sample_30.csv \
      --out ../content-exploration-exp/book_topic_v2/runs/sample30_v4 --dry-run
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import shutil
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from .input_builder import INPUT_SCHEMA_VERSION, build_input, load_dsn
from .prompt import OUTPUT_SCHEMA_VERSION, PROMPT_VERSION, build_messages
from .validator import VALIDATOR_VERSION, validate_response

MODEL = "gpt-6-sol"
LOCK = threading.Lock()


def write_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=1, default=str), encoding="utf-8")


def read_ids(args) -> list[int]:
    ids = list(args.ids or [])
    if args.ids_csv:
        with open(args.ids_csv, encoding="utf-8-sig") as f:
            ids += [int(r["content_id"]) for r in csv.DictReader(f)]
    seen, out = set(), []
    for i in ids:
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out


def prepare(dsn: str, ids: list[int], out: Path) -> list[int]:
    ready = []
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        conn.read_only = True
        for cid in ids:
            d = out / str(cid)
            if (d / "validation.json").exists():
                continue
            d.mkdir(parents=True, exist_ok=True)
            payload, audit = build_input(conn, cid)
            conn.rollback()
            write_json(d / "input.json", payload)
            write_json(d / "input_audit.json", audit)
            write_json(d / "request.json", {"model": MODEL, "messages": build_messages(payload)})
            ready.append(cid)
    return ready


MAX_CONSECUTIVE_ERRORS = 5


class QuotaStop(Exception):
    pass


def run_one(cid: int, out: Path, timeout: int) -> dict:
    from build_relations.enrichment_v2.production.oauth_transport import call_oauth

    d = out / str(cid)
    payload = json.loads((d / "input.json").read_text(encoding="utf-8"))
    attempt_dir = d / f"attempt_{dt.datetime.now().strftime('%Y%m%dT%H%M%S%f')}"
    started = time.perf_counter()
    result = call_oauth(d / "request.json", attempt_dir, timeout=timeout)
    response = json.loads(result["raw_text"])
    shutil.copy(attempt_dir / "response.json", d / "response.json")
    validation = validate_response(response, payload)
    validation["elapsed_seconds"] = round(time.perf_counter() - started, 1)
    write_json(d / "validation.json", validation)
    return validation


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ids", type=int, nargs="*")
    ap.add_argument("--ids-csv")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--env-file", type=Path, default=Path(".env"))
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--limit", type=int)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--revalidate", action="store_true",
                    help="LLM 호출 없이 저장된 response.json 을 현재 검증기로 다시 검증")
    args = ap.parse_args()

    ids = read_ids(args)
    if args.limit:
        ids = ids[: args.limit]
    args.out.mkdir(parents=True, exist_ok=True)
    manifest = args.out / "manifest.json"
    if not manifest.exists():
        write_json(manifest, {
            "created_at": dt.datetime.now().isoformat(),
            "model": MODEL, "provider": "chatgpt_oauth",
            "prompt_version": PROMPT_VERSION, "input_schema_version": INPUT_SCHEMA_VERSION,
            "output_schema_version": OUTPUT_SCHEMA_VERSION, "validator_version": VALIDATOR_VERSION,
            "n_ids": len(ids),
        })

    if args.revalidate:
        n = 0
        for d in sorted(p for p in args.out.iterdir() if (p / "response.json").exists()):
            payload = json.loads((d / "input.json").read_text(encoding="utf-8"))
            old = json.loads((d / "validation.json").read_text(encoding="utf-8"))
            v = validate_response(json.loads((d / "response.json").read_text(encoding="utf-8")), payload)
            v["elapsed_seconds"] = old.get("elapsed_seconds")
            write_json(d / "validation.json", v)
            n += 1
        print(f"재검증 {n}건 ({VALIDATOR_VERSION})")
        return

    dsn = load_dsn(args.env_file, "DATABASE_URL")
    ready = prepare(dsn, ids, args.out)
    print(f"대상 {len(ids)}건, 실행 필요 {len(ready)}건")
    if args.dry_run:
        return

    log = args.out / "run_log.jsonl"
    done = failed = streak = 0
    stop = threading.Event()

    def guarded(cid):
        if stop.is_set():
            raise QuotaStop("이전 연속 실패로 중단, 호출하지 않음")
        return run_one(cid, args.out, args.timeout)

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(guarded, cid): cid for cid in ready}
        for fut in as_completed(futures):
            cid = futures[fut]
            if fut.cancelled() or (stop.is_set() and isinstance(fut.exception(), QuotaStop)):
                continue  # 호출하지 않은 작품은 기록하지 않는다 (다음 실행에서 그대로 재시도)
            try:
                v = fut.result()
                done += 1
                row = {"content_id": cid, "status": "OK", "n_topics": v["n_topics"],
                       "n_passed": v["n_passed"], "n_support_only": v["n_support_only"],
                       "n_held": v["n_held"], "elapsed": v["elapsed_seconds"]}
                streak = 0
            except Exception as e:  # 작품 단위 실패는 기록하고 계속
                failed += 1
                streak += 1
                if streak >= MAX_CONSECUTIVE_ERRORS and not stop.is_set():
                    stop.set()
                    for f in futures:
                        f.cancel()
                    print(f"연속 실패 {streak}건: 토큰 한도나 OAuth 문제로 보고 중단합니다. "
                          "실패·미실행 작품은 validation.json 이 없어 다음 실행 때 그대로 재시도됩니다.", flush=True)
                row = {"content_id": cid, "status": "ERROR", "error": f"{type(e).__name__}: {e}",
                       "trace": traceback.format_exc()[-800:]}
            row["at"] = dt.datetime.now().isoformat(timespec="seconds")
            with LOCK, log.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
            print(f"[{done + failed}/{len(ready)}] {cid} {row['status']} "
                  f"{row.get('n_passed', '')}/{row.get('n_topics', '')} {row.get('error', '')}", flush=True)
    print(f"완료 {done}, 실패 {failed}")
    if stop.is_set():
        sys.exit(3)
    sys.exit(1 if failed and not done else 0)


if __name__ == "__main__":
    main()
