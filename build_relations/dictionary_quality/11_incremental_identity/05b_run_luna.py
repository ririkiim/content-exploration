import argparse
import ast
import fcntl
import hashlib
import json
import os
import runpy
import uuid

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from openai import OpenAI

HERE = Path(__file__).resolve().parent

legacy = runpy.run_path(
    str(HERE / "05_run_review.py")
)

validate = legacy["validate"]
digest = legacy["digest"]
dump = legacy["dump"]
save = legacy["atomic_save"]
VERSION = legacy["VALIDATOR_VERSION"]

MODEL = "gpt-6-luna"
OLD_MODEL = "gpt-6-sol"

STATE = Path.home() / "Backups/dictionary-identity/validation"
CACHE = STATE / "cache"
ATTEMPTS = STATE / "luna_attempts"

prompt = (HERE / "review_prompt.txt").read_text()
policy = json.loads((HERE / "policy.json").read_text())

prompt_hash = hashlib.sha256(prompt.encode()).hexdigest()
policy_hash = digest(policy)

def cache_key(job, model):
    return digest({
        "job": job,
        "model": model,
        "prompt_hash": prompt_hash,
        "policy_hash": policy_hash,
        "validator": VERSION
    })

def cache_path(job, model):
    return CACHE / (cache_key(job, model) + ".json")

def lookup(job):
    for model in (OLD_MODEL, MODEL):
        path = cache_path(job, model)

        if not path.exists():
            continue

        record = json.loads(path.read_text())

        if record["cache_key"] != cache_key(job, model):
            raise ValueError("Cache key mismatch")

        validate(
            dump({"results": [record["result"]]}),
            [job]
        )

        return path, record

    return None

def api_config():
    source = (
        HERE.parent.parent /
        "serving/integration/03_topic_relation/"
        "07_calibrate_luna.py"
    )

    tree = ast.parse(source.read_text())

    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name)
            and t.id == "BASE_URL"
            for t in node.targets
        ):
            base_url = ast.literal_eval(node.value)
            break
    else:
        raise RuntimeError("BASE_URL 확인 필요")

    load_dotenv(Path.cwd() / ".env", override=False)

    key = os.getenv("SOMSOM_API_KEY")

    if not key:
        raise RuntimeError("SOMSOM_API_KEY 환경변수 없음")

    return base_url, key

def normalize_response(raw):
    cleaned = raw.strip()

    if cleaned.startswith("```") and cleaned.endswith("```"):
        cleaned = cleaned.split("\n", 1)[1][:-3].strip()

    # 완성된 JSON 뒤의 불필요한 닫는 괄호만 허용
    data, end = json.JSONDecoder().raw_decode(cleaned)
    suffix = cleaned[end:].strip()

    if suffix:
        if len(suffix) > 4 or not set(suffix) <= {"]", "}"}:
            raise ValueError("Unexpected JSON suffix")

    return dump(data)


