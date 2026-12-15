
"""V3.1 의미 토픽 추출 파일럿.

- 기존 V3.1 입력 스냅샷 사용
- 입력 해시 및 키워드 매핑 검증
- 실행 설정 및 원본 응답 보존
- 동일 설정의 성공 결과 재사용
- 여러 작품 순차 실행 지원
- DB 변경 없음
- --run 옵션에서만 API 호출
"""

import argparse
import json
import time

from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .prompt_v31 import (
    SYSTEM_PROMPT,
    USER_PROMPT_TEMPLATE,
    PROMPT_VERSION,
    INPUT_SCHEMA_VERSION,
    OUTPUT_SCHEMA_VERSION,
)

from .input_builder import (
    sha256_json,
    read_json,
    write_json,
)

from .validator import InvalidOutputError

from .validator_v31 import (
    load_keyword_map,
    validate_response,
)

from extract_content_topics import (
    get_client,
    MODEL_NAME,
)


PIPELINE_VERSION = "enrichment-v3.1"

INPUT_DIR = Path(
    "data/enrichment/enrichment_v2/inputs"
)

OUTPUT_DIR = Path(
    "data/enrichment/enrichment_v2/pilots_v31"
)


# ==========================================
# 01. 입력 스냅샷 검증
# ==========================================

def load_input_record(content_id, input_dir):

    folder = input_dir / str(content_id)

    paths = sorted(
        folder.glob("v31_*.json")
    )

    if not paths:
        raise FileNotFoundError(
            f"{content_id}: V3.1 입력 없음"
        )

    if len(paths) != 1:
        raise ValueError(
            f"{content_id}: V3.1 입력 "
            f"{len(paths)}개 발견"
        )

    record = read_json(paths[0])

    if record["content_id"] != content_id:
        raise ValueError(
            "입력 content_id 불일치"
        )

    if record["input_schema_version"] != (
        INPUT_SCHEMA_VERSION
    ):
        raise ValueError(
            "입력 스키마 버전 불일치"
        )

    payload = record["input_payload"]

    if payload.get("content_id") != content_id:
        raise ValueError(
            "payload content_id 불일치"
        )

    if payload.get("task") != (
        "semantic_expansion_v31"
    ):
        raise ValueError(
            "V3.1 task 불일치"
        )

    if payload.get("input_schema_version") != (
        INPUT_SCHEMA_VERSION
    ):
        raise ValueError(
            "payload 스키마 불일치"
        )

    expected_hash = sha256_json({
        "input_schema_version": (
            record["input_schema_version"]
        ),
        "input_payload": payload,
        "source_snapshot": (
            record["source_snapshot"]
        ),
    })

    if expected_hash != record["input_hash"]:
        raise ValueError(
            "입력 해시 검증 실패"
        )

    # V3.1 validator의 실제 매핑 검증 함수 재사용.
    keyword_map = load_keyword_map(record)

    print(
        f"{content_id}: 입력 검증 PASS"
        f" / 키워드 {len(keyword_map)}개"
    )

    return record


# ==========================================
# 02. 실행 설정 생성
# ==========================================

def build_config(model):

    parameters = {
        "response_format": {
            "type": "json_object",
        },
    }

    # 기존 01_run_pilot.py의 정책 유지.
    if not model.startswith("gpt-5.6"):
        parameters["temperature"] = 0.0

    config = {
        "pipeline_version": PIPELINE_VERSION,
        "prompt_version": PROMPT_VERSION,
        "input_schema_version": (
            INPUT_SCHEMA_VERSION
        ),
        "output_schema_version": (
            OUTPUT_SCHEMA_VERSION
        ),
        "model_name": model,
        "system_prompt": SYSTEM_PROMPT,
        "user_prompt_template": (
            USER_PROMPT_TEMPLATE
        ),
        "parameters": parameters,
    }

    config["config_hash"] = sha256_json(
        config
    )

    return config


# ==========================================
# 03. LLM 요청 구성
# ==========================================

