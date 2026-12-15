"""V1/V3 의미 토픽 비교 파일럿.

- 기존 입력 스냅샷 사용
- 동일 모델로 V1/V3 비교
- 원본 응답 및 실행 설정 저장
- 동일 validator 적용
- 성공한 동일 실행의 중복 호출 방지
- DB 쓰기 없음
- --run 옵션이 있을 때만 API 호출
"""

import argparse
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .prompt_v3 import (
    BASE_SYSTEM_PROMPT,
    SYSTEM_PROMPT as V3_SYSTEM_PROMPT,
    PROMPT_VERSION as V3_PROMPT_VERSION,
    USER_PROMPT_TEMPLATE,
)

from .input_builder import (
    DEFAULT_INPUT_DIR,
    sha256_json,
    read_json,
    write_json,
)

from .validator import (
    validate_response,
    InvalidOutputError,
)

from extract_content_topics import (
    get_client,
    MODEL_NAME,
)


INPUT_DIR = Path(
    "data/enrichment/enrichment_v2/inputs"
)

OUTPUT_DIR = Path(
    "data/enrichment/enrichment_v2/pilots"
)

V1_PROMPT_VERSION = "semantic-expansion-v5.2"


# ==================================================
# 01. 입력 스냅샷 로드
# ==================================================

def load_input_record(
    content_id,
    version,
    input_dir,
):

    folder = input_dir / str(content_id)

    paths = list(
        folder.glob(f"{version}_*.json")
    )

    if not paths:
        raise FileNotFoundError(
            f"{content_id}: {version} 입력 없음"
        )

    if len(paths) != 1:
        raise ValueError(
            f"{content_id}: {version} 입력이 "
            f"{len(paths)}개 존재합니다. "
            "비교할 입력 버전을 명확히 선택하세요."
        )

    record = read_json(paths[0])

    if record["content_id"] != content_id:
        raise ValueError(
            "입력 content_id 불일치"
        )

    expected_hash = sha256_json({
        "input_schema_version": (
            record["input_schema_version"]
        ),
        "input_payload": record["input_payload"],
        "source_snapshot": record["source_snapshot"],
    })

    if expected_hash != record["input_hash"]:
        raise ValueError(
            "입력 해시 검증 실패"
        )

    return record


# ==================================================
# 02. 비교용 프롬프트 구성
# ==================================================

def build_request(
    version,
    record,
    model,
):

    payload = record["input_payload"]

    input_json = json.dumps(
        payload,
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
        allow_nan=False,
    )

    if version == "v1":

        system_prompt = BASE_SYSTEM_PROMPT

        prompt_version = V1_PROMPT_VERSION

        user_prompt = (
            "이미 확보한 항목을 재추출하지 말고 "
            "의미적 연결만 확장해줘.\n"
            + input_json
        )

    elif version == "v3":

        system_prompt = V3_SYSTEM_PROMPT

        prompt_version = V3_PROMPT_VERSION

        user_prompt = (
            USER_PROMPT_TEMPLATE.format(
                input_json=input_json
            )
        )

    else:
        raise ValueError(version)

    request = {
        "model": model,

        "messages": [
            {
                "role": "system",
                "content": system_prompt,
            },
            {
                "role": "user",
                "content": user_prompt,
            },
        ],

        "response_format": {
            "type": "json_object"
        },
    }

    # 기존 LLM 실행 코드의 파라미터 정책 유지
    if not model.startswith("gpt-5.6"):
        request["temperature"] = 0.0

    request_hash = sha256_json(request)

    return (
        request,
        prompt_version,
        request_hash,
    )


# ==================================================
# 03. 기존 성공 실행 확인
# ==================================================

def find_successful_result(
    folder,
    request_hash,
    input_hash,
):

    if not folder.exists():
        return None

    for path in sorted(
        folder.glob("*/result.json")
    ):

        result = read_json(path)

        if (
            result.get("status") == "SUCCESS"
            and result.get("request_hash")
            == request_hash
            and result.get("input_hash")
            == input_hash
        ):

            return path

    return None


