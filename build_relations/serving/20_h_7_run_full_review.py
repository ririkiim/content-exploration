#!/usr/bin/env python3

"""전체 개념 관계 Luna 검증 및 중단 후 재개."""

import argparse
import hashlib
import importlib.util
import json
import time
import fcntl

from pathlib import Path
from datetime import datetime, timezone
from collections import Counter

from dotenv import dotenv_values
from openai import OpenAI, RateLimitError


ROOT = Path(__file__).resolve().parents[2]

SERVING = ROOT / "build_relations/serving"

OUT = (
    SERVING
    / "results/relation_review_full_v1"
)

PROMPT_PATH = (
    SERVING
    / "prompts/concept_relation_review_v1.txt"
)

ENGINE_PATH = (
    SERVING
    / "20_h_9_somsom_review_compact.py"
)

PLAN_PATH = OUT / "plan.json"

MANIFEST_PATH = OUT / "batch_manifest.jsonl"

SNAPSHOT_PATH = OUT / "relations_snapshot.jsonl"

REUSED_PATH = OUT / "reused_judgments.jsonl"

HOLDOUT_PATH = OUT / "holdout_manifest.jsonl"

INFLIGHT_PATH = OUT / "inflight.json"

LOCK_PATH = OUT / "execution.lock"

PROGRESS_PATH = OUT / "progress.json"

DELAY = 1.0


def now():
    return datetime.now(
        timezone.utc
    ).isoformat()


def sha256(path):
    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


def read_json(path):
    return json.loads(
        path.read_text(encoding="utf-8")
    )


def read_jsonl(path):
    with path.open(encoding="utf-8") as f:
        return [
            json.loads(line)
            for line in f
            if line.strip()
        ]


def save_json(path, data):

    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    tmp = path.with_suffix(
        path.suffix + ".tmp"
    )

    tmp.write_text(
        json.dumps(
            data,
            ensure_ascii=False,
            indent=2,
        ) + "\n",
        encoding="utf-8",
    )

    tmp.replace(path)


# ==================================================
# 1. 기존 API 실행 엔진 재사용
# ==================================================

def load_engine(plan):

    spec = importlib.util.spec_from_file_location(
        "somsom_review_engine",
        ENGINE_PATH,
    )

    engine = importlib.util.module_from_spec(
        spec
    )

    spec.loader.exec_module(engine)

    # 실행 조건 검증

    assert engine.MODEL == plan["model"]

    assert (
        engine.REASONING_EFFORT
        == plan["reasoning_effort"]
    )

    assert (
        engine.MAX_OUTPUT_TOKENS
        == plan["max_output_tokens"]
    )

    # 전체 검증 결과 디렉터리 사용

    engine.OUT = OUT

    return engine


# ==================================================
# 2. 실행 계획 및 입력 무결성 검사
# ==================================================

def validate_plan():

    plan = read_json(PLAN_PATH)

    expected_files = {

        PROMPT_PATH:
            plan["prompt_sha256"],

        SNAPSHOT_PATH:
            plan["snapshot_sha256"],

        MANIFEST_PATH:
            plan["batch_manifest_sha256"],

        REUSED_PATH:
            plan["reused_judgments_sha256"],

        HOLDOUT_PATH:
            plan["holdout_manifest_sha256"],

    }

    for path, expected in expected_files.items():

        if sha256(path) != expected:
            raise RuntimeError(
                f"파일 해시 불일치: {path.name}"
            )

    assert plan["provider"] == "SOMSOM"

    assert plan["api_type"] == "chat_completions"

    assert plan["model"] == "gpt-6-luna"

    assert plan["total_relations"] == 42886

    assert plan["pending_relations"] == 42666

    assert plan["batch_count"] == 854

    manifest = read_jsonl(MANIFEST_PATH)

    assert len(manifest) == plan["batch_count"]

    all_ids = []

    for i, batch in enumerate(manifest, 1):

        assert batch["batch_no"] == i

        path = (
            OUT / "blind"
            / batch["filename"]
        )

        if sha256(path) != batch["sha256"]:
            raise RuntimeError(
                f"배치 해시 불일치: {path.name}"
            )

        rows = read_json(path)

        ids = [
            row["review_id"]
            for row in rows
        ]

        assert ids == batch["review_ids"]

        assert len(ids) == batch["relation_count"]

        all_ids.extend(ids)

    assert len(all_ids) == 42666

    assert len(set(all_ids)) == 42666

    print("=== 실행 계획 검증 완료 ===")

    print("모델:", plan["model"])

    print("전체 배치:", len(manifest))

    print("신규 평가 관계:", len(all_ids))

    print("프롬프트 및 입력 해시 일치")

    return plan, manifest


