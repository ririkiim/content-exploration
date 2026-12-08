import argparse
import fcntl
import hashlib
import json
import sys
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent

sys.path.insert(0, str(
    HERE.parent.parent /
    "enrichment_v2/production"
))

from oauth_transport import call_oauth

MODEL = "gpt-6-sol"
VALIDATOR_VERSION = "identity-review-v2"

DECISIONS = {
    "STRICT_EQUIVALENT",
    "EXPLORATION_EQUIVALENT",
    "RELATED",
    "HIERARCHICAL",
    "POLYSEMY",
    "HOMONYM",
    "INCORRECT",
    "UNCERTAIN"
}

MERGE = {
    "STRICT_EQUIVALENT",
    "EXPLORATION_EQUIVALENT"
}

def dump(obj):
    return json.dumps(
        obj, ensure_ascii=False, sort_keys=True
    )

def digest(obj):
    return hashlib.sha256(
        dump(obj).encode()
    ).hexdigest()

def atomic_save(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(
            obj, ensure_ascii=False, indent=2
        ),
        encoding="utf-8"
    )
    tmp.replace(path)

def validate(raw, jobs):
    data = json.loads(raw)

    if not isinstance(data, dict):
        raise ValueError("Invalid response object")

    results = data.get("results")

    if not isinstance(results, list):
        raise ValueError("Missing results")

    expected = {
        j["job_id"]: j for j in jobs
    }

    seen = set()

    for r in results:
        jid = r["job_id"]

        if jid not in expected or jid in seen:
            raise ValueError("Invalid job ID: " + jid)

        seen.add(jid)

        if r["decision"] not in DECISIONS:
            raise ValueError("Invalid decision")

        if r["confidence"] not in {
            "HIGH", "MEDIUM", "LOW"
        }:
            raise ValueError("Invalid confidence")

        if not isinstance(r["reason"], str):
            raise ValueError("Invalid reason")

        allowed = set(
            expected[jid]["concept_ids"]
        )

        groups = r["groups"]

        if not isinstance(groups, list):
            raise ValueError("Invalid groups")

        if groups and r["decision"] not in MERGE:
            r["groups"] = []
            groups = []
            r["reason"] += " [비통합 판정: 그룹 적용 보류]"

        if r["decision"] in MERGE and not groups:
            raise ValueError("Missing merge groups")

        used = set()

        for g in groups:
            ids = g["concept_ids"]

            if not isinstance(ids, list):
                raise ValueError("Invalid concept list")

            ids = set(ids)

            if len(ids) < 2 or not ids <= allowed:
                raise ValueError("Invalid concept IDs")

            if used & ids:
                raise ValueError("Overlapping groups")

            if g["basis"] not in MERGE:
                raise ValueError("Invalid merge basis")

            used.update(ids)

    if seen != set(expected):
        raise ValueError("Missing job results")

    return results