def execute(jobs, base_url, key, recover_only=False):
    request = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": dump({"jobs": jobs})}
        ]
    }

    request_hash = digest(request)
    parent = ATTEMPTS / request_hash
    parent.mkdir(parents=True, exist_ok=True)

    results = None
    response_model = None

    # 동일 요청의 저장된 응답부터 복구
    for old in sorted(parent.iterdir(), reverse=True):
        raw_path = old / "response_raw.txt"

        if not raw_path.is_file():
            continue

        try:
            cleaned = normalize_response(raw_path.read_text())
            results = validate(cleaned, jobs)

            meta = old / "response_meta.json"
            if meta.exists():
                response_model = json.loads(
                    meta.read_text()
                ).get("response_model")

            print("기존 Luna 응답 복구: PASS", flush=True)
            break

        except (ValueError, KeyError, TypeError):
            results = None

    if results is None:
        if recover_only:
            raise RuntimeError("복구 가능한 응답 없음")

        run = parent / uuid.uuid4().hex
        run.mkdir()

        save(run / "request.json", request)

        with OpenAI(
            api_key=key,
            base_url=base_url,
            timeout=180.0,
            max_retries=1
        ) as client:
            response = client.chat.completions.create(
                **request
            )

        raw = response.choices[0].message.content

        if not isinstance(raw, str):
            raise ValueError("Empty response")

        response_model = response.model

        (run / "response_raw.txt").write_text(raw)

        save(run / "response_meta.json", {
            "response_model": response_model,
            "finish_reason": response.choices[0].finish_reason
        })

        results = validate(normalize_response(raw), jobs)

    by_id = {r["job_id"]: r for r in results}

    for job in jobs:
        save(cache_path(job, MODEL), {
            "cache_key": cache_key(job, MODEL),
            "job_id": job["job_id"],
            "provider": "somsom_api",
            "requested_model": MODEL,
            "response_model": response_model,
            "prompt_hash": prompt_hash,
            "policy_hash": policy_hash,
            "validator_version": VERSION,
            "request_hash": request_hash,
            "validated_at": datetime.now(
                timezone.utc
            ).isoformat(),
            "result": by_id[job["job_id"]]
        })

    return len(jobs)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--prepared", required=True, type=Path)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--max-batches", type=int, default=0)
    p.add_argument("--run", action="store_true")
    p.add_argument("--recover-only", action="store_true")
    args = p.parse_args()

    if not 1 <= args.workers <= 8:
        raise ValueError("workers must be 1~8")

    CACHE.mkdir(parents=True, exist_ok=True)
    ATTEMPTS.mkdir(parents=True, exist_ok=True)

    base = args.prepared / "llm_batches"

    manifest = json.loads(
        (base / "manifest.json").read_text()
    )

    batches = []

    for entry in manifest["batches"]:
        batch = json.loads(
            (base / entry["file"]).read_text()
        )

        assert batch["prompt_hash"] == prompt_hash
        assert batch["policy_hash"] == policy_hash

        batches.append(batch["jobs"])

    all_jobs = [j for b in batches for j in b]

    assert len({j["job_id"] for j in all_jobs}) == len(all_jobs)

    with (STATE / "runner.lock").open("a") as lock:

        try:
            fcntl.flock(
                lock, fcntl.LOCK_EX | fcntl.LOCK_NB
            )
        except BlockingIOError:
            raise SystemExit("기존 사전 실행기를 먼저 종료하세요")

        pending = [
            [j for j in batch if lookup(j) is None]
            for batch in batches
        ]

        pending = [b for b in pending if b]

        remaining = sum(map(len, pending))

        print("=== Luna 사전 검증 ===")
        print("전체:", len(all_jobs))
        print("기존 캐시:", len(all_jobs) - remaining)
        print("잔여:", remaining)
        print("잔여 배치:", len(pending))
        print("동시 실행:", args.workers)

        if not args.run:
            print("DRY RUN / API 호출: 0")
            return

        base_url, key = (
            (None, None) if args.recover_only
            else api_config()
        )

        if args.max_batches:
            pending = pending[:args.max_batches]

        success = 0
        failed = 0

        with ThreadPoolExecutor(
            max_workers=args.workers
        ) as pool:

            futures = {
                pool.submit(execute, b, base_url, key, args.recover_only): i
                for i, b in enumerate(pending, 1)
            }

            for future in as_completed(futures):
                i = futures[future]

                try:
                    n = future.result()
                    success += n

                    print(
                        f"배치 {i} PASS | {n}건 | "
                        f"이번 완료 {success}건",
                        flush=True
                    )

                except Exception as e:
                    failed += 1

                    print(
                        f"배치 {i} FAIL | "
                        f"{type(e).__name__} | "
                        f"HTTP {getattr(e, 'status_code', '-')}",
                        flush=True
                    )

        records = []
        index = []

        for job in all_jobs:
            found = lookup(job)

            if found:
                path, record = found
                records.append(record)
                index.append({
                    "job_id": job["job_id"],
                    "cache_path": str(path),
                    "model": record["requested_model"]
                })

        save(
            args.prepared / "llm_results_index.json",
            index
        )

        print("\n=== 최종 집계 ===")
        print("모델별:", dict(Counter(
            r["requested_model"] for r in records
        )))
        print("판정별:", dict(Counter(
            r["result"]["decision"] for r in records
        )))
        print("완료:", len(records), "/", len(all_jobs))
        print("잔여:", len(all_jobs) - len(records))
        print("실패 배치:", failed)
        print("DB 변경: 없음")

        if failed:
            raise SystemExit(1)

if __name__ == "__main__":
    main()
