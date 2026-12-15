#!/usr/bin/env python3

"""개념 관계 LLM 검증: 블라인드 보정 및 배치 재개."""

import argparse
import hashlib
import json
import time

from pathlib import Path
from datetime import datetime, timezone
from collections import Counter

from dotenv import dotenv_values
from openai import OpenAI


ROOT = Path(__file__).resolve().parents[2]

BASE = (
    ROOT
    / "build_relations/serving/results"
    / "relation_review_v1"
)

PROMPT_PATH = (
    ROOT
    / "build_relations/serving/prompts"
    / "concept_relation_review_v1.txt"
)

BLIND_DIR = BASE / "blind"

OUT = BASE / "llm_calibration_somsom_v1"

MODEL = "gpt-6-luna"

PROMPT_VERSION = "concept_relation_review_v1"

REASONING_EFFORT = "low"

MAX_OUTPUT_TOKENS = 16000

INPUT_PRICE = 0.10
OUTPUT_PRICE = 0.50

LABELS = {
    "DIRECT",
    "INDIRECT",
    "IRRELEVANT",
    "UNCERTAIN",
}

RISK_TYPES = {
    "NONE",
    "FALSE_MATCH",
    "POLYSEMY",
    "ENTITY_CONFUSION",
    "BROAD_RELATION",
    "RELATION_MISMATCH",
    "OTHER",
}


def now():
    return datetime.now(timezone.utc).isoformat()


def sha256(path):
    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


def read_json(path):
    return json.loads(
        path.read_text(encoding="utf-8")
    )


def save_json(path, data):

    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    temp = path.with_suffix(
        path.suffix + ".tmp"
    )

    temp.write_text(
        json.dumps(
            data,
            ensure_ascii=False,
            indent=2,
        ) + "\n",
        encoding="utf-8",
    )

    temp.replace(path)


# ==================================================
# 1. 입력 데이터 검증
# ==================================================

def validate_input(rows):

    if not isinstance(rows, list):
        raise ValueError("입력이 배열이 아님")

    ids = []

    for row in rows:

        if set(row) != {
            "review_id",
            "relations",
        }:
            raise ValueError(
                "블라인드 입력 컬럼 불일치"
            )

        if not isinstance(
            row["review_id"], str
        ):
            raise ValueError("잘못된 review_id")

        relations = row["relations"]

        if (
            not isinstance(relations, list)
            or not relations
            or not all(
                isinstance(x, str) and x.strip()
                for x in relations
            )
        ):
            raise ValueError("잘못된 relations")

        ids.append(row["review_id"])

    if len(ids) != len(set(ids)):
        raise ValueError("입력 ID 중복")

    return ids


# ==================================================
# 2. 출력 데이터 검증
# ==================================================


def normalize_risk_types(rows):

    if not isinstance(rows, list):
        raise ValueError("출력이 JSON 배열이 아님")

    normalized = []
    repairs = []

    for row in rows:

        if not isinstance(row, dict):
            raise ValueError("출력 행 형식 오류")

        item = dict(row)
        risk = item.get("risk_type")

        if isinstance(risk, str) and risk not in RISK_TYPES:

            repairs.append({
                "review_id": item.get("review_id"),
                "original_risk_type": risk,
                "normalized_risk_type": "OTHER",
                "label": item.get("label"),
                "reason": item.get("reason"),
                "review_required": True,
            })

            item["risk_type"] = "OTHER"

        normalized.append(item)

    return normalized, repairs