def build_request(record, config):

    input_json = json.dumps(
        record["input_payload"],
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
        allow_nan=False,
    )

    user_prompt = config[
        "user_prompt_template"
    ].format(
        input_json=input_json
    )

    request = {
        "model": config["model_name"],

        "messages": [
            {
                "role": "system",
                "content": config[
                    "system_prompt"
                ],
            },
            {
                "role": "user",
                "content": user_prompt,
            },
        ],

        **config["parameters"],
    }

    return request, sha256_json(request)


# ==========================================
# 04. 성공 실행 재사용
# ==========================================

def find_successful_result(
    folder,
    record,
    config,
    request_hash,
):

    if not folder.exists():
        return None

    for path in sorted(
        folder.glob("*/result.json")
    ):

        result = read_json(path)

        if (
            result.get("status") == "SUCCESS"

            and result.get("config_hash")
            == config["config_hash"]

            and result.get("input_hash")
            == record["input_hash"]

            and result.get("keyword_mapping_hash")
            == record["keyword_mapping_hash"]

            and result.get("request_hash")
            == request_hash
        ):

            return path

    return None


# ==========================================
# 05. 파일럿 실행
# ==========================================

def run_pilot(
    record,
    config,
    output_dir,
    execute=False,
):

    content_id = record["content_id"]

    payload = record["input_payload"]

    request, request_hash = (
        build_request(record, config)
    )

    folder = (
        output_dir
        / config["config_hash"]
        / str(content_id)
        / record["input_hash"]
    )

    print(f"\n=== {content_id} / V3.1 ===")

    print("작품:", payload.get("title"))

    print("모델:", config["model_name"])

    print("프롬프트:", PROMPT_VERSION)

    print("입력 해시:", record["input_hash"])

    print(
        "키워드 매핑 해시:",
        record["keyword_mapping_hash"],
    )

    print(
        "설정 해시:",
        config["config_hash"],
    )

    print("요청 해시:", request_hash)

    print(
        "직접 근거 수:",
        sum(
            row["source_role"] == "direct"
            for row in
            record["source_snapshot"].values()
        ),
    )

    print(
        "기존 키워드 수:",
        len(payload["source_keyword_candidates"]),
    )

    if not execute:

        print("DRY RUN: API 호출 없음")

        return "DRY_RUN"

    previous = find_successful_result(
        folder,
        record,
        config,
        request_hash,
    )

    if previous:

        print(
            "기존 성공 결과 재사용:",
            previous,
        )

        return "SKIPPED"

    run_id = (
        datetime.now(timezone.utc)
        .strftime("%Y%m%dT%H%M%SZ")
        + "_"
        + uuid4().hex[:8]
    )

    run_dir = folder / run_id

    run_dir.mkdir(
        parents=True,
        exist_ok=False,
    )

    result_path = run_dir / "result.json"

    result = {
        "run_id": run_id,

        "content_id": content_id,

        "version": "v31",

        "pipeline_version": PIPELINE_VERSION,

        "prompt_version": PROMPT_VERSION,

        "input_schema_version": (
            INPUT_SCHEMA_VERSION
        ),

        "output_schema_version": (
            OUTPUT_SCHEMA_VERSION
        ),

        "requested_model": config["model_name"],

        "config_hash": config["config_hash"],

        "input_hash": record["input_hash"],

        "keyword_mapping_hash": (
            record["keyword_mapping_hash"]
        ),

        "request_hash": request_hash,

        "status": "STARTED",

        "started_at": (
            datetime.now(timezone.utc)
            .isoformat()
        ),
    }

    # API 호출 전 모든 실행 근거 보존.

    write_json(
        run_dir / "config.json",
        config,
    )

    write_json(
        run_dir / "input.json",
        record,
    )

    write_json(
        run_dir / "request.json",
        request,
    )

    write_json(
        result_path,
        result,
    )

    started = time.monotonic()

    try:

        # 기존 정상 작동한 API client 재사용.
        client = get_client()

        response = (
            client.chat.completions.create(
                **request
            )
        )

        result["response_id"] = response.id

        result["response_model"] = (
            response.model
        )

        result["token_usage"] = (
            response.usage.model_dump()
            if response.usage
            else None
        )

        if not response.choices:

            raise InvalidOutputError(
                "응답 choices 없음"
            )

        choice = response.choices[0]

        result["finish_reason"] = (
            choice.finish_reason
        )

        raw = choice.message.content

        result["raw_response"] = raw

        # 검증에 실패하더라도 원본 응답 보존.
        write_json(
            result_path,
            result,
        )

        if choice.finish_reason != "stop":

            raise InvalidOutputError(
                "비정상 응답 종료: "
                + str(choice.finish_reason)
            )

        # V3.1 검증기 호출.
        validated = validate_response(
            raw,
            record,
        )

        result.update(validated)

    except InvalidOutputError as error:

        result["status"] = "INVALID_OUTPUT"

        result["error_type"] = (
            type(error).__name__
        )

        result["error_message"] = str(error)

    except KeyboardInterrupt:

        result["status"] = "UNKNOWN"

        result["error_message"] = (
            "사용자 실행 중단"
        )

        raise

    except Exception as error:

        # API 타임아웃 또는 연결 오류는
        # 서버에서 처리됐는지 확정할 수 없다.
        error_name = type(error).__name__

        result["status"] = (
            "UNKNOWN"
            if error_name in {
                "APITimeoutError",
                "APIConnectionError",
            }
            else "FAILED"
        )

        result["error_type"] = error_name

        result["error_message"] = str(error)

    finally:

        result["elapsed_seconds"] = round(
            time.monotonic() - started,
            2,
        )

        result["completed_at"] = (
            datetime.now(timezone.utc)
            .isoformat()
        )

        write_json(
            result_path,
            result,
        )

    print("\n실행 상태:", result["status"])

    print(
        "소요 시간:",
        result["elapsed_seconds"],
        "초",
    )

    print(
        "응답 모델:",
        result.get("response_model"),
    )

    print(
        "토큰 사용량:",
        result.get("token_usage"),
    )

    if result["status"] == "SUCCESS":

        print("\n=== 토픽 검증 결과 ===")

        for key, value in (
            result["summary"].items()
        ):

            print(f"{key}: {value}")

    else:

        print(
            "오류:",
            result.get("error_message"),
        )

    print("\n저장:", result_path)

    return result["status"]


