import argparse
import json
import os
import sys
import time

from pathlib import Path
from uuid import uuid4
from collections import Counter

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


ROOT = Path(__file__).resolve().parents[3]

sys.path.insert(0, str(ROOT))

from target_selection import (
    TARGETS,
    target_filter,
    target_order,
)

from storage import (
    insert_row,
    save_topics,
    save_settings,
    publish_release,
)

from run_extraction import (
    execute_extraction,
    UncertainExecutionError,
    CONFIG_HASH,
)

from storage import ActiveReleaseExists

from build_relations.enrichment_v2.production.content_policy_guard import require_eligible, ContentPolicyDenied


LEASE_SECONDS = 1800

RELEASE_VERSION = (
    "semantic-expansion-v3.2.1"
)

RETRY_DELAY_SECONDS = 120


# ============================================================
# 01. DB 연결
# ============================================================

def connect():

    dsn = os.environ.get(
        "ENRICHMENT_DB_DSN"
    )

    if not dsn:
        raise RuntimeError(
            "ENRICHMENT_DB_DSN 환경변수 필요"
        )

    return psycopg.connect(
        dsn,
        row_factory=dict_row,
    )


# ============================================================
# 02. 작업 선점 및 실행 이력 등록
# ============================================================

class AlreadyReleasedError(RuntimeError):
    pass


def require_unreleased(cur, content_id):
    cur.execute(
        "SELECT 1 FROM enrichment.content_release WHERE content_id = %s AND is_current = TRUE LIMIT 1",
        (content_id,),
    )
    if cur.fetchone() is not None:
        raise AlreadyReleasedError("Already released; existing release preserved")


def get_config_id():
    with connect() as conn:
        row = conn.execute(
            "SELECT config_id FROM enrichment.pipeline_config WHERE config_hash = %s",
            (CONFIG_HASH,),
        ).fetchone()
        if row is None:
            raise RuntimeError("Config not registered")
        return row["config_id"]


def skip_released_jobs(config_id, target):
    # Only unowned queue entries for the selected config and target.
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(f"""
                UPDATE enrichment.extraction_job ej
                SET status = 'SKIPPED', worker_id = NULL, lease_until = NULL,
                    next_retry_at = NULL, last_error = 'Already released', updated_at = NOW()
                FROM enrichment.content_input ci
                WHERE ci.input_id = ej.input_id AND ej.config_id = %s
                  AND ej.status IN ('PENDING', 'RETRY')
                  AND ej.worker_id IS NULL AND ej.lease_until IS NULL
                  AND ({target_filter(target, 'ci.content_id')})
                  AND content_policy_v1.is_eligible(ci.content_id, 'enrichment')
                  AND EXISTS (SELECT 1 FROM enrichment.content_release r
                              WHERE r.content_id = ci.content_id AND r.is_current = TRUE)
                """, (config_id,))
            return cur.rowcount


