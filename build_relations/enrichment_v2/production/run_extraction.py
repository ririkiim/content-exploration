import json
import subprocess
import sys
import os

from pathlib import Path

from build_relations.enrichment_v2.input_builder import (
    sha256_json,
)

from build_relations.enrichment_v2.validator_v32 import (
    load_keyword_map,
)


ROOT = Path(__file__).resolve().parents[3]

OUTPUT_ROOT = Path(
    os.getenv(
        "ENRICHMENT_OUTPUT_ROOT",
        str(ROOT / "data/enrichment/production/extraction"),
    )
).resolve()

import os

PROFILE = os.getenv("ENRICHMENT_PROFILE")
USE_SOMSOM = PROFILE in ("somsom", "somsom6")
USE_GPT6 = PROFILE == "somsom6"
USE_OAUTH = PROFILE == "oauth"

CONFIG_HASH = (
    "bd670a2906909174d19273c9cad575108a6e40e22787f5b05dec576bc27f2edc"
    if USE_OAUTH
    else "704b285c5185531c0c24318b0a085e2e462a54f886b60bb0158be03650ee7aa0"
    if USE_GPT6
    else "a8400c33ed0501966256f9239ef58db94abe6f115c4c55ab9766a47a46fbf63a"
    if USE_SOMSOM
    else "6f3807b156a7301af9c0e321d80a9a4021a3de7edd229f1ac50b0006258a38da"
)


class UncertainExecutionError(Exception):
    pass


class PreviousExecutionUncertain(UncertainExecutionError):
    pass


def require(condition, message):

    if not condition:
        raise ValueError(message)


def read_json(path):

    return json.loads(
        path.read_text(encoding="utf-8")
    )


def write_json(path, value):

    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    temporary = path.with_suffix(".tmp")

    with temporary.open(
        "w",
        encoding="utf-8",
    ) as f:

        json.dump(
            value,
            f,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        )

        f.flush()

        os.fsync(f.fileno())

    temporary.replace(path)


# ============================================================
# 01. DB 입력 복원
# ============================================================

def restore_input(job):

    record = {
        "content_id": job["content_id"],
        "input_schema_version": (
            job["input_schema_version"]
        ),
        "input_hash": job["input_hash"],
        "input_payload": job["input_payload"],
        "source_snapshot": job["source_snapshot"],
        "audit_payload": {
            **job["audit_payload"]
        },
        "description_chars": job["description_chars"],
        "wiki_chars": job["wiki_chars"],
        "toc_chars": job["toc_chars"],
    }

    record["keyword_mapping_hash"] = (
        record["audit_payload"].pop(
            "keyword_mapping_hash"
        )
    )

    computed_hash = sha256_json({
        "input_schema_version": (
            record["input_schema_version"]
        ),
        "input_payload": record["input_payload"],
        "source_snapshot": record["source_snapshot"],
    })

    require(
        computed_hash == record["input_hash"],
        "DB 입력 해시 불일치",
    )

    load_keyword_map(record)

    return record


# ============================================================
# 02. 기존 실행 결과 검증
# ============================================================

