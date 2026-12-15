#!/usr/bin/env python3

"""Historical event review - SOMSOM batch runner."""

import argparse
import hashlib
import json
import time
import runpy
import fcntl

from pathlib import Path
from datetime import datetime, timezone
from collections import Counter

from dotenv import dotenv_values
from openai import OpenAI


ROOT = Path(__file__).resolve().parents[2]

SOURCE = (
    ROOT
    / "data/enrichment/era_enrichment"
    / "25_setting_backfill_v1/review"
)

OUT = SOURCE / "luna"

PROMPT_PATH = SOURCE / "evaluation_prompt.txt"
PLAN_PATH = SOURCE / "review_plan.json"

MODEL = "gpt-6-luna"
REASONING_EFFORT = "low"
MAX_OUTPUT_TOKENS = 16000

VERSION = "event-review-structured-compact-v1"

LABELS = {
    "YES",
    "NO",
    "UNCERTAIN",
}

TAGS = {
    "DIRECT_SUBJECT",
    "HISTORICAL_SETTING",
    "CAUSE_CONTEXT",
    "AFTERMATH",
    "SOCIAL_IMPACT",
    "ANALYTICAL",
    "RELATED",
    "INCIDENTAL",
    "BIBLIOGRAPHIC_NOISE",
    "POLYSEMY",
    "WRONG_EVENT",
    "INSUFFICIENT_EVIDENCE",
}


# ==================================================
# 1. 기존 실행기의 공통 함수 재사용
# ==================================================

legacy = runpy.run_path(
    str(
        ROOT
        / "build_relations/serving"
        / "20_h_9_somsom_review_compact.py"
    )
)

read_json = legacy["read_json"]
save_json = legacy["save_json"]
sha256 = legacy["sha256"]
now = legacy["now"]


def require(condition, message):

    if not condition:
        raise RuntimeError(message)


def text_sha256(value):

    return hashlib.sha256(
        value.encode("utf-8")
    ).hexdigest()


# ==================================================
# 2. 입력 및 실행 계획 검증
# ==================================================

def validate_input(rows):

    require(
        isinstance(rows, list) and bool(rows),
        "입력 배열 오류"
    )

    ids = []

    for row in rows:

        require(
            set(row) == {
                "review_id",
                "target",
                "content",
            },
            "블라인드 입력 형식 불일치"
        )

        require(
            isinstance(row["review_id"], str)
            and bool(row["review_id"].strip()),
            "잘못된 review_id"
        )

        require(
            isinstance(row["target"], dict)
            and isinstance(row["content"], dict),
            "입력 대상 형식 오류"
        )

        require(
            row["target"]["target_type"]
            in {"EVENT", "PERIOD"},
            "잘못된 평가 대상 유형"
        )

        ids.append(row["review_id"])

    require(
        len(ids) == len(set(ids)),
        "입력 ID 중복"
    )

    return ids


def prepare():

    plan = read_json(PLAN_PATH)

    require(
        plan["pending_count"] == 3160,
        "평가 대상 수 변경"
    )

    require(
        sha256(PROMPT_PATH)
        == plan["prompt_sha256"],
        "프롬프트 해시 불일치"
    )

    require(
        sha256(SOURCE / "review_targets.json")
        == plan["targets_sha256"],
        "평가 대상 정의 변경"
    )

    require(
        sha256(SOURCE / "review_index.jsonl")
        == plan["index_sha256"],
        "리뷰 인덱스 변경"
    )

    batches = plan["batches"]["luna"]

    require(
        len(batches) == 264,
        "배치 수 변경"
    )

    all_ids = []

    for batch in batches:

        path = (
            SOURCE / "blind"
            / batch["filename"]
        )

        require(
            sha256(path) == batch["sha256"],
            f"배치 해시 불일치: {path.name}"
        )

        rows = read_json(path)

        ids = validate_input(rows)

        require(
            ids == batch["review_ids"],
            "배치 ID 불일치"
        )

        require(
            len(rows) == batch["count"],
            "배치 행 수 불일치"
        )

        all_ids.extend(ids)

    index = [

        json.loads(line)

        for line in (
            SOURCE / "review_index.jsonl"
        ).read_text(
            encoding="utf-8"
        ).splitlines()

        if line.strip()

    ]

    index_ids = [
        r["review_id"] for r in index
    ]

    require(
        len(all_ids)
        == len(set(all_ids))
        == len(index_ids)
        == 3160,
        "전체 평가 ID 검증 실패"
    )

    require(
        set(all_ids) == set(index_ids),
        "리뷰 인덱스와 배치 불일치"
    )

    prompt = PROMPT_PATH.read_text(
        encoding="utf-8"
    ).strip()

    api_prompt = prompt + (
        "\n\n[API 출력 형식 우선 규칙]\n"
        "JSON 배열 대신 최상위 객체의 "
        "judgments 배열에 결과를 넣으세요. "
        "입력 ID마다 정확히 한 행을 생성하고 "
        "입력 순서를 유지하세요."
    )

    execution_plan = {

        "version": VERSION,

        "model": MODEL,

        "provider": "SOMSOM",

        "api_type": "chat_completions",

        "reasoning_effort":
            REASONING_EFFORT,

        "max_output_tokens":
            MAX_OUTPUT_TOKENS,

        "review_plan_sha256":
            sha256(PLAN_PATH),

        "prompt_sha256":
            sha256(PROMPT_PATH),

        "api_prompt_sha256":
            text_sha256(api_prompt),

        "script_sha256":
            sha256(Path(__file__)),

        "legacy_script_sha256":
            sha256(
                ROOT
                / "build_relations/serving"
                / "20_h_9_somsom_review_compact.py"
            ),

        "batch_count": len(batches),

        "relation_count": len(all_ids),

        "db_changed": False,

    }

    execution_path = (
        OUT / "execution_plan.json"
    )

    if execution_path.exists():

        require(
            read_json(execution_path)
            == execution_plan,
            "기존 실행 계획과 불일치"
        )

    else:

        save_json(
            execution_path,
            execution_plan
        )

    print("입력 해시 검증 PASS")
    print("전체 평가:", len(all_ids))
    print("배치:", len(batches))
    print("모델:", MODEL)

    return api_prompt, batches