def claim_job(worker_id, target, config_id):

    with connect() as conn:

        with conn.cursor() as cur:

            cur.execute(
                f"""
                SELECT ej.job_id

                FROM enrichment.extraction_job ej

                JOIN enrichment.pipeline_config pc
                    ON ej.config_id = pc.config_id
                JOIN enrichment.content_input ci
                    ON ci.input_id = ej.input_id

                LEFT JOIN LATERAL (
                    SELECT MIN(priority) AS priority

                    FROM enrichment.preparation_job pj

                    WHERE pj.input_id = ej.input_id

                      AND pj.status = 'SUCCESS'

                ) p ON TRUE

                WHERE ej.status IN (
                    'PENDING', 'RETRY'
                )

                  AND pc.config_hash = %s
                  AND ej.config_id = %s
                  AND NOT EXISTS (
                      SELECT 1 FROM enrichment.content_release r
                      WHERE r.content_id = ci.content_id AND r.is_current = TRUE
                  )

                  AND ej.attempt_count
                      < ej.max_attempts

                  AND (
                      ej.next_retry_at IS NULL

                      OR ej.next_retry_at <= NOW()
                  )

                  AND content_policy_v1.is_eligible(
                        ci.content_id, 'enrichment'
                    )
                    AND ({target_filter(target, 'ci.content_id')})
                ORDER BY
                    {target_order(target, 'ci.content_id')}
                    COALESCE(p.priority, 50),
                    ej.job_id

                LIMIT 1

                FOR UPDATE OF ej SKIP LOCKED
                """,
                (CONFIG_HASH, config_id),
            )

            selected = cur.fetchone()

            if selected is None:

                return None

            job_id = selected["job_id"]

            cur.execute(
                """
                UPDATE enrichment.extraction_job

                SET status = 'RUNNING',

                    attempt_count =
                        attempt_count + 1,

                    worker_id = %s,

                    lease_until = NOW()
                        + (
                            %s
                            * INTERVAL '1 second'
                        ),

                    next_retry_at = NULL,

                    updated_at = NOW()

                WHERE job_id = %s

                RETURNING *
                """,
                (
                    worker_id,
                    LEASE_SECONDS,
                    job_id,
                ),
            )

            job = cur.fetchone()

            run_id = insert_row(
                cur,
                "extraction_run",
                {
                    "job_id": job_id,

                    "attempt_no": (
                        job["attempt_count"]
                    ),

                    "status": "STARTED",
                },
                "run_id",
            )

            cur.execute(
                """
                SELECT *

                FROM enrichment.content_input

                WHERE input_id = %s
                """,
                (job["input_id"],),
            )

            record = cur.fetchone()

            return {
                **record,
                **job,
                "run_id": run_id,
            }


# ============================================================
# 03. 작업 소유권 검증
# ============================================================

def lock_owned_job(cur, job):

    cur.execute(
        """
        SELECT *

        FROM enrichment.extraction_job

        WHERE job_id = %s

          AND worker_id = %s

          AND attempt_count = %s

          AND status = 'RUNNING'

          AND lease_until > NOW()

        FOR UPDATE
        """,
        (
            job["job_id"],
            job["worker_id"],
            job["attempt_count"],
        ),
    )

    row = cur.fetchone()

    if row is None:

        raise RuntimeError(
            "작업 소유권 또는 lease 만료"
        )

    return row


# ============================================================
# 04. 성공 결과 적재
# ============================================================

def complete_job(job, bundle):

    result = bundle["result"]

    validation = result["validation"]

    cid = job["content_id"]

    with connect() as conn:

        with conn.cursor() as cur:

            # 기존 storage.py와 동일한 잠금 순서

            cur.execute(
                """
                SELECT content_id

                FROM enrichment.lock_content(%s)
                """,
                (cid,),
            )

            if cur.fetchone() is None:

                raise ValueError(
                    "작품이 존재하지 않음"
                )

            lock_owned_job(cur, job)

            require_eligible(cur, cid)
            require_unreleased(cur, cid)

            # 먼저 실행 상태 SUCCESS 처리
            # 이후 토픽 FK 조건 충족

            cur.execute(
                """
                UPDATE enrichment.extraction_run

                SET status = 'SUCCESS',

                    provider_request_id = %s,

                    response_model = %s,

                    request_payload = %s,

                    raw_response = %s,

                    parsed_response = %s,

                    token_usage = %s,

                    elapsed_seconds = %s,

                    started_at = %s,

                    completed_at = %s

                WHERE run_id = %s

                  AND status = 'STARTED'

                RETURNING run_id
                """,
                (
                    result["provider_request_id"],

                    result["response_model"],

                    Jsonb({
                        "request": bundle["request"],

                        "original_run_id": (
                            result["run_id"]
                        ),

                        "result_path": (
                            bundle["result_path"]
                        ),

                        "request_hash": (
                            result["request_hash"]
                        ),

                        "keyword_mapping_hash": (
                            result[
                                "keyword_mapping_hash"
                            ]
                        ),
                    }),

                    json.dumps(
                        result["raw_response"],
                        ensure_ascii=False,
                        allow_nan=False,
                    ),

                    Jsonb(
                        validation["parsed_response"]
                    ),

                    (
                        Jsonb(result["token_usage"])

                        if result.get("token_usage")
                        is not None

                        else None
                    ),

                    result["elapsed_seconds"],

                    result["started_at"],

                    result["completed_at"],

                    job["run_id"],
                ),
            )

            if cur.fetchone() is None:

                raise RuntimeError(
                    "실행 상태 변경 실패"
                )

            topic_count, evidence_count = (
                save_topics(
                    cur,
                    job["run_id"],
                    validation["topics"],
                )
            )

            setting_count, relative_count = (
                save_settings(
                    cur,
                    job["run_id"],
                    validation["historical_settings"],
                )
            )

            cur.execute(
                """
                UPDATE enrichment.extraction_job

                SET status = 'SUCCESS',

                    worker_id = NULL,

                    lease_until = NULL,

                    next_retry_at = NULL,

                    last_error = NULL,

                    updated_at = NOW()

                WHERE job_id = %s
                """,
                (job["job_id"],),
            )

            # 기존 활성 결과는 자동 덮어쓰지 않는다.

            release_id = publish_release(
                cur,

                cid,

                job["input_id"],

                job["job_id"],

                job["run_id"],

                RELEASE_VERSION,

                replace_current=False,
            )

    return {
        "status": "SUCCESS",

        "content_id": cid,

        "topics": topic_count,

        "evidence": evidence_count,

        "settings": setting_count,

        "relative": relative_count,

        "release_id": release_id,

        "token_usage": result.get(
            "token_usage"
        ),
    }


