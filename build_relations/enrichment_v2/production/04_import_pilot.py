import argparse
import hashlib
import json
import os
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]

sys.path.insert(0, str(ROOT))

from build_relations.enrichment_v2.validator_v32 import (
    load_keyword_map,
)


# ============================================================
# 01. 설정
# ============================================================

EXPECTED_HASH = (
    "6f3807b156a7301af9c0e321d80a9a402"
    "1a3de7edd229f1ac50b0006258a38da"
)

REPORT_PATH = ROOT / (
    "data/enrichment/pilot_v321_final/"
    "final_pilot_report.json"
)

RELEASE_VERSION = "semantic-expansion-v3.2.1"


def read_json(path):

    return json.loads(
        path.read_text(encoding="utf-8")
    )


def sha256_json(value):

    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()


def require(condition, message):

    if not condition:
        raise ValueError(message)


# ============================================================
# 02. 파일럿 파일 검증
# ============================================================

def load_bundle(entry):

    result_path = ROOT / entry["result_path"]

    folder = result_path.parent

    config = read_json(folder / "config.json")
    record = read_json(folder / "input.json")
    request = read_json(folder / "request.json")
    result = read_json(result_path)

    cid = entry["content_id"]

    require(
        config["config_hash"] == EXPECTED_HASH,
        "Config hash 불일치",
    )

    require(
        sha256_json({
            k: v
            for k, v in config.items()
            if k != "config_hash"
        }) == EXPECTED_HASH,
        "Config 내용 불일치",
    )

    require(
        result["config_hash"] == EXPECTED_HASH,
        "Result config 불일치",
    )

    require(
        record["content_id"] == cid
        and result["content_id"] == cid
        and record["input_payload"]["content_id"] == cid,
        "Content ID 불일치",
    )

    require(
        entry["run_id"] == result["run_id"],
        "Run ID 불일치",
    )

    computed_input_hash = sha256_json({
        "input_schema_version": (
            record["input_schema_version"]
        ),
        "input_payload": record["input_payload"],
        "source_snapshot": record["source_snapshot"],
    })

    require(
        computed_input_hash
        == record["input_hash"]
        == result["input_hash"]
        == entry["input_hash"],
        "Input hash 불일치",
    )

    require(
        record["keyword_mapping_hash"]
        == result["keyword_mapping_hash"],
        "Keyword mapping hash 불일치",
    )

    # 기존 검증 함수 재사용
    load_keyword_map(record)

    # request.json 저장 형태에 대응
    request_candidates = [
        request,
        request.get("request"),
        request.get("request_payload"),
    ]

    matched_request = None

    for candidate in request_candidates:

        if not isinstance(candidate, dict):
            continue

        if sha256_json(candidate) == result["request_hash"]:
            matched_request = candidate
            break

    require(
        matched_request is not None,
        "Request hash 검증 실패",
    )

    require(
        matched_request["model"] == config["model"],
        "요청 모델 불일치",
    )

    require(
        result["status"] == "SUCCESS",
        "성공한 실행이 아님",
    )

    require(
        result["finish_reason"] == "stop",
        "응답 종료 상태 이상",
    )

    validation = result["validation"]

    require(
        validation["status"] == "SUCCESS",
        "검증 실패",
    )

    require(
        validation["content_id"] == cid,
        "검증 결과 ID 불일치",
    )

    require(
        validation["validator_version"]
        == config["validator_version"],
        "Validator version 불일치",
    )

    require(
        validation["topics"] == entry["topics"],
        "최종 보고서 토픽 불일치",
    )

    require(
        validation["historical_settings"]
        == entry["historical_settings"],
        "최종 보고서 시대정보 불일치",
    )

    topics = validation["topics"]

    settings = validation["historical_settings"]

    require(
        all(
            t["validation_status"] == "PASSED"
            for t in topics
        ),
        "파일럿에 미통과 토픽 존재",
    )

    require(
        all(
            s["validation_status"] == "PASSED"
            for s in settings
        ),
        "파일럿에 미통과 시대정보 존재",
    )

    return {
        "entry": entry,
        "config": config,
        "record": record,
        "request": matched_request,
        "result": result,
        "topics": topics,
        "settings": settings,
    }


# ============================================================
# 03. 파일럿 단일 작품 적재
# ============================================================