# ==================================================
# 04. 단일 파일럿 실행
# ==================================================

def run_pilot(
    content_id,
    version,
    model,
    input_dir,
    output_dir,
    execute=False,
    force=False,
):

    record = load_input_record(
        content_id,
        version,
        input_dir,
    )

    (
        request,
        prompt_version,
        request_hash,
    ) = build_request(
        version,
        record,
        model,
    )

    folder = (
        output_dir
        / str(content_id)
        / version
    )

    print(f"\n=== {content_id} / {version} ===")

    print("모델:", model)
    print("프롬프트:", prompt_version)
    print("입력 해시:", record["input_hash"])
    print("요청 해시:", request_hash)

    if not execute:

        print("DRY RUN: API 호출 없음")

        return "DRY_RUN"

    previous = find_successful_result(
        folder,
        request_hash,
        record["input_hash"],
    )

    if previous and not force:

        print("기존 성공 결과 재사용:", previous)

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

    result = {
        "run_id": run_id,

        "content_id": content_id,

        "version": version,

        "requested_model": model,

        "prompt_version": prompt_version,

        "input_hash": record["input_hash"],

        "request_hash": request_hash,

        "status": "STARTED",

        "started_at": datetime.now(
            timezone.utc
        ).isoformat(),
    }

    # API 호출 전에 실제 입력과 요청 기록을 저장한다.
    write_json(
        run_dir / "input.json",
        record,
    )

    write_json(
        run_dir / "request.json",
        request,
    )

    write_json(
        run_dir / "result.json",
        result,
    )

    started = time.monotonic()

    try:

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

        choice = response.choices[0]

        result["finish_reason"] = (
            choice.finish_reason
        )

        raw = choice.message.content

        result["raw_response"] = raw

        # 검증 전에 원본 응답을 보존한다.
        write_json(
            run_dir / "result.json",
            result,
        )

        if choice.finish_reason != "stop":
            raise InvalidOutputError(
                "비정상 응답 종료: "
                + str(choice.finish_reason)
            )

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

        result["status"] = "FAILED"

        result["error_type"] = (
            type(error).__name__
        )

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
            run_dir / "result.json",
            result,
        )

    print("실행 상태:", result["status"])

    print(
        "소요 시간:",
        result["elapsed_seconds"],
        "초",
    )

    print(
        "토큰 사용량:",
        result.get("token_usage"),
    )

    if result["status"] == "SUCCESS":

        for key, value in (
            result["summary"].items()
        ):
            print(f"{key}: {value}")

    else:

        print(
            "오류:",
            result.get("error_message")
        )

    print(
        "저장 위치:",
        run_dir / "result.json",
    )

    return result["status"]


# ==================================================
# 05. CLI
# ==================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--content-id",
        nargs="+",
        type=int,
        required=True,
    )

    parser.add_argument(
        "--version",
        choices=["v1", "v3", "both"],
        default="both",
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
        "--run",
        action="store_true",
    )

    parser.add_argument(
        "--force",
        action="store_true",
    )

    args = parser.parse_args()

    versions = (
        ["v1", "v3"]
        if args.version == "both"
        else [args.version]
    )

    statuses = []

    for cid in args.content_id:

        for version in versions:

            status = run_pilot(
                content_id=cid,
                version=version,
                model=args.model,
                input_dir=args.input_dir,
                output_dir=args.output_dir,
                execute=args.run,
                force=args.force,
            )

            statuses.append(status)

    print("\n=== 파일럿 종료 ===")

    for status in sorted(set(statuses)):

        print(
            status,
            statuses.count(status),
        )

    print("DB 변경 없음")

    if any(
        status in {
            "FAILED",
            "INVALID_OUTPUT",
            "UNKNOWN",
        }
        for status in statuses
    ):
        raise SystemExit(1)


if __name__ == "__main__":
    main()