# ============================================================
# 05. 실패 및 불확실한 실행 처리
# ============================================================

def fail_job(
    job,
    error,
    run_status="FAILED",
    bundle=None,
    allow_retry=False,
):

    result = (
        bundle["result"]
        if bundle
        else {}
    )

    with connect() as conn:

        with conn.cursor() as cur:

            row = lock_owned_job(
                cur, job
            )

            error_message = str(error)[:3000]

            job_status = (
                "RETRY"

                if allow_retry

                and row["attempt_count"]
                < row["max_attempts"]

                else "FAILED"
            )

            if isinstance(error, (ContentPolicyDenied, AlreadyReleasedError, ActiveReleaseExists)):
                job_status = "SKIPPED"

            raw_response = result.get(
                "raw_response"
            )

            if (
                run_status == "INVALID_OUTPUT"
                and raw_response is None
            ):

                run_status = "FAILED"

            request_payload = (
                Jsonb({
                    "request": bundle["request"],

                    "original_run_id": (
                        result["run_id"]
                    ),

                    "result_path": (
                        bundle["result_path"]
                    ),

                    "request_hash": (
                        result["request_hash"]
                    ),
                })

                if bundle
                else None
            )

            cur.execute(
                """
                UPDATE enrichment.extraction_run

                SET status = %s,

                    error_type = %s,

                    error_message = %s,

                    raw_response = %s,

                    provider_request_id = %s,

                    response_model = %s,

                    request_payload = %s,

                    token_usage = %s,

                    elapsed_seconds = %s,

                    completed_at = NOW()

                WHERE run_id = %s

                  AND status = 'STARTED'

                RETURNING run_id
                """,
                (
                    run_status,

                    type(error).__name__,

                    error_message,

                    (
                        json.dumps(
                            raw_response,
                            ensure_ascii=False,
                        )

                        if raw_response is not None
                        else None
                    ),

                    result.get("provider_request_id"),

                    result.get("response_model"),

                    request_payload,

                    (
                        Jsonb(result["token_usage"])

                        if result.get("token_usage")
                        is not None

                        else None
                    ),

                    result.get("elapsed_seconds"),

                    job["run_id"],
                ),
            )

            if cur.fetchone() is None:

                raise RuntimeError(
                    "실패 상태 기록 불가"
                )

            cur.execute(
                """
                UPDATE enrichment.extraction_job

                SET status = %s,

                    worker_id = NULL,

                    lease_until = NULL,

                    last_error = %s,

                    next_retry_at = CASE

                        WHEN %s = 'RETRY'

                            THEN NOW()
                            + (
                                %s
                                * INTERVAL '1 second'
                            )

                        ELSE NULL
                    END,

                    updated_at = NOW()

                WHERE job_id = %s
                """,
                (
                    job_status,

                    error_message,

                    job_status,

                    RETRY_DELAY_SECONDS,

                    job["job_id"],
                ),
            )

    return job_status