# ==================================================
# 3. Structured Output 스키마
# ==================================================

def build_response_format(ids):

    return {

        "type": "json_schema",

        "json_schema": {

            "name": "historical_event_review",

            "strict": True,

            "schema": {

                "type": "object",

                "properties": {

                    "judgments": {

                        "type": "array",

                        "items": {

                            "type": "object",

                            "properties": {

                                "review_id": {

                                    "type": "string",

                                    "enum": list(ids),

                                },

                                "association": {

                                    "type": "string",

                                    "enum": sorted(LABELS),

                                },

                                "historical_setting": {

                                    "type": "string",

                                    "enum": sorted(LABELS),

                                },

                                "relation_tags": {

                                    "type": "array",

                                    "items": {

                                        "type": "string",

                                        "enum": sorted(TAGS),

                                    },

                                },

                                "reason": {

                                    "type": "string",

                                },

                            },

                            "required": [

                                "review_id",

                                "association",

                                "historical_setting",

                                "relation_tags",

                                "reason",

                            ],

                            "additionalProperties": False,

                        },

                    },

                },

                "required": ["judgments"],

                "additionalProperties": False,

            },

        },

    }


# ==================================================
# 4. 출력 검증
# ==================================================

def validate_output(rows, expected_ids):

    require(
        isinstance(rows, list),
        "출력이 배열이 아님"
    )

    ids = []

    for row in rows:

        require(
            isinstance(row, dict),
            "잘못된 출력 행"
        )

        require(

            set(row) == {

                "review_id",
                "association",
                "historical_setting",
                "relation_tags",
                "reason",

            },

            "출력 컬럼 불일치"
        )

        require(
            row["association"] in LABELS,
            "association 판정 오류"
        )

        require(
            row["historical_setting"] in LABELS,
            "historical_setting 판정 오류"
        )

        tags = row["relation_tags"]

        require(

            isinstance(tags, list)

            and all(
                isinstance(tag, str)
                and tag in TAGS
                for tag in tags
            ),

            "관계 태그 오류"
        )

        require(

            isinstance(row["reason"], str)

            and bool(row["reason"].strip()),

            "판정 이유 누락"
        )

        ids.append(row["review_id"])

    require(
        len(ids) == len(set(ids)),
        "출력 ID 중복"
    )

    require(
        ids == expected_ids,
        "출력 ID 또는 순서 불일치"
    )

    return rows


# ==================================================
# 5. 단일 배치 실행
# ==================================================