# ==========================================
# 06. CLI
# ==========================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--content-id",
        nargs="+",
        type=int,
        required=True,
    )

    parser.add_argument(
        "--model",
        default=MODEL_NAME,
    )

    parser.add_argument(
        "--input-dir",
        type=Path,
        default=INPUT_DIR,
    )

    parser.add_argument(
        "--output-dir",
        type=Path,
        default=OUTPUT_DIR,
    )

    parser.add_argument(
        "--expected-config-hash",
        default=None,
    )

    parser.add_argument(
        "--run",
        action="store_true",
    )

    args = parser.parse_args()

    content_ids = list(
        dict.fromkeys(args.content_id)
    )

    config = build_config(args.model)

    if (
        args.expected_config_hash

        and args.expected_config_hash
        != config["config_hash"]
    ):

        raise ValueError(
            "예상 실행 설정과 불일치"
        )

    # 전체 입력을 먼저 검증한다.
    # 입력 하나가 잘못돼 있으면
    # API 호출을 시작하기 전에 중단한다.

    records = [

        load_input_record(
            content_id,
            args.input_dir,
        )

        for content_id in content_ids
    ]

    print("\n=== V3.1 파일럿 ===")

    print("대상 작품:", len(records))

    print("모델:", args.model)

    print("설정 해시:", config["config_hash"])

    print(
        "실행 모드:",
        "RUN" if args.run else "DRY RUN",
    )

    statuses = Counter()

    for index, record in enumerate(
        records,
        start=1,
    ):

        print(
            f"\n[{index}/{len(records)}]"
        )

        status = run_pilot(
            record=record,
            config=config,
            output_dir=args.output_dir,
            execute=args.run,
        )

        statuses[status] += 1

    print("\n=== 파일럿 종료 ===")

    for status, count in sorted(
        statuses.items()
    ):

        print(f"{status}: {count}")

    print("DB 변경 없음")

    if any(
        statuses[status] > 0
        for status in (
            "FAILED",
            "INVALID_OUTPUT",
            "UNKNOWN",
        )
    ):

        raise SystemExit(1)


if __name__ == "__main__":
    main()