# ============================================================
# 06. 중단된 Worker 확인
# ============================================================

def recover_expired_jobs(config_id, target):

    with connect() as conn:

        with conn.cursor() as cur:

            cur.execute(
                f"""
                SELECT ej.job_id, ej.attempt_count
                FROM enrichment.extraction_job ej
                JOIN enrichment.content_input ci ON ci.input_id = ej.input_id
                WHERE ej.status = 'RUNNING' AND ej.lease_until <= NOW()
                  AND ej.config_id = %s
                  AND ({target_filter(target, 'ci.content_id')})
                FOR UPDATE OF ej SKIP LOCKED
                """, (config_id,)
            )

            jobs = cur.fetchall()

            for job in jobs:

                cur.execute(
                    """
                    UPDATE enrichment.extraction_run

                    SET status = 'UNKNOWN',

                        completed_at = NOW(),

                        error_type = 'LeaseExpired',

                        error_message =
                            'Previous worker expired'

                    WHERE job_id = %s

                      AND attempt_no = %s

                      AND status = 'STARTED'
                    """,
                    (
                        job["job_id"],
                        job["attempt_count"],
                    ),
                )

                cur.execute(
                    """
                    UPDATE enrichment.extraction_job

                    SET status = 'FAILED',

                        worker_id = NULL,

                        lease_until = NULL,

                        next_retry_at = NULL,

                        last_error =
                            'Previous execution uncertain',

                        updated_at = NOW()

                    WHERE job_id = %s
                    """,
                    (job["job_id"],),
                )

    if jobs:

        print(
            "중단 작업 확인 필요:",
            len(jobs),
        )


# ============================================================
# 07. 실행 상태 조회
# ============================================================

def print_queue():

    with connect() as conn:

        rows = conn.execute(
            """
            SELECT status, COUNT(*) AS count

            FROM enrichment.extraction_job

            GROUP BY status

            ORDER BY status
            """
        ).fetchall()

    print("\n=== LLM 추출 Queue ===")

    for row in rows:

        print(dict(row))


# ============================================================
# 08. Worker 실행
# ============================================================