def validate_result_file(path, record):

    result = read_json(path)

    require(
        result["content_id"]
        == record["content_id"],
        "결과 작품 ID 불일치",
    )

    require(
        result["config_hash"] == CONFIG_HASH,
        "결과 설정 해시 불일치",
    )

    require(
        result["input_hash"]
        == record["input_hash"],
        "결과 입력 해시 불일치",
    )

    require(
        result["keyword_mapping_hash"]
        == record["keyword_mapping_hash"],
        "결과 키워드 매핑 해시 불일치",
    )

    folder = path.parent

    config = read_json(
        folder / "config.json"
    )

    saved_input = read_json(
        folder / "input.json"
    )

    request_file = read_json(
        folder / "request.json"
    )

    require(
        sha256_json({
            k: v
            for k, v in config.items()
            if k != "config_hash"
        }) == CONFIG_HASH,
        "저장된 Config 내용 불일치",
    )

    require(
        saved_input == record,
        "저장된 입력 스냅샷 불일치",
    )

    request = None

    for candidate in (
        request_file,
        request_file.get("request"),
        request_file.get("request_payload"),
    ):

        if (
            isinstance(candidate, dict)
            and sha256_json(candidate)
            == result["request_hash"]
        ):

            request = candidate
            break

    require(
        request is not None,
        "요청 해시 검증 실패",
    )

    if result["status"] == "SUCCESS":

        require(
            result["finish_reason"] == (
                "response.completed" if USE_OAUTH else "stop"
            ),
            "응답 종료 상태 오류",
        )

        require(
            result["validation"]["status"]
            == "SUCCESS",
            "출력 검증 실패",
        )

        require(
            result["validation"]["content_id"]
            == record["content_id"],
            "검증 결과 작품 ID 불일치",
        )

        require(
            result["validation"]["validator_version"]
            == "semantic-validator-v3.2",
            "검증기 버전 불일치",
        )

    return {
        "result": result,
        "request": request,
        "result_path": str(path),
    }


# ============================================================
# 03. LLM 실행
# ============================================================

def execute_extraction(job):

    record = restore_input(job)

    cid = record["content_id"]

    job_dir = (
        OUTPUT_ROOT
        / str(job["job_id"])
    )

    input_dir = job_dir / "inputs"

    output_dir = job_dir / "results"

    result_root = (
        output_dir
        / CONFIG_HASH
        / str(cid)
        / record["input_hash"]
    )

    previous_paths = sorted(
        result_root.glob("*/result.json")
    )

    # 성공 파일이 존재하면 API 재호출 없이 재사용

    for path in reversed(previous_paths):

        previous = read_json(path)

        if previous["status"] == "SUCCESS":

            bundle = validate_result_file(
                path,
                record,
            )

            print(
                "기존 성공 결과 재사용:",
                path,
            )

            return bundle

    # 실제 API 처리 여부가 불확실한 실행은
    # 무조건 재호출하지 않는다.

    for path in previous_paths:

        previous = read_json(path)

        if previous["status"] in (
            "STARTED", "UNKNOWN"
        ):

            raise PreviousExecutionUncertain(
                f"이전 실행 확인 필요: {path}"
            )

    input_path = (
        input_dir
        / str(cid)
        / f"v32_{record['input_hash']}.json"
    )

    if input_path.exists():

        require(
            read_json(input_path) == record,
            "기존 운영 입력 파일 불일치",
        )

    else:

        write_json(
            input_path,
            record,
        )

    if USE_OAUTH:
        from build_relations.enrichment_v2.production.oauth_runner import (
            run_one as run_oauth,
        )

        result_path = run_oauth(
            record,
            output_dir,
            CONFIG_HASH,
        )

        return validate_result_file(
            result_path,
            record,
        )

    command = [
        sys.executable,
        "-u",
        "-m",
        "build_relations.enrichment_v2.07_run_pilot_v32",

        "--content-id",
        str(cid),

        "--input-dir",
        str(input_dir),

        "--output-dir",
        str(output_dir),

        "--model",
        "gpt-6-sol" if USE_GPT6 else ("gpt-5.6-sol" if USE_SOMSOM else "gpt-5.6"),

        "--expected-config-hash",
        CONFIG_HASH,

        "--run",
    ]

    try:

        process = subprocess.run(
            command,
            cwd=ROOT,
            check=False,
            timeout=600,
        )

    except subprocess.TimeoutExpired:

        raise UncertainExecutionError(
            "Runner 실행 시간 초과"
        )

    new_paths = sorted(
        set(result_root.glob("*/result.json"))
        - set(previous_paths)
    )

    if len(new_paths) != 1:

        raise UncertainExecutionError(
            "Runner 실행 결과 확인 실패: "
            f"exit={process.returncode}, "
            f"new_results={len(new_paths)}"
        )

    return validate_result_file(
        new_paths[0],
        record,
    )