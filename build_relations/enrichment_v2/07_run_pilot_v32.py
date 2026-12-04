"""V3.2 의미 토픽 및 시대정보 추출 파일럿.

- API 호출 전 입력 및 매핑 해시 검증
- V3.2 고정 프롬프트 사용
- 입력 토큰 사전 추정
- 실제 응답 및 토큰 사용량 보존
- 토픽 및 시대정보 검증
- 동일한 성공 실행 재사용
- --run 옵션이 있을 때만 API 호출
- DB 쓰기 없음
"""

import argparse
import json
import time
import hashlib

from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .prompt_v32 import (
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

from .validator_v32 import (
    VALIDATOR_VERSION,
    load_keyword_map,
    validate_response,
)

from extract_content_topics import (
    get_client,
    MODEL_NAME,
)


PIPELINE_VERSION = "enrichment-v3.2"

ROLE_VERSION = "v2"

INPUT_DIR = Path(
    "data/enrichment/enrichment_v2/inputs"
)

OUTPUT_DIR = Path(
    "data/enrichment/enrichment_v2/pilots_v32"
)


# ==========================================
# 01. 공통 유틸리티
# ==========================================

def utc_now():

    return datetime.now(
        timezone.utc
    ).isoformat()


def new_run_id():

    return (
        datetime.now(timezone.utc)
        .strftime("%Y%m%dT%H%M%SZ")
        + "_"
        + uuid4().hex[:8]
    )


def file_sha256(path):

    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


def atomic_write_json(path, data):

    path = Path(path)

    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    temp = path.with_name(
        path.name
        + "."
        + uuid4().hex
        + ".tmp"
    )

    write_json(temp, data)

    temp.replace(path)


# ==========================================
# 02. 실행 설정
# ==========================================

def build_config(model):

    parameters = {
        "response_format": {
            "type": "json_object"
        },
    }

    # 기존 실행기 정책 유지
    if not model.startswith("gpt-5.6"):

        parameters["temperature"] = 0.0

    module_dir = Path(
        __file__
    ).resolve().parent

    tracked_files = [
        "prompt_v32.py",
        "input_builder_v32.py",
        "validator_v32.py",
        "validator.py",
        "input_builder.py",
        Path(__file__).name,
    ]

    code_hashes = {

        name: file_sha256(
            module_dir / name
        )

        for name in tracked_files
    }

    config = {

        "pipeline_version": PIPELINE_VERSION,

        "prompt_version": PROMPT_VERSION,

        "input_schema_version": (
            INPUT_SCHEMA_VERSION
        ),

        "output_schema_version": (
            OUTPUT_SCHEMA_VERSION
        ),

        "validator_version": (
            VALIDATOR_VERSION
        ),

        "role_version": ROLE_VERSION,

        "model": model,

        "system_prompt": SYSTEM_PROMPT,

        "user_prompt_template": (
            USER_PROMPT_TEMPLATE
        ),

        "parameters": parameters,

        "code_hashes": code_hashes,
    }

    config["config_hash"] = (
        sha256_json(config)
    )

    return config


# ==========================================
# 03. 입력 스냅샷 로드 및 검증
# ==========================================

def load_input_record(
    content_id,
    input_dir,
):

    folder = (
        Path(input_dir)
        / str(content_id)
    )

    paths = sorted(
        folder.glob("v32_*.json")
    )

    if not paths:

        raise FileNotFoundError(
            f"{content_id}: V3.2 입력 없음"
        )

    if len(paths) != 1:

        raise ValueError(
            f"{content_id}: V3.2 입력 "
            f"{len(paths)}개 존재"
        )

    record = read_json(paths[0])

    if (
        type(record["content_id"]) is not int
        or record["content_id"] != content_id
    ):

        raise ValueError(
            "입력 content_id 불일치"
        )

    if (
        record["input_schema_version"]
        != INPUT_SCHEMA_VERSION
    ):

        raise ValueError(
            "입력 스키마 불일치"
        )

    payload = record["input_payload"]

    if (
        payload.get("task")
        != "semantic_expansion_v32"
    ):

        raise ValueError(
            "입력 task 불일치"
        )

    if (
        payload.get("input_schema_version")
        != INPUT_SCHEMA_VERSION
    ):

        raise ValueError(
            "payload 스키마 불일치"
        )

    if (
        payload.get("content_id")
        != content_id
    ):

        raise ValueError(
            "payload content_id 불일치"
        )

    if (
        record["audit_payload"].get(
            "role_version"
        )
        != ROLE_VERSION
    ):

        raise ValueError(
            "역할 버전 불일치"
        )

    expected_hash = sha256_json({

        "input_schema_version": (
            record["input_schema_version"]
        ),

        "input_payload": (
            record["input_payload"]
        ),

        "source_snapshot": (
            record["source_snapshot"]
        ),
    })

    if expected_hash != record["input_hash"]:

        raise ValueError(
            "입력 해시 불일치"
        )

    # 키워드 번호와 원본 term 매핑 검사
    load_keyword_map(record)

    return record


# ==========================================
# 04. API 요청 생성
# ==========================================

def build_request(
    config,
    record,
):

    input_json = json.dumps(

        record["input_payload"],

        ensure_ascii=False,

        indent=2,

        sort_keys=True,

        allow_nan=False,
    )

    user_prompt = (
        config["user_prompt_template"]
        .format(
            input_json=input_json
        )
    )

    request = {

        "model": config["model"],

        "messages": [

            {
                "role": "system",
                "content": (
                    config["system_prompt"]
                ),
            },

            {
                "role": "user",
                "content": user_prompt,
            },
        ],

        **config["parameters"],
    }

    return request


# ==========================================
# 05. 토큰 사전 추정
# ==========================================

def estimate_tokens(request):

    try:

        import tiktoken

    except ImportError:

        return {

            "available": False,

            "reason": (
                "tiktoken not installed"
            ),
        }

    encoding = tiktoken.get_encoding(
        "o200k_base"
    )

    system_text = request[
        "messages"
    ][0]["content"]

    user_text = request[
        "messages"
    ][1]["content"]

    system_tokens = len(
        encoding.encode(
            system_text,
            disallowed_special=(),
        )
    )

    user_tokens = len(
        encoding.encode(
            user_text,
            disallowed_special=(),
        )
    )

    # 실제 API 메시지 framing 및
    # 서버 측 추가 토큰은 포함하지 않는다.

    return {

        "available": True,

        "encoding": "o200k_base",

        "system_tokens": system_tokens,

        "user_tokens": user_tokens,

        "estimated_input_tokens": (
            system_tokens
            + user_tokens
        ),

        "exact_api_usage": False,
    }


# ==========================================
# 06. 기존 성공 결과 검사
# ==========================================

def find_successful_result(
    folder,
    config,
    record,
    request_hash,
):

    if not folder.exists():

        return None

    for path in sorted(
        folder.glob("*/result.json")
    ):

        try:

            result = read_json(path)

        except Exception:

            continue

        if result.get("status") != "SUCCESS":

            continue

        expected = {

            "config_hash": (
                config["config_hash"]
            ),

            "input_hash": (
                record["input_hash"]
            ),

            "keyword_mapping_hash": (
                record["keyword_mapping_hash"]
            ),

            "request_hash": request_hash,
        }

        if not all(

            result.get(key) == value

            for key, value in expected.items()
        ):

            continue

        if not all(

            (path.parent / name).exists()

            for name in (
                "config.json",
                "input.json",
                "request.json",
            )
        ):

            continue

        return path

    return None


# ==========================================
# 07. 단일 작품 실행
# ==========================================

def run_one(
    content_id,
    config,
    input_dir,
    output_dir,
    execute=False,
    client=None,
):

    record = load_input_record(
        content_id,
        input_dir,
    )

    request = build_request(
        config,
        record,
    )

    request_hash = (
        sha256_json(request)
    )

    estimated_usage = (
        estimate_tokens(request)
    )

    folder = (

        Path(output_dir)

        / config["config_hash"]

        / str(content_id)

        / record["input_hash"]
    )

    payload = record["input_payload"]

    print(
        f"\n=== {content_id} | "
        f"{payload['title']} ==="
    )

    print(
        "모델:",
        config["model"],
    )

    print(
        "프롬프트:",
        PROMPT_VERSION,
    )

    print(
        "역할 버전:",
        ROLE_VERSION,
    )

    print(
        "키워드 후보:",
        len(
            payload[
                "source_keyword_candidates"
            ]
        ),
    )

    print(
        "known_items:",
        len(payload["known_items"]),
    )

    print(
        "설정 해시:",
        config["config_hash"],
    )

    print(
        "입력 해시:",
        record["input_hash"],
    )

    print(
        "요청 해시:",
        request_hash,
    )

    print(
        "사전 토큰 추정:",
        json.dumps(
            estimated_usage,
            ensure_ascii=False,
        ),
    )

    # --run 없이 실행하면
    # API 호출 및 결과 파일 생성 없음

    if not execute:

        print("DRY RUN: API 호출 없음")

        return "DRY_RUN"

    previous = find_successful_result(
        folder,
        config,
        record,
        request_hash,
    )

    if previous:

        print(
            "기존 성공 결과 재사용:",
            previous,
        )

        return "SKIPPED"

    run_id = new_run_id()

    run_dir = (
        folder / run_id
    )

    run_dir.mkdir(
        parents=True,
        exist_ok=False,
    )

    result_path = (
        run_dir / "result.json"
    )

    result = {

        "run_id": run_id,

        "content_id": content_id,

        "version": "v32",

        "pipeline_version": (
            PIPELINE_VERSION
        ),

        "prompt_version": (
            PROMPT_VERSION
        ),

        "input_schema_version": (
            INPUT_SCHEMA_VERSION
        ),

        "output_schema_version": (
            OUTPUT_SCHEMA_VERSION
        ),

        "validator_version": (
            VALIDATOR_VERSION
        ),

        "role_version": ROLE_VERSION,

        "requested_model": (
            config["model"]
        ),

        "config_hash": (
            config["config_hash"]
        ),

        "input_hash": (
            record["input_hash"]
        ),

        "keyword_mapping_hash": (
            record["keyword_mapping_hash"]
        ),

        "request_hash": request_hash,

        "estimated_usage": (
            estimated_usage
        ),

        "status": "STARTED",

        "started_at": utc_now(),

        "completed_at": None,

        "elapsed_seconds": None,

        "response_model": None,

        "provider_request_id": None,

        "finish_reason": None,

        "raw_response": None,

        "token_usage": None,

        "validation": None,

        "error": None,
    }

    atomic_write_json(
        run_dir / "config.json",
        config,
    )

    atomic_write_json(
        run_dir / "input.json",
        record,
    )

    atomic_write_json(
        run_dir / "request.json",
        request,
    )

    atomic_write_json(
        result_path,
        result,
    )

    started = time.perf_counter()

    try:

        if client is None:

            raise RuntimeError(
                "API client 없음"
            )

        response = (
            client.chat.completions.create(
                **request
            )
        )

        # 응답 검증 전에 원본부터 보존

        result["response_model"] = (
            response.model
        )

        result["provider_request_id"] = (
            response.id
        )

        result["raw_response"] = (
            response.model_dump(
                mode="json"
            )
        )

        if response.usage is not None:

            result["token_usage"] = (
                response.usage.model_dump(
                    mode="json"
                )
            )

        atomic_write_json(
            result_path,
            result,
        )

        if not response.choices:

            raise InvalidOutputError(
                "응답 choices 없음"
            )

        choice = response.choices[0]

        result["finish_reason"] = (
            choice.finish_reason
        )

        raw_text = choice.message.content

        result["raw_text"] = raw_text

        atomic_write_json(
            result_path,
            result,
        )

        if choice.finish_reason != "stop":

            raise InvalidOutputError(
                "정상 종료가 아님: "
                + str(choice.finish_reason)
            )

        validation = validate_response(
            raw_text,
            record,
        )

        result["validation"] = (
            validation
        )

        result["status"] = "SUCCESS"

        print(
            "\n=== 검증 결과 ==="
        )

        print(
            json.dumps(
                validation["summary"],
                ensure_ascii=False,
                indent=2,
            )
        )

        print("\n=== 토픽 ===")

        for topic in validation["topics"]:

            print(

                "["
                + topic["validation_status"]
                + "]",

                topic["original_name"],

                "| 키워드:",
                len(topic["source_keywords"]),

                "| Anchor:",
                len(topic["anchor_concepts"]),

                "| 근거:",
                len(topic["evidence_records"]),
            )

        print("\n=== 시대정보 ===")

        for setting in validation[
            "historical_settings"
        ]:

            print(

                "["
                + setting["validation_status"]
                + "]",

                setting.get("original_label"),

                "|",
                setting.get("role"),
            )

        if not validation[
            "historical_settings"
        ]:

            print("추출된 시대정보 없음")

        print("\n=== 실제 토큰 사용량 ===")

        print(
            json.dumps(
                result["token_usage"],
                ensure_ascii=False,
                indent=2,
            )
        )

    except InvalidOutputError as error:

        result["status"] = (
            "INVALID_OUTPUT"
        )

        result["error"] = str(error)

        print("[INVALID_OUTPUT]", error)

    except KeyboardInterrupt:

        result["status"] = "UNKNOWN"

        result["error"] = (
            "KeyboardInterrupt"
        )

        raise

    except Exception as error:

        error_type = type(error).__name__

        if error_type in {

            "APITimeoutError",

            "APIConnectionError",
        }:

            result["status"] = "UNKNOWN"

        else:

            result["status"] = "FAILED"

        result["error"] = (

            error_type

            + ": "

            + str(error)
        )

        print(
            "[" + result["status"] + "]",
            result["error"],
        )

    finally:

        result["completed_at"] = (
            utc_now()
        )

        result["elapsed_seconds"] = round(

            time.perf_counter()
            - started,

            3,
        )

        atomic_write_json(
            result_path,
            result,
        )

        print(
            "\n실행 시간:",
            result["elapsed_seconds"],
            "초",
        )

        print(
            "실행 상태:",
            result["status"],
        )

        print(
            "저장:",
            run_dir,
        )

    return result["status"]


# ==========================================
# 08. CLI
# ==========================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(

        "--content-id",

        type=int,

        nargs="+",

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

    config = build_config(
        args.model
    )

    if args.expected_config_hash:

        if (
            config["config_hash"]
            != args.expected_config_hash
        ):

            raise ValueError(
                "예상 설정 해시와 불일치"
            )

    client = (
        get_client()
        if args.run
        else None
    )

    content_ids = list(

        dict.fromkeys(
            args.content_id
        )
    )

    statuses = {}

    for content_id in content_ids:

        try:

            status = run_one(

                content_id=content_id,

                config=config,

                input_dir=args.input_dir,

                output_dir=args.output_dir,

                execute=args.run,

                client=client,
            )

        except KeyboardInterrupt:

            print("\n사용자 중단")

            raise

        except Exception as error:

            status = "FAILED"

            print(
                f"[FAILED] {content_id}:",
                type(error).__name__,
                str(error),
            )

        statuses[str(content_id)] = (
            status
        )

    print("\n=== 전체 실행 결과 ===")

    print(
        json.dumps(
            statuses,
            ensure_ascii=False,
            indent=2,
        )
    )

    print("DB 변경 없음")

    allowed_statuses = {

        "SUCCESS",

        "SKIPPED",

        "DRY_RUN",
    }

    if not all(

        value in allowed_statuses

        for value in statuses.values()
    ):

        raise SystemExit(1)


if __name__ == "__main__":

    main()