def main():
    p = argparse.ArgumentParser()

    p.add_argument(
        "--prepared", required=True, type=Path
    )
    p.add_argument(
        "--mode",
        choices=["pilot", "all"],
        default="pilot"
    )
    p.add_argument(
        "--max-batches", type=int, default=0
    )
    p.add_argument("--run", action="store_true")
    p.add_argument("--recover-only", action="store_true")
    p.add_argument(
        "--retry-failed", action="store_true"
    )

    args = p.parse_args()

    prompt = (HERE / "review_prompt.txt").read_text()
    policy = json.loads(
        (HERE / "policy.json").read_text()
    )

    prompt_hash = hashlib.sha256(
        prompt.encode()
    ).hexdigest()

    policy_hash = digest(policy)

    base = args.prepared / "llm_batches"

    manifest = json.loads(
        (base / "manifest.json").read_text()
    )

    files = (
        ["pilot.json"]
        if args.mode == "pilot"
        else [b["file"] for b in manifest["batches"]]
    )

    state = (
        Path.home() /
        "Backups/dictionary-identity/validation"
    )

    cache = state / "cache"
    attempts = state / "attempts"

    cache.mkdir(parents=True, exist_ok=True)
    attempts.mkdir(parents=True, exist_ok=True)

    def cache_key(job, model=MODEL):
        return digest({
            "job": job,
            "model": model,
            "prompt_hash": prompt_hash,
            "policy_hash": policy_hash,
            "validator": VALIDATOR_VERSION
        })

    def cache_path(job):
        own = cache / (cache_key(job, MODEL) + ".json")
        other = cache / (cache_key(job, "gpt-6-luna") + ".json")

        if own.exists():
            return own
        if other.exists():
            return other
        return own

    def cached(job):
        path = cache_path(job)

        if not path.exists():
            return False

        saved = json.loads(path.read_text())

        model = saved["requested_model"]

        if model not in {MODEL, "gpt-6-luna"}:
            raise ValueError("Unknown cached model")

        if (
            saved["cache_key"] != cache_key(job, model)
            or path.stem != cache_key(job, model)
        ):
            raise ValueError("Cache key mismatch")

        validate(
            dump({"results": [saved["result"]]}),
            [job]
        )

        return True

    batches = []

    for filename in files:
        batch = json.loads(
            (base / filename).read_text()
        )

        if batch["prompt_hash"] != prompt_hash:
            raise ValueError("Prompt hash mismatch")

        if batch["policy_hash"] != policy_hash:
            raise ValueError("Policy hash mismatch")

        batches.append(batch)

    with (state / "runner.lock").open("a") as lock:

        try:
            fcntl.flock(
                lock,
                fcntl.LOCK_EX | fcntl.LOCK_NB
            )
        except BlockingIOError:
            sys.exit("다른 사전 검증 실행기 작동 중")

        all_jobs = [
            j for b in batches for j in b["jobs"]
        ]

        pending = sum(
            not cached(j) for j in all_jobs
        )

        print("=== 사전 LLM 검증 ===")
        print("모드:", args.mode)
        print("전체 작업:", len(all_jobs))
        print("캐시 재사용:", len(all_jobs)-pending)
        print("미검증:", pending)

        if not args.run:
            print("DRY RUN / LLM 호출: 0")
            return

        calls = 0
        processed = 0

        for batch in batches:
            jobs = [
                j for j in batch["jobs"]
                if not cached(j)
            ]

            if not jobs:
                continue

            if (
                args.max_batches
                and processed >= args.max_batches
            ):
                break

            request = {
                "model": MODEL,
                "messages": [
                    {
                        "role": "system",
                        "content": prompt
                    },
                    {
                        "role": "user",
                        "content": dump({"jobs": jobs})
                    }
                ]
            }

            request_hash = digest(request)
            parent = attempts / request_hash
            parent.mkdir(exist_ok=True)

            prior = sorted(parent.iterdir())
            raw = None
            response_model = None

            # 저장된 정상 응답이 있다면 재호출 없이 복구
            for old in reversed(prior):
                raw_path = (
                    old / "oauth_response/response_raw.txt"
                )
                json_path = (
                    old / "oauth_response/response.json"
                )

                if not (
                    raw_path.exists()
                    and json_path.exists()
                ):
                    continue

                try:
                    candidate = raw_path.read_text()

                    if json.loads(candidate) != json.loads(
                        json_path.read_text()
                    ):
                        continue

                    validate(candidate, jobs)
                    raw = candidate
                    print("기존 응답 복구: PASS")
                    break

                except (ValueError, KeyError, TypeError):
                    continue

            if raw is None:
                if args.recover_only:
                    raise RuntimeError("복구 가능한 응답 없음: LLM 재호출 차단")
                if prior and not args.retry_failed:
                    raise RuntimeError(
                        "이전 미완료 요청 존재. "
                        "응답 확인 후 --retry-failed 사용"
                    )

                run = parent / uuid.uuid4().hex
                run.mkdir()

                atomic_save(
                    run / "request.json", request
                )

                response = call_oauth(
                    run / "request.json",
                    run / "oauth_response",
                    timeout=300
                )

                calls += 1
                raw = response["raw_text"]
                response_model = response.get(
                    "response_model"
                )

            results = validate(raw, jobs)

            by_id = {
                r["job_id"]: r for r in results
            }

            for job in jobs:
                atomic_save(cache_path(job), {
                    "cache_key": cache_key(job),
                    "job_id": job["job_id"],
                    "requested_model": MODEL,
                    "response_model": response_model,
                    "prompt_hash": prompt_hash,
                    "policy_hash": policy_hash,
                    "validator_version": VALIDATOR_VERSION,
                    "request_hash": request_hash,
                    "validated_at": datetime.now(
                        timezone.utc
                    ).isoformat(),
                    "result": by_id[job["job_id"]]
                })

            processed += 1

            print(
                f"배치 {processed} PASS | "
                f"{len(jobs)}건 | "
                f"LLM 호출 누적 {calls}",
                flush=True
            )

        completed = [
            json.loads(cache_path(j).read_text())
            for j in all_jobs if cached(j)
        ]

        print("\n=== 검증 결과 ===")

        for k, v in Counter(
            r["result"]["decision"]
            for r in completed
        ).most_common():
            print(k, v)

        print("검증 완료:", len(completed))
        print("남은 작업:", len(all_jobs)-len(completed))
        print("이번 호출:", calls)
        print("캐시:", cache)
        print("DB 변경: 없음")

        if args.mode == "pilot":
            print("\n=== 파일럿 상세 ===")
            for r in completed:
                result = r["result"]
                print(
                    result["decision"],
                    "|", result["confidence"],
                    "|", result["reason"]
                )

if __name__ == "__main__":
    main()
