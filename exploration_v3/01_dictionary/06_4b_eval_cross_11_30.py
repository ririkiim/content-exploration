#!/usr/bin/env python3
"""STEP 06-2B: dictionary_v2.eval_sample_v2 -> OpenAI 평가 -> 로컬 결과.

DB는 SELECT만 수행. 원본 응답, 실패, 판정은 outputs/step06_2 에 저장.
안전 실행: --dry-run (기본), --run --max-new 5, --run --max-new 515,
          --run --include-repeats --max-new 26
"""

import argparse
import csv
import hashlib
import importlib
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import psycopg
from dotenv import load_dotenv
from openai import OpenAI, AuthenticationError, PermissionDeniedError, BadRequestError, NotFoundError

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
P = importlib.import_module("06_2b_prompt")
OUT = ROOT / "outputs" / "step06_4_cross_11_30"
LABELS_PATH = OUT / "labels.jsonl"
RAW_PATH = OUT / "raw_responses.jsonl"
FAILURES_PATH = OUT / "failures.jsonl"
EXPORT_PATH = OUT / "eval_labels.csv"
CONFIG_PATH = OUT / "run_config.json"
SAMPLE_PATH = OUT / "sample_manifest.json"
CONTEXT_PATH = OUT / "context_manifest.json"
SEED = "eval_cross_11_30_v1"
REPEATS = 0
MAX_OUTPUT_TOKENS = 12000
DIRECTION_REVERSE = {
    "BROADER": "NARROWER", "NARROWER": "BROADER",
    "PART_OF": "HAS_PART", "HAS_PART": "PART_OF",
}
OUTPUT_FIELDS = [
    "sample_id", "relation_label", "relation_kind", "label_confidence",
    "label_reason", "sense_dependent", "sense_reason",
]


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def append_jsonl(path, records):
    with path.open("a", encoding="utf-8") as fp:
        for record in records:
            fp.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        fp.flush()
        os.fsync(fp.fileno())


def load_env():
    env_path = None
    for directory in (ROOT, *ROOT.parents):
        candidate = directory / ".env"
        if candidate.is_file():
            load_dotenv(candidate, override=False)
            env_path = candidate
            break
    dsn = os.getenv("PG_DSN") or os.getenv("DATABASE_URL")
    if not dsn:
        raise RuntimeError("PG_DSN 또는 DATABASE_URL이 없습니다 (.env 확인)")
    return dsn, env_path


def fetch_samples(dsn):
    # READ ONLY 트랜잭션. 표본 원본 테이블은 건드리지 않음.
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("""
                SELECT 'JC1130_' || LPAD(sample_no::text, 3, '0') AS sample_id,
                       'JINA_CROSS_4_10' AS stratum,
                       concept_a, concept_b,
                       label_a, label_b,
                       label_a AS presented_a,
                       label_b AS presented_b
                FROM dictionary_v2.eval_jina_cross_11_30_sample
                ORDER BY sample_no
            """)
            rows = cur.fetchall()
    if len(rows) != 50 or len(set(r[0] for r in rows)) != 50:
        raise RuntimeError(f"표본 수/고유성 오류: {len(rows)} (520 기대)")
    result = []
    for sid, stratum, ca, cb, la, lb, a, b in rows:
        if (a, b) == (la, lb):
            flipped = False
        elif (a, b) == (lb, la):
            flipped = True
        else:
            raise RuntimeError(f"표본 방향 확인 실패: {sid}")
        result.append(dict(sample_id=sid, stratum=stratum,
                           concept_a=ca, concept_b=cb,
                           original_a=la, original_b=lb,
                           term_a=a, term_b=b, flipped=flipped))
    return result


def attach_context(samples):
    if not CONTEXT_PATH.is_file():
        raise RuntimeError("맥락 파일 없음. 먼저 uv run python 06_2a_context.py 실행하세요")
    blob = json.loads(CONTEXT_PATH.read_text(encoding="utf-8"))
    entries = blob.get("entries", {})
    if set(entries) != {r["sample_id"] for r in samples}:
        raise RuntimeError("맥락 목록과 50쌍 sample_id 불일치")
    for row in samples:
        ctx = entries[row["sample_id"]]
        if ctx["concept_a"] != row["concept_a"] or ctx["concept_b"] != row["concept_b"]:
            raise RuntimeError(f"맥락 개념 연결 불일치: {row['sample_id']}")
        row["context_a"] = ctx["contexts_a"]
        row["context_b"] = ctx["contexts_b"]
        row["context_status"] = ctx["context_status"]
    return samples, digest(json.dumps(blob, sort_keys=True, ensure_ascii=False))