def import_one(cur, bundle, config_id):

    from psycopg.types.json import Jsonb

    from storage import (
        save_input,
        get_or_create_job,
        insert_row,
        save_topics,
        save_settings,
        publish_release,
    )

    record = bundle["record"]
    result = bundle["result"]

    cid = record["content_id"]

    # 모든 게시 코드에서 작품 잠금 순서를 통일
    cur.execute(
        """
        SELECT content_id
        FROM public.content
        WHERE content_id = %s
        FOR UPDATE
        """,
        (cid,),
    )

    require(
        cur.fetchone() is not None,
        f"DB 작품 없음: {cid}",
    )

    input_id = save_input(
        cur, record
    )

    job = get_or_create_job(
        cur,
        input_id,
        config_id,
    )

    job_id = job["job_id"]

    # 실행 추적 정보도 함께 보존
    request_payload = {
        "request": bundle["request"],
        "imported_from": "FINAL_PILOT",
        "original_run_id": result["run_id"],
        "request_hash": result["request_hash"],
        "keyword_mapping_hash": (
            result["keyword_mapping_hash"]
        ),
    }

    if job["status"] == "SUCCESS":

        cur.execute(
            """
            SELECT *
            FROM enrichment.extraction_run
            WHERE job_id = %s
              AND status = 'SUCCESS'
            """,
            (job_id,),
        )

        existing = cur.fetchall()

        require(
            len(existing) == 1,
            "기존 성공 실행 수 불일치",
        )

        require(
            existing[0]["request_payload"]
            == request_payload,
            "기존 성공 실행과 파일럿 불일치",
        )

        require(
            json.loads(existing[0]["raw_response"])
            == result["raw_response"],
            "기존 원본 응답 불일치",
        )

        return {
            "status": "EXISTING",
            "topics": 0,
            "evidence": 0,
            "settings": 0,
            "relative": 0,
        }

    require(
        job["status"] == "PENDING"
        and job["attempt_count"] == 0,
        "기존 실행 작업과 충돌",
    )

    run_id = insert_row(
        cur,
        "extraction_run",
        {
            "job_id": job_id,
            "attempt_no": 1,
            "status": "SUCCESS",

            "provider_request_id": (
                result["provider_request_id"]
            ),

            "response_model": (
                result["response_model"]
            ),

            "request_payload": request_payload,

            "raw_response": json.dumps(
                result["raw_response"],
                ensure_ascii=False,
                allow_nan=False,
            ),

            "parsed_response": (
                result["validation"]["parsed_response"]
            ),

            "token_usage": result["token_usage"],

            "elapsed_seconds": (
                result["elapsed_seconds"]
            ),

            "started_at": result["started_at"],

            "completed_at": result["completed_at"],
        },
        "run_id",
    )

    topic_count, evidence_count = save_topics(
        cur,
        run_id,
        bundle["topics"],
    )

    setting_count, relative_count = save_settings(
        cur,
        run_id,
        bundle["settings"],
    )

    require(
        topic_count == bundle["entry"]["passed_topic_count"],
        "토픽 적재 수 불일치",
    )

    require(
        evidence_count == bundle["entry"]["raw_evidence_count"],
        "근거 적재 수 불일치",
    )

    require(
        setting_count == bundle["entry"]["passed_setting_count"],
        "시대정보 적재 수 불일치",
    )

    cur.execute(
        """
        UPDATE enrichment.extraction_job

        SET status = 'SUCCESS',
            attempt_count = 1,
            updated_at = NOW()

        WHERE job_id = %s
        """,
        (job_id,),
    )

    publish_release(
        cur,
        cid,
        input_id,
        job_id,
        run_id,
        RELEASE_VERSION,
        replace_current=False,
    )

    return {
        "status": "IMPORTED",
        "topics": topic_count,
        "evidence": evidence_count,
        "settings": setting_count,
        "relative": relative_count,
    }


# ============================================================
# 04. 실행
# ============================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--run",
        action="store_true",
    )

    args = parser.parse_args()

    report = read_json(REPORT_PATH)

    entries = report["contents"]

    require(
        len(entries) == 20,
        "최종 파일럿 작품 수 불일치",
    )

    require(
        len({
            e["content_id"]
            for e in entries
        }) == 20,
        "중복 작품 발견",
    )

    bundles = []

    topic_total = 0
    evidence_total = 0
    setting_total = 0

    for entry in entries:

        bundle = load_bundle(entry)

        bundles.append(bundle)

        topic_total += len(bundle["topics"])

        evidence_total += sum(
            len(t["evidence_records"])
            for t in bundle["topics"]
        )

        setting_total += len(bundle["settings"])

        print(
            "[PASS]",
            entry["content_id"],
            entry["title"],
        )

    require(
        (topic_total, evidence_total, setting_total)
        == (107, 151, 12),
        "최종 집계 수 불일치",
    )

    print("\n=== 파일럿 적재 대상 ===")
    print("작품:", len(bundles))
    print("토픽:", topic_total)
    print("근거:", evidence_total)
    print("시대정보:", setting_total)

    if not args.run:

        print("\n[DRY RUN]")
        print("DB 변경 없음")
        print("LLM 호출 없음")

        return

    import psycopg
    from psycopg.rows import dict_row

    dsn = os.environ.get(
        "ENRICHMENT_DB_DSN"
    )

    require(
        bool(dsn),
        "ENRICHMENT_DB_DSN 환경변수 필요",
    )

    # 20편 전체를 하나의 트랜잭션으로 적재
    # 중간 오류 발생 시 전체 롤백
    with psycopg.connect(
        dsn,
        row_factory=dict_row,
    ) as conn:

        with conn.cursor() as cur:

            cur.execute(
                """
                SELECT config_id, parameters
                FROM enrichment.pipeline_config
                WHERE config_hash = %s
                """,
                (EXPECTED_HASH,),
            )

            config_row = cur.fetchone()

            require(
                config_row is not None,
                "E05 Config 등록 필요",
            )

            require(
                config_row["parameters"][
                    "original_config"
                ] == bundles[0]["config"],
                "DB Config 내용 불일치",
            )

            config_id = config_row["config_id"]

            for bundle in bundles:

                stats = import_one(
                    cur,
                    bundle,
                    config_id,
                )

                print(
                    bundle["entry"]["title"],
                    stats,
                )

    print("\nDB COMMIT 완료")
    print("LLM 호출 없음")


if __name__ == "__main__":
    main()