# ==================================================
# 3. 완료된 배치 확인
# ==================================================

def batch_paths(batch):

    stem = Path(
        batch["filename"]
    ).stem.removeprefix("blind_")

    return {

        "judgment":
            OUT / "judgments" / f"{stem}.json",

        "response":
            OUT / "responses" / f"{stem}.json",

        "usage":
            OUT / "usage" / f"{stem}.json",

    }


def completed_report(
    engine,
    plan,
    batch,
):

    paths = batch_paths(batch)

    exists = [
        path.exists()
        for path in paths.values()
    ]

    if not any(exists):
        return None

    if not all(exists):
        raise RuntimeError(
            f"부분 저장 배치 발견: "
            f"{batch['filename']}"
        )

    report = read_json(
        paths["usage"]
    )

    if not report["output_validated"]:
        raise RuntimeError(
            f"검증 미완료 배치: "
            f"{batch['filename']}"
        )

    assert (
        report["prompt_sha256"]
        == plan["prompt_sha256"]
    )

    assert (
        report["input_sha256"]
        == batch["sha256"]
    )

    assert (
        report["requested_model"]
        == plan["model"]
    )

    assert (
        report["response_model"]
        == plan["model"]
    )

    assert (
        report["relation_count"]
        == batch["relation_count"]
    )

    judgments = read_json(
        paths["judgment"]
    )

    engine.validate_output(
        judgments,
        batch["review_ids"],
    )

    return report


# ==================================================
# 4. 누적 진행률 및 비용 집계
# ==================================================

def progress_summary(
    plan,
    reports,
):

    n = sum(
        r["relation_count"]
        for r in reports
    )

    tokens_in = sum(
        r["input_tokens"]
        for r in reports
    )

    tokens_out = sum(
        r["output_tokens"]
        for r in reports
    )

    cost = sum(
        r["estimated_cost_usd"]
        for r in reports
    )

    elapsed = sum(
        r["elapsed_seconds"]
        for r in reports
    )

    total = plan["pending_relations"]

    # 기존 220개 실측값으로 추정.
    # 학교의 실제 청구 공식은 아님.

    credit_ratio = (
        7.87 / 0.0076652
    )

    estimated_credits = (
        cost * credit_ratio
    )

    return {

        "updated_at": now(),

        "model": plan["model"],

        "completed_batches": len(reports),

        "total_batches":
            plan["batch_count"],

        "completed_new_relations": n,

        "reused_relations":
            plan["reused_relations"],

        "total_reviewed_relations":
            n + plan["reused_relations"],

        "pending_relations": total - n,

        "progress_pct":
            n / total * 100,

        "input_tokens": tokens_in,

        "output_tokens": tokens_out,

        "total_tokens":
            tokens_in + tokens_out,

        "openai_reference_usd": cost,

        "estimated_somsom_credits":
            estimated_credits,

        "projected_total_credits":
            (
                estimated_credits / n * total
                if n else
                plan["estimated_total_credits"]
            ),

        "api_elapsed_seconds": elapsed,

        "credit_estimate_only": True,

        "db_changed": False,

    }


def print_progress(summary):

    print("\n=== 누적 진행 상황 ===")

    print(
        "배치:",
        f'{summary["completed_batches"]}'
        f'/{summary["total_batches"]}',
    )

    print(
        "신규 평가 완료:",
        summary["completed_new_relations"],
    )

    print(
        "남은 관계:",
        summary["pending_relations"],
    )

    print(
        "진행률:",
        f'{summary["progress_pct"]:.2f}%',
    )

    print(
        "누적 토큰:",
        summary["total_tokens"],
    )

    print(
        "누적 예상 학교 크레딧:",
        f'{summary["estimated_somsom_credits"]:.2f}',
    )

    print(
        "전체 예상 학교 크레딧:",
        f'{summary["projected_total_credits"]:.2f}',
    )

    print("DB 변경 없음")


# ==================================================
# 5. API 실행 및 체크포인트
# ==================================================