def make_jobs(samples):
    # 외부 전송 ID는 기존 EV_ ID와 무관해 보이는 해시. 원본과 반복 쌍은 별도 ID.
    # 이 값 자체로는 stratum이나 repeat 여부를 알 수 없음.
    repeats = sorted(samples, key=lambda r: digest(r["sample_id"] + "|repeat_selection|" + SEED))[:REPEATS]
    jobs = []
    for row in samples:
        for is_repeat in (False, True):
            if is_repeat and row not in repeats:
                continue
            stable_key = f'{row["sample_id"]}|{int(is_repeat)}|{SEED}'
            public_id = "K" + digest(stable_key)[:18]
            # 재판정은 A/B도 반전. LLM에는 반복임을 알릴 정보 없음.
            term_a, term_b = ((row["term_b"], row["term_a"])
                              if is_repeat else (row["term_a"], row["term_b"]))
            jobs.append({**row, "public_id": public_id,
                         "is_repeat": is_repeat, "term_a": term_a,
                         "term_b": term_b, "flipped": row["flipped"] ^ is_repeat,
                         "context_a": row["context_b"] if is_repeat ^ row["flipped"] else row["context_a"],
                         "context_b": row["context_a"] if is_repeat ^ row["flipped"] else row["context_b"],
                         "job_key": row["sample_id"] + ("|repeat" if is_repeat else "|main")})
    if len(jobs) != 50 or len({j["public_id"] for j in jobs}) != 50:
        raise RuntimeError("전송 ID 충돌 또는 반복 표본 오류")
    primary = sorted((j for j in jobs if not j["is_repeat"]),
                     key=lambda r: digest(r["public_id"] + "|main_order|" + SEED))
    repeated = sorted((j for j in jobs if j["is_repeat"]),
                      key=lambda r: digest(r["public_id"] + "|repeat_order|" + SEED))
    return primary, repeated


def validate_manifest(samples, primary, repeats, context_hash):
    # 동일 결과 폴더에서 표본/프롬프트/모델 변경 시 이전 판정을 섞지 않도록 차단.
    manifest = {
        "seed": SEED,
        "context_manifest_sha256": context_hash,
        "population_count": len(samples),
        "sample_fingerprint": digest(json.dumps(
            [(r["sample_id"], r["term_a"], r["term_b"], r["stratum"])
             for r in samples], ensure_ascii=False)),
        "job_fingerprint": digest(json.dumps(
            [(r["job_key"], r["public_id"], r["term_a"], r["term_b"])
             for r in primary + repeats], ensure_ascii=False)),
        "model": P.MODEL,
        "reasoning_effort": P.REASONING_EFFORT,
        "prompt_version": P.PROMPT_VERSION,
        "prompt_sha256": P.PROMPT_SHA256,
        "max_output_tokens": MAX_OUTPUT_TOKENS,
    }
    if SAMPLE_PATH.exists():
        old = json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))
        if old != manifest:
            raise RuntimeError("기존 표본/실험 설정과 다릅니다. 이전 결과와 섞지 마세요.")
    else:
        SAMPLE_PATH.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(json.dumps({**manifest, "created_at": now()}, ensure_ascii=False, indent=2), encoding="utf-8")


def schema():
    def enum(values):
        return {"type": "string", "enum": list(values)}
    return {"type": "object", "additionalProperties": False,
            "properties": {"results": {"type": "array", "items": {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "sample_id": {"type": "string"},
                    "relation_label": enum(P.RELATION_LABELS),
                    "relation_kind": enum(P.RELATION_KINDS),
                    "label_confidence": enum(P.CONFIDENCES),
                    "label_reason": {"type": "string"},
                    "sense_dependent": enum(P.SENSE_LABELS),
                    "sense_reason": {"type": "string"},
                }, "required": OUTPUT_FIELDS
            }}}, "required": ["results"]}


def validate_results(data, batch):
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise ValueError("results 배열이 없음")
    rows = data["results"]
    expect = {r["public_id"] for r in batch}
    ids = [r.get("sample_id") for r in rows]
    if len(rows) != len(batch) or len(set(ids)) != len(ids) or set(ids) != expect:
        raise ValueError(f"sample_id 수/목록 불일치: {ids}")
    for row in rows:
        if set(row) != set(OUTPUT_FIELDS):
            raise ValueError("응답 필드 누락/초과")
        if row["relation_label"] not in P.RELATION_LABELS:
            raise ValueError("relation_label 불일치")
        if row["relation_kind"] not in P.RELATION_KINDS:
            raise ValueError("relation_kind 불일치")
        if row["label_confidence"] not in P.CONFIDENCES:
            raise ValueError("label_confidence 불일치")
        if row["sense_dependent"] not in P.SENSE_LABELS:
            raise ValueError("sense_dependent 불일치")
        if (row["relation_label"] == "RELATED") != (row["relation_kind"] != "NONE"):
            raise ValueError("relation_label과 relation_kind 불일치")
        if not row["label_reason"].strip() or not row["sense_reason"].strip():
            raise ValueError("이유 누락")
    return rows