def run_batch(client, api_prompt, batch):

    path = (
        SOURCE / "blind"
        / batch["filename"]
    )

    require(
        sha256(path) == batch["sha256"],
        "실행 직전 입력 해시 불일치"
    )

    rows = read_json(path)
    expected_ids = validate_input(rows)

    stem = f"batch_{batch['batch_no']:04d}"

    result_path = (
        OUT / "judgments" / f"{stem}.json"
    )

    raw_path = (
        OUT / "responses" / f"{stem}.json"
    )

    usage_path = (
        OUT / "usage" / f"{stem}.json"
    )

    attempt_path = (
        OUT / "attempts" / f"{stem}.json"
    )

    mapping_path = (
        OUT / "id_mappings" / f"{stem}.json"
    )

    schema_path = (
        OUT / "response_schemas" / f"{stem}.json"
    )

    # 완료된 배치는 API 재호출 없이 재사용.

    if all(
        p.exists()
        for p in [
            result_path,
            raw_path,
            usage_path,
            attempt_path,
            mapping_path,
            schema_path,
        ]
    ):

        usage = read_json(usage_path)

        require(
            usage["output_validated"] is True,
            f"{stem}: 미검증 결과 존재"
        )

        require(
            usage["input_sha256"] == sha256(path),
            f"{stem}: 기존 입력 불일치"
        )

        require(
            usage["prompt_sha256"]
            == sha256(PROMPT_PATH),
            f"{stem}: 기존 프롬프트 불일치"
        )

        require(
            usage["judgments_sha256"]
            == sha256(result_path),
            f"{stem}: 저장 결과 변경"
        )

        require(
            usage["response_sha256"]
            == sha256(raw_path),
            f"{stem}: 원본 응답 변경"
        )

        validate_output(
            read_json(result_path),
            expected_ids
        )

        print(f"[SKIP] {stem}", flush=True)

        return usage

    # 요청 여부가 불확실한 배치를 자동 재호출하지 않음.

    require(

        not any(

            p.exists()

            for p in [

                result_path,
                raw_path,
                usage_path,
                attempt_path,

            ]

        ),

        f"{stem}: 부분 저장 또는 호출 이력 존재. "
        "원본 확인 후 재개 필요."

    )

    compact_rows = [

        {
            **row,
            "review_id": f"{i:02d}"
        }

        for i, row in enumerate(rows, 1)

    ]

    compact_ids = validate_input(
        compact_rows
    )

    mapping = dict(
        zip(compact_ids, expected_ids)
    )

    response_format = (
        build_response_format(compact_ids)
    )

    save_json(mapping_path, {

        "mapping": mapping,

        "api_input": compact_rows,

    })

    save_json(schema_path, {

        "response_format": response_format,

        "api_prompt": api_prompt,

    })

    # 호출 직전에 시도 기록을 저장하여
    # 타임아웃 이후의 중복 결제를 방지.

    save_json(attempt_path, {

        "batch": stem,

        "started_at": now(),

        "input_sha256": sha256(path),

        "prompt_sha256": sha256(PROMPT_PATH),

        "status": "REQUEST_STARTED",

    })

    print(f"\n=== {stem} ===", flush=True)
    print("평가 관계:", len(rows), flush=True)

    started = time.perf_counter()

    response = client.chat.completions.create(

        model=MODEL,

        messages=[

            {
                "role": "system",
                "content": api_prompt,
            },

            {
                "role": "user",
                "content": json.dumps(
                    compact_rows,
                    ensure_ascii=False,
                ),
            },

        ],

        response_format=response_format,

        reasoning_effort=REASONING_EFFORT,

        max_completion_tokens=MAX_OUTPUT_TOKENS,

    )

    elapsed = time.perf_counter() - started

    raw = response.model_dump(mode="json")

    # 파싱 및 검증보다 먼저 원본 저장.

    save_json(raw_path, raw)

    usage = raw.get("usage")

    require(
        isinstance(usage, dict),
        "API 사용량 정보 없음"
    )

    input_tokens = usage.get("prompt_tokens")
    output_tokens = usage.get("completion_tokens")

    require(
        isinstance(input_tokens, int)
        and isinstance(output_tokens, int),
        "토큰 사용량 누락"
    )

    reasoning_tokens = (

        usage.get("completion_tokens_details")
        or {}

    ).get("reasoning_tokens") or 0

    report = {

        "batch": stem,

        "relation_count": len(rows),

        "requested_model": MODEL,

        "response_model": raw.get("model"),

        "response_id": raw.get("id"),

        "input_protocol": "COMPACT_ID_V1",

        "output_protocol": VERSION,

        "prompt_sha256": sha256(PROMPT_PATH),

        "api_prompt_sha256":
            text_sha256(api_prompt),

        "input_sha256": sha256(path),

        "response_sha256": sha256(raw_path),

        "input_tokens": input_tokens,

        "output_tokens": output_tokens,

        "reasoning_tokens": reasoning_tokens,

        "total_tokens":
            input_tokens + output_tokens,

        "elapsed_seconds": round(elapsed, 3),

        "output_validated": False,

        "created_at": now(),

    }

    save_json(usage_path, report)

    require(
        bool(response.choices),
        "API choices 없음"
    )

    choice = response.choices[0]

    require(
        choice.finish_reason == "stop",
        f"API 응답 미완료: {choice.finish_reason}"
    )

    require(
        not getattr(choice.message, "refusal", None),
        "모델 응답 거절"
    )

    content = choice.message.content

    require(
        isinstance(content, str)
        and bool(content.strip()),
        "응답 내용 없음"
    )

    parsed = json.loads(content)

    require(
        isinstance(parsed, dict)
        and set(parsed) == {"judgments"},
        "Structured Output 형식 오류"
    )

    compact_validated = validate_output(
        parsed["judgments"],
        compact_ids
    )

    restored = [

        {
            **row,
            "review_id": mapping[row["review_id"]]
        }

        for row in compact_validated

    ]

    validated = validate_output(
        restored,
        expected_ids
    )

    save_json(result_path, validated)

    report["judgments_sha256"] = (
        sha256(result_path)
    )

    report["output_validated"] = True

    save_json(usage_path, report)

    save_json(attempt_path, {

        **read_json(attempt_path),

        "status": "VALIDATED",

        "response_id": raw.get("id"),

        "completed_at": now(),

    })

    print(

        "Association:",

        dict(Counter(
            r["association"]
            for r in validated
        ))

    )

    print(

        "Historical setting:",

        dict(Counter(
            r["historical_setting"]
            for r in validated
        ))

    )

    print(

        "공동 판정:",

        dict(Counter(

            r["association"]
            + "/"
            + r["historical_setting"]

            for r in validated

        ))

    )

    print("입력 토큰:", input_tokens)
    print("출력 토큰:", output_tokens)
    print("추론 토큰:", reasoning_tokens)
    print("전체 토큰:", report["total_tokens"])
    print("소요 시간:", round(elapsed, 2))
    print("=== VALIDATION PASSED ===", flush=True)

    return report