def build_response_format(compact_ids):

    return {
        "type": "json_schema",
        "json_schema": {
            "name": "concept_relation_review",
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
                                    "enum": list(compact_ids),
                                },
                                "label": {
                                    "type": "string",
                                    "enum": sorted(LABELS),
                                },
                                "risk_type": {
                                    "type": "string",
                                    "enum": sorted(RISK_TYPES),
                                },
                                "reason": {
                                    "type": "string",
                                },
                            },
                            "required": [
                                "review_id",
                                "label",
                                "risk_type",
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


def validate_output(rows, expected_ids):

    if not isinstance(rows, list):
        raise ValueError(
            "출력이 JSON 배열이 아님"
        )

    ids = []

    for row in rows:

        if set(row) != {
            "review_id",
            "label",
            "risk_type",
            "reason",
        }:
            raise ValueError(
                "출력 컬럼 불일치"
            )

        if row["label"] not in LABELS:
            raise ValueError(
                f"잘못된 label: {row}"
            )

        if row["risk_type"] not in RISK_TYPES:
            raise ValueError(
                f"잘못된 risk_type: {row}"
            )

        if (
            not isinstance(row["reason"], str)
            or not row["reason"].strip()
        ):
            raise ValueError("판정 이유 누락")

        ids.append(row["review_id"])

    if len(ids) != len(set(ids)):
        raise ValueError("출력 ID 중복")

    missing = set(expected_ids) - set(ids)
    extra = set(ids) - set(expected_ids)

    if missing or extra:

        raise ValueError(
            f"ID 불일치: "
            f"missing={sorted(missing)}, "
            f"extra={sorted(extra)}"
        )

    if ids != expected_ids:
        raise ValueError("출력 순서 불일치")

    return rows


# ==================================================
# 3. 실행 계획 고정
# ==================================================

def prepare():

    OUT.mkdir(
        parents=True,
        exist_ok=True,
    )

    prompt = PROMPT_PATH.read_text(
        encoding="utf-8"
    ).strip()

    if not prompt:
        raise ValueError("빈 프롬프트")

    batches = sorted(
        BLIND_DIR.glob(
            "blind_batch_*.json"
        )
    )

    assert len(batches) == 5

    all_ids = []

    for batch in batches:

        rows = read_json(batch)

        all_ids.extend(
            validate_input(rows)
        )

    assert len(all_ids) == 220
    assert len(set(all_ids)) == 220

    plan = {

        "model": MODEL,

        "provider": "SOMSOM",

        "api_type": "chat_completions",

        "prompt_version": PROMPT_VERSION,

        "prompt_sha256":
            sha256(PROMPT_PATH),

        "reasoning_effort":
            REASONING_EFFORT,

        "max_output_tokens":
            MAX_OUTPUT_TOKENS,

        "batch_count": len(batches),

        "relation_count": len(all_ids),

        "batch_sha256": {
            p.name: sha256(p)
            for p in batches
        },

        "pricing_basis": "OPENAI_REFERENCE_ONLY",

        "somsom_actual_pricing_known": False,

        "pricing": {

            "input_per_million_usd":
                INPUT_PRICE,

            "output_per_million_usd":
                OUTPUT_PRICE,

        },

        "blind": True,

        "db_changed": False,

    }

    plan_path = OUT / "plan.json"

    if plan_path.exists():

        if read_json(plan_path) != plan:

            raise RuntimeError(
                "기존 실행 계획과 현재 설정 불일치"
            )

    else:

        save_json(plan_path, plan)

    print("=== 실행 계획 ===")

    print(json.dumps(
        plan,
        ensure_ascii=False,
        indent=2,
    ))

    return prompt, batches


# ==================================================
# 4. API 실행 및 원본 응답 저장
# ==================================================

def run_batch(client, prompt, batch):

    rows = read_json(batch)

    expected_ids = validate_input(rows)

    compact_rows = [
        {
            **row,
            "review_id": f"{i:02d}",
        }
        for i, row in enumerate(rows, 1)
    ]

    compact_ids = validate_input(compact_rows)

    id_mapping = dict(
        zip(compact_ids, expected_ids)
    )

    assert len(id_mapping) == len(rows)

    stem = batch.stem.removeprefix(
        "blind_"
    )

    result_path = (
        OUT / "judgments"
        / f"{stem}.json"
    )

    raw_path = (
        OUT / "responses"
        / f"{stem}.json"
    )

    usage_path = (
        OUT / "usage"
        / f"{stem}.json"
    )

    if (
        result_path.exists()
        and raw_path.exists()
        and usage_path.exists()
    ):

        validate_output(
            read_json(result_path),
            expected_ids,
        )

        print(f"[SKIP] {stem}")

        return read_json(usage_path)

    # 이전 호출 결과가 있으나
    # 검증이 끝나지 않은 경우
    # 자동으로 재호출하지 않음.

    if (
        raw_path.exists()
        or result_path.exists()
        or usage_path.exists()
    ):
        raise RuntimeError(
            f"{stem}: 부분 저장 결과 존재. "
            "원본 확인 필요."
        )

    print(f"\n=== {stem} ===")
    print("평가 관계:", len(rows))
    print("모델:", MODEL)

    response_format = build_response_format(
        compact_ids
    )

    api_prompt = prompt + (
        "\n\n[API 출력 형식 우선 규칙]\n"
        "위 JSON 배열 출력 지시 대신 "
        "최상위 객체의 judgments 배열에 "
        "판정 결과를 넣으세요. "
        "입력 ID마다 정확히 한 행을 생성하고 "
        "입력 순서를 유지하세요."
    )

    schema_path = (
        OUT / "response_schemas"
        / f"{stem}.json"
    )

    schema_path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    save_json(schema_path, {
        "protocol": "STRUCTURED_COMPACT_V2",
        "response_format": response_format,
        "api_prompt": api_prompt,
    })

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

    raw = response.model_dump(
        mode="json"
    )

    # JSON 파싱 실패 시에도
    # API 응답 원본과 사용량 보존

    save_json(raw_path, raw)

    mapping_path = (
        OUT / "id_mappings"
        / f"{stem}.json"
    )

    save_json(mapping_path, {
        "protocol": "COMPACT_ID_V1",
        "mapping": id_mapping,
        "api_input": compact_rows,
    })

    usage = raw.get("usage")

    if (
        not isinstance(usage, dict)
        or usage.get("prompt_tokens") is None
        or usage.get("completion_tokens") is None
    ):
        raise RuntimeError(
            "API 사용량 정보 없음. 원본 응답 확인 필요."
        )

    input_tokens = usage.get(
        "prompt_tokens", 0
    )

    output_tokens = usage.get(
        "completion_tokens", 0
    )

    reasoning_tokens = (
        usage.get(
            "completion_tokens_details"
        ) or {}
    ).get("reasoning_tokens", 0)

    cost = (
        input_tokens * INPUT_PRICE
        + output_tokens * OUTPUT_PRICE
    ) / 1_000_000

    report = {

        "batch": stem,

        "relation_count": len(rows),

        "requested_model": MODEL,

        "input_protocol": "COMPACT_ID_V1",
        "output_protocol": "STRUCTURED_COMPACT_V2",
        "response_schema_file": str(schema_path),

        "id_mapping_file": str(mapping_path),

        "response_model":
            raw.get("model"),

        "response_id":
            raw.get("id"),

        "response_status":
            response.choices[0].finish_reason if response.choices else None,

        "prompt_version":
            PROMPT_VERSION,

        "prompt_sha256":
            sha256(PROMPT_PATH),

        "input_sha256":
            sha256(batch),

        "input_tokens":
            input_tokens,

        "output_tokens":
            output_tokens,

        "reasoning_tokens":
            reasoning_tokens,

        "total_tokens":
            input_tokens + output_tokens,

        "estimated_cost_usd":
            cost,

        "elapsed_seconds":
            round(elapsed, 3),

        "created_at": now(),

        "output_validated": False,

    }

    save_json(usage_path, report)

    if not response.choices:
        raise RuntimeError("API 응답 choices 없음")

    choice = response.choices[0]

    if choice.finish_reason != "stop":
        raise RuntimeError(
            f"API 응답 미완료: {choice.finish_reason}"
        )

    content = choice.message.content

    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("응답 내용 없음")

    parsed_object = json.loads(content.strip())

    if (
        not isinstance(parsed_object, dict)
        or set(parsed_object) != {"judgments"}
    ):
        raise ValueError(
            "Structured Outputs 객체 형식 불일치"
        )

    parsed = parsed_object["judgments"]

    normalized, risk_repairs = normalize_risk_types(
        parsed
    )

    compact_validated = validate_output(
        normalized,
        compact_ids,
    )

    restored = [
        {
            **row,
            "review_id":
                id_mapping[row["review_id"]],
        }
        for row in compact_validated
    ]

    validated = validate_output(
        restored,
        expected_ids,
    )

    if risk_repairs:

        repair_path = (
            OUT / "risk_repairs"
            / f"{stem}.json"
        )

        repair_path.parent.mkdir(
            parents=True,
            exist_ok=True,
        )

        save_json(repair_path, {
            "batch": stem,
            "response_id": raw.get("id"),
            "repairs": [
                {
                    **item,
                    "original_review_id":
                        id_mapping[item["review_id"]],
                }
                for item in risk_repairs
            ],
        })

        print(
            "[WARN] risk_type 검토 필요:",
            len(risk_repairs),
        )

    report["risk_repair_count"] = len(risk_repairs)

    save_json(
        result_path,
        validated,
    )

    report["output_validated"] = True

    save_json(
        usage_path,
        report,
    )

    print("=== 평가 결과 ===")

    print(
        "판정 분포:",
        dict(Counter(
            r["label"] for r in validated
        ))
    )

    print(
        "위험 유형:",
        dict(Counter(
            r["risk_type"] for r in validated
        ))
    )

    print("입력 토큰:", input_tokens)
    print("출력 토큰:", output_tokens)
    print("추론 토큰:", reasoning_tokens)

    print(
        "OpenAI 표준 단가 환산 비용:",
        f"${cost:.6f}"
    )

    print(
        "소요 시간:",
        round(elapsed, 2),
        "초"
    )

    print("저장:", result_path)
    print("=== VALIDATION PASSED ===")

    return report


# ==================================================
# 5. 실행 제어
# ==================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--batch",
        type=int,
        choices=range(1, 6),
    )

    parser.add_argument(
        "--all",
        action="store_true",
    )

    parser.add_argument(
        "--execute",
        action="store_true",
    )

    args = parser.parse_args()

    if args.batch is not None and args.all:
        parser.error(
            "--batch와 --all 동시 사용 불가"
        )

    prompt, batches = prepare()

    if not args.execute:

        print("\nDRY RUN")
        print("API 호출 없음")
        print("DB 변경 없음")

        return

    if not args.all and args.batch is None:
        parser.error(
            "--batch 또는 --all 지정 필요"
        )

    env = dotenv_values(
        ROOT / ".env"
    )

    client = OpenAI(

        api_key=env["SOMSOM_API_KEY"],

        base_url=env["SOMSOM_BASE_URL"],

        timeout=300.0,

        # 초기 보정에서는 자동 재호출에
        # 따른 중복 비용을 방지함.

        max_retries=0,
    )

    selected = (
        batches
        if args.all
        else [batches[args.batch - 1]]
    )

    reports = []

    for batch in selected:

        reports.append(
            run_batch(
                client,
                prompt,
                batch,
            )
        )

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

    print("\n=== 전체 사용량 ===")

    print("관계:", n)
    print("입력 토큰:", tokens_in)
    print("출력 토큰:", tokens_out)

    print(
        "OpenAI 표준 단가 환산 비용:",
        f"${cost:.6f}"
    )

    print(
        "관계당 평균 입력:",
        round(tokens_in / n, 2)
    )

    print(
        "관계당 평균 출력:",
        round(tokens_out / n, 2)
    )

    print(
        "R3 미검증 30,556개 OpenAI 단가 환산 비용:",
        f"${cost / n * 30556:.4f}"
    )

    print("DB 변경 없음")


if __name__ == "__main__":
    main()