def read_checkpoint(lookup):
    done = {}
    if LABELS_PATH.exists():
        with LABELS_PATH.open(encoding="utf-8") as fp:
            for ln in fp:
                if not ln.strip():
                    continue
                r = json.loads(ln)
                key = r["job_key"]
                if key not in lookup or key in done:
                    raise RuntimeError(f"체크포인트 중복 또는 외부 ID: {key}")
                job = lookup[key]
                if (r["public_id"] != job["public_id"] or
                    r["prompt_sha256"] != P.PROMPT_SHA256 or
                    r["requested_model"] != P.MODEL or
                    r["reasoning_effort"] != P.REASONING_EFFORT):
                    raise RuntimeError(f"체크포인트 설정 불일치: {key}")
                done[key] = r
    return done


def save_response_raw(response, batch, error=None):
    record = {
        "received_at": now(), "status": "received",
        "public_ids": [j["public_id"] for j in batch],
        "response_id": getattr(response, "id", None),
        "actual_model": getattr(response, "model", None),
        "response_status": getattr(response, "status", None),
        "raw_response": response.model_dump(mode="json") if response is not None else None,
        "error": error,
    }
    # 반드시 JSON 파싱 및 판정 검증보다 먼저 기록.
    append_jsonl(RAW_PATH, [record])


def request(client, batch):
    payload = [{"sample_id": j["public_id"],
                "term_a": j["term_a"], "term_b": j["term_b"],
                "contexts_a": j["context_a"], "contexts_b": j["context_b"]}
               for j in batch]
    response = client.responses.create(
        model=P.MODEL,
        reasoning={"effort": P.REASONING_EFFORT},
        instructions=P.SYSTEM_PROMPT,
        input=json.dumps(payload, ensure_ascii=False),
        max_output_tokens=MAX_OUTPUT_TOKENS,
        text={"format": {"type": "json_schema", "name": "keyword_relation_eval",
                          "strict": True, "schema": schema()}},
    )
    save_response_raw(response, batch)  # 실패·incomplete도 원본 보관
    if response.status != "completed":
        raise ValueError(f"API incomplete: {response.status}; {getattr(response, 'incomplete_details', None)}")
    parsed = json.loads(response.output_text)
    return validate_results(parsed, batch), response


def store_labels(rows, response, batch, completed):
    by_id = {j["public_id"]: j for j in batch}
    saved = []
    for r in rows:
        job = by_id[r["sample_id"]]
        # 별도 eval 결과에는 내부 ID와 뒤집힌 원래 방향의 관계를 모두 저장.
        canonical_label = (DIRECTION_REVERSE.get(r["relation_label"], r["relation_label"])
                           if job["flipped"] else r["relation_label"])
        record = {
            "job_key": job["job_key"], "sample_id": job["sample_id"],
            "public_id": job["public_id"], "is_repeat": job["is_repeat"],
            "stratum": job["stratum"], "concept_a": job["concept_a"],
            "concept_b": job["concept_b"], "term_a": job["term_a"], "term_b": job["term_b"],
            "flipped_from_canonical": job["flipped"],
            "context_status": job["context_status"],
            "context_count_a": len(job["context_a"]),
            "context_count_b": len(job["context_b"]),
            **{k: v for k, v in r.items() if k != "sample_id"},
            "canonical_relation_label": canonical_label,
            "requested_model": P.MODEL, "actual_model": response.model,
            "reasoning_effort": P.REASONING_EFFORT,
            "prompt_version": P.PROMPT_VERSION, "prompt_sha256": P.PROMPT_SHA256,
            "response_id": response.id, "evaluated_at": now(),
        }
        saved.append(record)
    append_jsonl(LABELS_PATH, saved)
    for item in saved:
        completed[item["job_key"]] = item


def mark_failure(batch, exc, stage):
    append_jsonl(FAILURES_PATH, [{
        "time": now(), "stage": stage,
        "sample_ids": [j["sample_id"] for j in batch],
        "job_keys": [j["job_key"] for j in batch],
        "public_ids": [j["public_id"] for j in batch],
        "error_type": type(exc).__name__, "error": str(exc),
        "status": "FAILED" if len(batch) == 1 else "BATCH_FAILED",
    }])