# ==================================================
# 6. 전체 진행 상황 기록
# ==================================================

def save_progress(batches):

    completed = []

    for batch in batches:

        stem = f"batch_{batch['batch_no']:04d}"

        path = (
            OUT / "usage" / f"{stem}.json"
        )

        if not path.exists():
            continue

        usage = read_json(path)

        if usage["output_validated"] is True:

            completed.append(usage)

    completed_rows = sum(
        r["relation_count"]
        for r in completed
    )

    progress = {

        "updated_at": now(),

        "total_batches": len(batches),

        "completed_batches": len(completed),

        "pending_batches":
            len(batches) - len(completed),

        "total_relations": 3160,

        "completed_relations": completed_rows,

        "pending_relations":
            3160 - completed_rows,

        "input_tokens": sum(
            r["input_tokens"]
            for r in completed
        ),

        "output_tokens": sum(
            r["output_tokens"]
            for r in completed
        ),

        "reasoning_tokens": sum(
            r["reasoning_tokens"]
            for r in completed
        ),

        "total_tokens": sum(
            r["total_tokens"]
            for r in completed
        ),

        "db_changed": False,

    }

    save_json(
        OUT / "progress.json",
        progress
    )

    print("\n=== 누적 진행 ===")

    print(json.dumps(

        progress,

        ensure_ascii=False,

        indent=2

    ), flush=True)


# ==================================================
# 7. 실행 제어
# ==================================================

def main():

    parser = argparse.ArgumentParser()

    group = parser.add_mutually_exclusive_group()

    group.add_argument(
        "--batch",
        type=int,
        choices=range(1, 265),
    )

    group.add_argument(
        "--all",
        action="store_true",
    )

    parser.add_argument(
        "--execute",
        action="store_true",
    )

    args = parser.parse_args()

    if args.execute and not (
        args.all or args.batch is not None
    ):

        parser.error(
            "--all 또는 --batch 지정 필요"
        )

    OUT.mkdir(
        parents=True,
        exist_ok=True
    )

    # 동일 실행기의 중복 프로세스 방지.

    with (OUT / "runner.lock").open("a") as lock:

        fcntl.flock(
            lock,
            fcntl.LOCK_EX | fcntl.LOCK_NB
        )

        api_prompt, batches = prepare()

        if not args.execute:

            print("\nDRY RUN")
            print("API 호출 없음")
            print("DB 변경 없음")

            return

        env = dotenv_values(
            ROOT / ".env"
        )

        client = OpenAI(

            api_key=env["SOMSOM_API_KEY"],

            base_url=env["SOMSOM_BASE_URL"],

            timeout=300.0,

            max_retries=0,

        )

        selected = (

            batches

            if args.all

            else [

                b for b in batches

                if b["batch_no"] == args.batch

            ]

        )

        try:

            for batch in selected:

                run_batch(
                    client,
                    api_prompt,
                    batch
                )

                save_progress(batches)

                time.sleep(1)

        finally:

            save_progress(batches)

            client.close()

        print("DB 변경 없음")


if __name__ == "__main__":
    main()