def execute(args):

    plan, manifest = validate_plan()

    engine = load_engine(plan)

    prompt = PROMPT_PATH.read_text(
        encoding="utf-8"
    ).strip()

    reports = []

    pending = []

    for batch in manifest:

        report = completed_report(
            engine,
            plan,
            batch,
        )

        if report is None:
            pending.append(batch)

        else:
            reports.append(report)

    # 이전 호출 도중 중단된 경우,
    # 완료 여부를 확인하기 전 재호출 금지.

    if INFLIGHT_PATH.exists():

        inflight = read_json(
            INFLIGHT_PATH
        )

        batch = manifest[
            inflight["batch_no"] - 1
        ]

        report = completed_report(
            engine,
            plan,
            batch,
        )

        if report is None:

            print(json.dumps(
                inflight,
                ensure_ascii=False,
                indent=2,
            ))

            raise RuntimeError(
                "미확정 API 호출 존재. "
                "자동 재호출하지 않음."
            )

        INFLIGHT_PATH.unlink()

    summary = progress_summary(
        plan,
        reports,
    )

    save_json(
        PROGRESS_PATH,
        summary,
    )

    print_progress(summary)

    if not pending:
        print("=== 전체 검증 완료 ===")
        return

    if not args.execute:
        print("\nDRY RUN")
        print("API 호출 없음")
        return

    if args.max_batches <= 0:
        raise ValueError(
            "max_batches는 양수여야 함"
        )

    if args.credit_limit <= 0:
        raise ValueError(
            "credit_limit은 양수여야 함"
        )

    env = dotenv_values(
        ROOT / ".env"
    )

    client = OpenAI(

        api_key=env["SOMSOM_API_KEY"],

        base_url=env["SOMSOM_BASE_URL"],

        timeout=300.0,

        max_retries=0,

    )

    executed = 0

    for batch in pending:

        if executed >= args.max_batches:

            print(
                "\n이번 실행 최대 배치 수 도달"
            )

            break

        summary = progress_summary(
            plan,
            reports,
        )

        n = summary[
            "completed_new_relations"
        ]

        spent = summary[
            "estimated_somsom_credits"
        ]

        credits_per_relation = (
            spent / n
            if n
            else
            plan[
                "estimated_credits_per_relation"
            ]
        )

        # 다음 배치의 예상 비용에
        # 50% 여유를 적용함.
        # 실제 학교 과금 한도는 아님.

        next_estimate = (
            credits_per_relation
            * batch["relation_count"]
            * 1.5
        )

        if (
            spent + next_estimate
            > args.credit_limit
        ):

            print(
                "\n누적 예상 크레딧 제한 도달"
            )

            break

        print(
            f"\n=== 전체 배치 "
            f"{batch['batch_no']}/"
            f"{plan['batch_count']} ==="
        )

        path = (
            OUT / "blind"
            / batch["filename"]
        )

        # API 호출 직전 상태 저장

        save_json(
            INFLIGHT_PATH,
            {
                "batch_no": batch["batch_no"],
                "filename": batch["filename"],
                "started_at": now(),
                "input_sha256": batch["sha256"],
            },
        )

        try:

            engine.run_batch(
                client,
                prompt,
                path,
            )

        except RateLimitError as e:

            print("\n=== API 429 오류 ===")

            print("오류 코드:", e.code)

            print("자동 재시도 없음")

            raise

        # 저장된 결과 재검증

        report = completed_report(
            engine,
            plan,
            batch,
        )

        if report is None:
            raise RuntimeError(
                "완료 결과 확인 실패"
            )

        reports.append(report)

        executed += 1

        summary = progress_summary(
            plan,
            reports,
        )

        save_json(
            PROGRESS_PATH,
            summary,
        )

        # 정상 완료한 경우에만
        # 호출 중 상태 제거

        INFLIGHT_PATH.unlink()

        print_progress(summary)

        if executed < args.max_batches:
            time.sleep(DELAY)

    print("\n=== 이번 실행 종료 ===")

    print("신규 완료 배치:", executed)

    print_progress(
        progress_summary(
            plan,
            reports,
        )
    )


# ==================================================
# 6. 실행 옵션 및 중복 실행 방지
# ==================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--execute",
        action="store_true",
    )

    parser.add_argument(
        "--max-batches",
        type=int,
        default=10,
    )

    parser.add_argument(
        "--credit-limit",
        type=float,
        default=30.0,
    )

    args = parser.parse_args()

    OUT.mkdir(
        parents=True,
        exist_ok=True,
    )

    with LOCK_PATH.open("a+") as lock:

        try:

            fcntl.flock(
                lock.fileno(),
                fcntl.LOCK_EX
                | fcntl.LOCK_NB,
            )

        except BlockingIOError:

            raise RuntimeError(
                "다른 전체 평가 프로세스가 실행 중"
            )

        try:

            execute(args)

        finally:

            fcntl.flock(
                lock.fileno(),
                fcntl.LOCK_UN,
            )


if __name__ == "__main__":

    main()