def process(client, batch, completed):
    # 검증 실패 -> 반으로 나눠 실패 쌍만 고립. API 429 등 -> 제한적으로 재시도.
    for attempt in range(3):
        try:
            rows, response = request(client, batch)
            store_labels(rows, response, batch, completed)
            return
        except (ValueError, json.JSONDecodeError) as exc:
            mark_failure(batch, exc, "validation")
            if len(batch) == 1:
                print(f"FAILED (추후 재실행): {batch[0]['sample_id']}: {exc}", flush=True)
                return
            mid = len(batch) // 2
            process(client, batch[:mid], completed)
            process(client, batch[mid:], completed)
            return
        except (AuthenticationError, PermissionDeniedError, BadRequestError, NotFoundError) as exc:
            mark_failure(batch, exc, "fatal_api_configuration")
            raise RuntimeError(
                "API 모델 접근/파라미터 오류입니다. 모델명, API 권한, 설정을 확인하세요. "
                "자동 재시도하지 않습니다."
            ) from exc
        except Exception as exc:
            mark_failure(batch, exc, f"api_attempt_{attempt + 1}")
            print(f"API 오류 {attempt + 1}/3: {type(exc).__name__}: {exc}", flush=True)
            if attempt == 2:
                if len(batch) > 1:
                    mid = len(batch) // 2
                    process(client, batch[:mid], completed)
                    process(client, batch[mid:], completed)
                return
            time.sleep(min(30, 3 * 2 ** attempt))


def export_csv(completed):
    records = [r for r in completed.values() if not r["is_repeat"]]
    columns = [
        "sample_id", "stratum", "concept_a", "concept_b", "term_a", "term_b",
        "relation_label", "canonical_relation_label", "relation_kind",
        "label_confidence", "label_reason", "sense_dependent", "sense_reason",
        "flipped_from_canonical", "context_status", "context_count_a", "context_count_b",
        "requested_model", "actual_model",
        "reasoning_effort", "prompt_version", "prompt_sha256", "response_id",
    ]
    if not records:
        return
    temp_path = EXPORT_PATH.with_suffix(".csv.tmp")
    with temp_path.open("w", encoding="utf-8-sig", newline="") as fp:
        writer = csv.DictWriter(fp, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(sorted(records, key=lambda r: r["sample_id"]))
    temp_path.replace(EXPORT_PATH)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", action="store_true", help="API 실행. 기본은 DRY RUN")
    parser.add_argument("--max-new", type=int, default=15)
    parser.add_argument("--batch-size", type=int, default=15)
    parser.add_argument("--include-repeats", action="store_true")
    args = parser.parse_args()
    if args.max_new < 0 or not (1 <= args.batch_size <= 20):
        parser.error("--max-new >= 0, --batch-size 1~20 필요")
    OUT.mkdir(parents=True, exist_ok=True)
    dsn, env_path = load_env()
    samples, context_hash = attach_context(fetch_samples(dsn))
    primary, repeats = make_jobs(samples)
    validate_manifest(samples, primary, repeats, context_hash)
    lookup = {j["job_key"]: j for j in primary + repeats}
    completed = read_checkpoint(lookup)
    primary_pending = [j for j in primary if j["job_key"] not in completed and j["context_status"] == "READY"]
    missing = [j for j in primary if j["context_status"] != "READY"]
    repeat_pending = ([j for j in repeats if j["job_key"] not in completed and j["context_status"] == "READY"]
                      if args.include_repeats and not primary_pending else [])
    queue = (primary_pending + repeat_pending)[:args.max_new]
    print(f"ENV: {env_path} | MODEL: {P.MODEL} | reasoning: {P.REASONING_EFFORT}")
    print(f"프롬프트: {P.PROMPT_VERSION}, hash={P.PROMPT_SHA256[:16]}")
    print(f"맥락 준비: {50-len(missing)}/50 | 맥락 누락: {len(missing)} (API 전송 제외)")
    print(f"완료 본평가: {sum(j['job_key'] in completed for j in primary)}/50 | 반복: {0-sum(j['job_key'] not in completed for j in repeats)}/0")
    print(f"이번 실행 목표 {len(queue)}건 | 실제 호출: {args.run}")
    if not args.run or not queue:
        print("DRY RUN 또는 남은 표본 없음: API 호출 없음")
        return
    if not os.getenv("OPENAI_API_KEY"):
        raise RuntimeError("OPENAI_API_KEY가 없습니다")
    client = OpenAI(timeout=240.0, max_retries=0)
    for i in range(0, len(queue), args.batch_size):
        chunk = [j for j in queue[i:i + args.batch_size] if j["job_key"] not in completed]
        if not chunk:
            continue
        process(client, chunk, completed)
        export_csv(completed)
        print(f"진행: {sum(j['job_key'] in completed for j in primary)}/50", flush=True)
    print("실패한 쌍은 다음 실행 때 재시도됩니다. failures.jsonl에서 사유 확인 가능.")


if __name__ == "__main__":
    main()
