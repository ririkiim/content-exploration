# Run one topic v3.2 request through the ChatGPT OAuth bridge and save request, response and validation.

import json
import time

from pathlib import Path

from enrichment.llm import oauth_transport
from enrichment.llm.oauth_transport import (
    call_oauth,
    check_environment,
    BRIDGE,
    DEVKIT,
)

from enrichment.topic_v3.validator_v32 import validate_response
from enrichment.topic_v3.input_builder import sha256_json


from enrichment.topic_v3 import pilot_v32 as legacy

MODEL = "gpt-6-sol"
PROVIDER = "chatgpt_oauth"


def build_config():
    check_environment()

    config = legacy.build_config(MODEL)

    config.pop("config_hash")

    # OAuth SDK에서 실제 지원하는 요청 방식만 기록
    config["parameters"] = {}
    config["provider"] = PROVIDER
    config["transport"] = "official-siwc-responses-v1"

    files = {
        "oauth_runner.py": Path(__file__),
        "oauth_transport.py": Path(oauth_transport.__file__),
        "oauth_bridge.cjs": BRIDGE,
        "sdk_responses.ts": (
            DEVKIT / "packages/local/src/responses.ts"
        ),
        "sdk_index.ts": (
            DEVKIT / "packages/local/src/index.ts"
        ),
        "package-lock.json": (
            DEVKIT / "package-lock.json"
        ),
    }

    config["transport_code_hashes"] = {
        name: legacy.file_sha256(path)
        for name, path in files.items()
    }

    config["config_hash"] = sha256_json(config)

    return config


def build_request(record):
    # 기존 프롬프트 생성 로직 그대로 재사용
    original = legacy.build_request(
        config=legacy.build_config(MODEL),
        record=record,
    )

    return {
        "model": original["model"],
        "messages": original["messages"],
    }


def run_one(record, output_dir, expected_hash):

    config = build_config()

    if config["config_hash"] != expected_hash:
        raise ValueError("OAuth Config hash mismatch")

    request = build_request(record)

    cid = record["content_id"]
    run_id = legacy.new_run_id()

    run_dir = (
        Path(output_dir)
        / expected_hash
        / str(cid)
        / record["input_hash"]
        / run_id
    )

    run_dir.mkdir(parents=True, exist_ok=False)

    result_path = run_dir / "result.json"

    result = {
        "run_id": run_id,
        "content_id": cid,
        "version": "v32",
        **{
            key: config[key]
            for key in (
                "pipeline_version",
                "prompt_version",
                "input_schema_version",
                "output_schema_version",
                "validator_version",
                "role_version",
                "config_hash",
            )
        },
        "provider": PROVIDER,
        "requested_model": MODEL,
        "input_hash": record["input_hash"],
        "keyword_mapping_hash": record["keyword_mapping_hash"],
        "request_hash": sha256_json(request),
        "estimated_usage": None,
        "status": "STARTED",
        "started_at": legacy.utc_now(),
        "completed_at": None,
        "elapsed_seconds": None,
        "response_model": None,
        "provider_request_id": None,
        "finish_reason": None,
        "raw_response": None,
        "raw_text": None,
        "token_usage": None,
        "validation": None,
        "error": None,
    }

    save = legacy.atomic_write_json

    save(run_dir / "config.json", config)
    save(run_dir / "input.json", record)
    save(run_dir / "request.json", request)
    save(result_path, result)

    started = time.perf_counter()

    try:
        response = call_oauth(
            run_dir / "request.json",
            run_dir / "oauth_response",
        )

        raw = response["raw_text"]

        # SDK는 response.completed 수신 후에만 반환
        result["finish_reason"] = "response.completed"
        result["raw_text"] = raw

        # SDK에서 실제 반환하는 데이터만 기록
        result["raw_response"] = {
            "text": raw,
        }

        save(result_path, result)

        validation = validate_response(raw, record)

        result["validation"] = validation

        if validation["status"] != "SUCCESS":
            raise ValueError("Validator failed")

        result["status"] = "SUCCESS"

        print(json.dumps(
            validation["summary"],
            ensure_ascii=False,
            indent=2,
        ))

    except Exception as error:

        # 실패 원인 확인 전에는 자동 재호출하지 않음
        result["status"] = "UNKNOWN"

        result["error"] = {
            "type": type(error).__name__,
            "message": str(error),
        }

        result["error_message"] = str(error)

        raw_path = (
            run_dir / "oauth_response/response_raw.txt"
        )

        if raw_path.exists():
            result["raw_text"] = raw_path.read_text(
                encoding="utf-8"
            )

        print("OAuth 중단:", type(error).__name__, str(error))

    finally:
        result["completed_at"] = legacy.utc_now()
        result["elapsed_seconds"] = (
            time.perf_counter() - started
        )

        save(result_path, result)

    print("실행 상태:", result["status"])
    print("저장:", result_path)

    return result_path