def run_worker(args):

    worker_id = (
        f"extract-{uuid4().hex[:12]}"
    )

    stats = Counter()

    processed = 0

    consecutive_errors = 0

    print("Worker:", worker_id)

    recover_expired_jobs(args.config_id, args.target)
    stats["SKIPPED"] += skip_released_jobs(args.config_id, args.target)

    while (
        args.limit is None

        or processed < args.limit
    ):

        job = claim_job(worker_id, args.target, args.config_id)

        if job is None:

            stats["SKIPPED"] += skip_released_jobs(args.config_id, args.target)
            if not args.watch:

                print(
                    "현재 처리 가능한 작업 없음"
                )

                break

            time.sleep(5)

            recover_expired_jobs(args.config_id, args.target)

            continue

        processed += 1

        print(
            f"\n[{processed}] "
            f"content={job['content_id']} "
            f"job={job['job_id']} "
            f"attempt={job['attempt_count']}",
            flush=True,
        )

        bundle = None

        try:

            with connect() as policy_conn:
                with policy_conn.cursor() as policy_cur:
                    require_eligible(policy_cur, job['content_id'])
                    require_unreleased(policy_cur, job['content_id'])

            bundle = execute_extraction(
                job
            )

            result = bundle["result"]

            if result["status"] == "SUCCESS":

                with connect() as policy_conn:
                    with policy_conn.cursor() as policy_cur:
                        require_eligible(policy_cur, job['content_id'])

                summary = complete_job(
                    job, bundle
                )

                print(summary)

                stats["SUCCESS"] += 1

                consecutive_errors = 0

            else:

                # API 오류의 성격을 확인하지 않은 채
                # 대량 재시도하지 않는다.

                status = result["status"]

                if status not in (
                    "FAILED",
                    "INVALID_OUTPUT",
                    "UNKNOWN",
                ):

                    status = "UNKNOWN"

                fail_job(
                    job,

                    RuntimeError(
                        result.get("error_message")
                        or result.get("error")
                        or status
                    ),

                    run_status=status,

                    bundle=bundle,

                    allow_retry=(
                        status == "INVALID_OUTPUT"
                    ),
                )

                stats[status] += 1

                consecutive_errors += 1

                if status == "UNKNOWN":
                    break

                if status == "FAILED":
                    error_message = str(
                        result.get("error_message")
                        or result.get("error")
                        or ""
                    )

                    is_local_file_error = (
                        error_message.startswith("PermissionError:")
                        and "[WinError 5]" in error_message
                        and ".tmp" in error_message
                        and "result.json" in error_message
                    )

                    if is_local_file_error:
                        print(
                            "[SKIP] 로컬 결과 파일 저장 오류. "
                            "다음 콘텐츠 처리 예정"
                        )
                    else:
                        print("API 실패 원인 확인 필요")
                        break

        except KeyboardInterrupt:

            print("\n사용자 중단")

            fail_job(
                job,

                RuntimeError(
                    "사용자 중단: 실행 결과 확인 필요"
                ),

                run_status="UNKNOWN",

                bundle=bundle,
            )

            break

        except (AlreadyReleasedError, ActiveReleaseExists) as error:

            fail_job(job, error, run_status="FAILED", bundle=bundle, allow_retry=False)
            stats["SKIPPED"] += 1
            consecutive_errors = 0
            print("SKIPPED:", str(error))
            continue

        except ContentPolicyDenied as error:

            fail_job(
                job,
                error,
                run_status="FAILED",
                bundle=bundle,
                allow_retry=False,
            )

            stats["POLICY_SKIPPED"] += 1
            print("POLICY_SKIPPED", str(error))
            continue

        except UncertainExecutionError as error:

            fail_job(
                job,

                error,

                run_status="UNKNOWN",
            )

            stats["UNKNOWN"] += 1

            print(error)

            break

        except Exception as error:

            # API 결과는 성공했지만 DB 적재가 실패한 경우
            # 기존 성공 JSON을 다음 실행에서 재사용 가능

            fail_job(
                job,

                error,

                bundle=bundle,

                allow_retry=(
                    bundle is not None

                    and bundle["result"]["status"]
                    == "SUCCESS"
                ),
            )

            print(
                type(error).__name__,
                str(error),
            )

            stats["FAILED"] += 1

            consecutive_errors += 1

            # DB 저장 오류는 추가 처리 전에 확인

            break

        if consecutive_errors >= 3:

            print(
                "연속 실패 제한 도달. Worker 종료"
            )

            break

        if args.delay > 0:

            time.sleep(args.delay)

    print("\n=== LLM Worker 결과 ===")

    print("처리 시도:", processed)

    print(dict(stats))


# ============================================================
# 09. CLI
# ============================================================

def main():

    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--target",
        choices=TARGETS,
        default="all",
    )

    parser.add_argument(
        "--limit",
        type=int,
    )

    parser.add_argument(
        "--delay",
        type=float,
        default=1.0,
    )

    parser.add_argument(
        "--watch",
        action="store_true",
    )

    parser.add_argument(
        "--run",
        action="store_true",
    )

    parser.add_argument("--config-id", type=int, required=True)

    args = parser.parse_args()
    if args.run and args.target == "all":
        parser.error("Explicit target required for writes")

    if (
        args.limit is not None

        and args.limit <= 0
    ):

        parser.error(
            "--limit은 양수여야 함"
        )

    if args.delay < 0:

        parser.error(
            "--delay는 0 이상이어야 함"
        )

    actual_config_id = get_config_id()
    if actual_config_id != args.config_id:
        parser.error(f"Config mismatch: expected {args.config_id}, actual {actual_config_id}; no work claimed")
    print("Config ID:", actual_config_id)
    print_queue()

    if not args.run:

        print("\n[DRY RUN]")

        print("DB 변경 없음")

        print("LLM 호출 없음")

        return

    run_worker(args)


if __name__ == "__main__":
    main()