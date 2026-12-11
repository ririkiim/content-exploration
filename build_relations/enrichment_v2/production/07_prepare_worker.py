import argparse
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

from prepare_input import (
    prepare_content,
    InsufficientSourceError,
)

from storage import (
    save_input,
    get_or_create_job,
    ExtractionConfigConflict,
)


# ============================================================
# 01. 설정
# ============================================================

import os

from run_extraction import CONFIG_HASH

from build_relations.enrichment_v2.production.content_policy_guard import require_eligible, ContentPolicyDenied

LEASE_SECONDS = 1800

RETRY_DELAY_SECONDS = 60

WORKER_LOCK = 3210801


class LostLeaseError(Exception):
    pass


# ============================================================
# 02. DB 연결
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


def get_config_id():

    with connect() as conn:

        row = conn.execute(
            """
            SELECT config_id
            FROM enrichment.pipeline_config
            WHERE config_hash = %s
            """,
            (CONFIG_HASH,),
        ).fetchone()

        if row is None:
            raise RuntimeError(
                "Config 등록 필요"
            )

        return row["config_id"]


# ============================================================
# 03. 중단된 작업 복구
# ============================================================

def recover_expired_jobs(target):

    with connect() as conn:

        rows = conn.execute(
            f"""
            UPDATE enrichment.preparation_job

            SET status = CASE
                    WHEN attempt_count < max_attempts
                        THEN 'RETRY'
                    ELSE 'FAILED'
                END,

                worker_id = NULL,
                lease_until = NULL,

                next_retry_at = CASE
                    WHEN attempt_count < max_attempts
                        THEN NOW()
                    ELSE NULL
                END,

                completed_at = CASE
                    WHEN attempt_count >= max_attempts
                        THEN NOW()
                    ELSE NULL
                END,

                last_error = 'Previous worker lease expired',
                updated_at = NOW()

            WHERE status = 'RUNNING'
              AND lease_until <= NOW()
              AND ({target_filter(target, 'preparation_job.content_id')})

            RETURNING preparation_id, status
            """
        ).fetchall()

    if rows:

        print(
            "중단 작업 복구:",
            dict(Counter(
                r["status"] for r in rows
            )),
        )

    return len(rows)


# ============================================================
# 04. 작업 선점
# ============================================================

def claim_job(worker_id, wiki_mode, target="all"):

    with connect() as conn:

        row = conn.execute(
            f"""
            WITH selected AS (

                SELECT preparation_id

                FROM enrichment.preparation_job

                WHERE status IN (
                    'PENDING',
                    'RETRY'
                )

                  AND attempt_count < max_attempts

                  AND (
                      next_retry_at IS NULL
                      OR next_retry_at <= NOW()
                  )

                  AND (
                      %s = 'all'

                      OR (
                          %s = 'db-only'
                          AND wiki_policy = 'DB_ONLY'
                      )

                      OR (
                          %s = 'wiki'
                          AND wiki_policy = 'AUTO'
                      )
                  )

                  AND content_policy_v1.is_eligible(
                        preparation_job.content_id, 'enrichment'
                    )
                    AND ({target_filter(target, 'preparation_job.content_id')})
                ORDER BY
                    {target_order(target, 'preparation_job.content_id')}
                    priority,
                    next_retry_at NULLS FIRST,
                    preparation_id

                LIMIT 1

                FOR UPDATE SKIP LOCKED
            )

            UPDATE enrichment.preparation_job pj

            SET status = 'RUNNING',

                attempt_count =
                    pj.attempt_count + 1,

                worker_id = %s,

                lease_until = NOW()
                    + (%s * INTERVAL '1 second'),

                next_retry_at = NULL,

                updated_at = NOW()

            FROM selected

            WHERE pj.preparation_id =
                selected.preparation_id

            RETURNING pj.*
            """,
            (
                wiki_mode,
                wiki_mode,
                wiki_mode,
                worker_id,
                LEASE_SECONDS,
            ),
        ).fetchone()

    return row


# ============================================================
# 05. 작업 소유권 검증
# ============================================================

def lock_owned_job(cur, job):

    cur.execute(
        """
        SELECT *

        FROM enrichment.preparation_job

        WHERE preparation_id = %s

          AND status = 'RUNNING'

          AND worker_id = %s

          AND attempt_count = %s

          AND lease_until > NOW()

        FOR UPDATE
        """,
        (
            job["preparation_id"],
            job["worker_id"],
            job["attempt_count"],
        ),
    )

    row = cur.fetchone()

    if row is None:

        raise LostLeaseError(
            "작업 소유권 또는 lease 만료"
        )

    return row


# ============================================================
# 06. 입력 준비 성공 처리
# ============================================================

def complete_job(job, prepared, config_id):

    record = prepared["record"]

    cid = job["content_id"]

    if record["content_id"] != cid:

        raise ValueError(
            "작업과 입력 Content ID 불일치"
        )

    with connect() as conn:

        with conn.cursor() as cur:

            # 작품 단위 동시 게시·등록 충돌 방지

            cur.execute(
                """
                SELECT content_id

                FROM enrichment.lock_content(%s)
                """,
                (cid,),
            )

            if cur.fetchone() is None:

                raise ValueError(
                    f"존재하지 않는 작품: {cid}"
                )

            current_job = lock_owned_job(
                cur, job
            )

            require_eligible(cur, cid)

            # 준비 작업 중 이미 게시된 작품이면
            # 신규 추출을 중복 등록하지 않음

            cur.execute(
                """
                SELECT release_id

                FROM enrichment.content_release

                WHERE content_id = %s

                  AND is_current = TRUE
                """,
                (cid,),
            )

            if cur.fetchone():

                cur.execute(
                    """
                    UPDATE enrichment.preparation_job

                    SET status = 'SKIPPED',

                        worker_id = NULL,
                        lease_until = NULL,

                        completed_at = NOW(),
                        updated_at = NOW(),

                        last_error =
                            'Already released'

                    WHERE preparation_id = %s
                    """,
                    (job["preparation_id"],),
                )

                return {
                    "status": "SKIPPED"
                }

            # --------------------------------------------
            # 입력 저장
            # --------------------------------------------

            input_id = save_input(
                cur, record
            )

            # --------------------------------------------
            # LLM 추출 작업 등록
            # --------------------------------------------

            extraction_job = get_or_create_job(
                cur,
                input_id,
                config_id,
            )

            extraction_job_id = (
                extraction_job["job_id"]
                if extraction_job is not None else None
            )

            # --------------------------------------------
            # 준비 결과 기록
            # --------------------------------------------

            audit = {
                **current_job["audit_payload"],

                "input_path": (
                    prepared["input_path"]
                ),

                "input_hash": (
                    record["input_hash"]
                ),

                "keyword_mapping_hash": (
                    record["keyword_mapping_hash"]
                ),

                "description_chars": (
                    record["description_chars"]
                ),

                "wiki_chars": (
                    record["wiki_chars"]
                ),

                "toc_chars": (
                    record["toc_chars"]
                ),

                "wiki_collection": (
                    prepared["wiki_result"]
                ),

                "extraction_job_id": extraction_job_id,
                "extraction_dispatch": (
                    "ALREADY_RELEASED"
                    if extraction_job is None else "LINKED"
                ),
                "extraction_config_id": (
                    extraction_job["config_id"]
                    if extraction_job is not None else None
                ),
                "extraction_input_id": (
                    extraction_job["input_id"]
                    if extraction_job is not None else None
                ),
            }

            cur.execute(
                """
                UPDATE enrichment.preparation_job

                SET status = 'SUCCESS',

                    input_id = %s,

                    wiki_status = %s,

                    audit_payload = %s,

                    worker_id = NULL,
                    lease_until = NULL,
                    next_retry_at = NULL,

                    last_error = NULL,

                    completed_at = NOW(),
                    updated_at = NOW()

                WHERE preparation_id = %s
                """,
                (
                    input_id,
                    prepared["wiki_status"],
                    Jsonb(audit),
                    job["preparation_id"],
                ),
            )

    return {
        "status": "SUCCESS",
        "input_id": input_id,
        "extraction_job_id": extraction_job_id,

        "description_chars": (
            record["description_chars"]
        ),

        "wiki_chars": record["wiki_chars"],

        "wiki_status": (
            prepared["wiki_status"]
        ),
    }


# ============================================================
# 07. 실패·보류 처리
# ============================================================

def fail_job(job, error, held=False):

    with connect() as conn:

        with conn.cursor() as cur:

            row = lock_owned_job(
                cur, job
            )

            if held:

                status = "HELD"

            elif (
                row["attempt_count"]
                < row["max_attempts"]
            ):

                status = "RETRY"

            else:

                status = "FAILED"

            cur.execute(
                """
                UPDATE enrichment.preparation_job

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

                    completed_at = CASE
                        WHEN %s = 'RETRY'
                            THEN NULL
                        ELSE NOW()
                    END,

                    updated_at = NOW()

                WHERE preparation_id = %s
                """,
                (
                    status,

                    f"{type(error).__name__}: "
                    f"{error}"[:3000],

                    status,
                    RETRY_DELAY_SECONDS,
                    status,

                    job["preparation_id"],
                ),
            )

    return status


# ============================================================
# 08. 대기 작업 현황
# ============================================================

def print_queue():

    with connect() as conn:

        rows = conn.execute(
            """
            SELECT

                status,
                priority_group,
                wiki_policy,

                COUNT(*) AS count

            FROM enrichment.preparation_job

            GROUP BY
                status,
                priority_group,
                wiki_policy

            ORDER BY
                status,
                priority_group,
                wiki_policy
            """
        ).fetchall()

    print("\n=== 준비 작업 현황 ===")

    for row in rows:
        print(dict(row))

    print(
        "전체:",
        sum(r["count"] for r in rows),
    )


# ============================================================
# 09. Worker 실행
# ============================================================

def run_worker(args, config_id):

    worker_id = (
        f"prepare-{uuid4().hex[:12]}"
    )

    stats = Counter()

    processed = 0

    print("Worker:", worker_id)

    print("Config ID:", config_id)

    print("Wiki mode:", args.wiki_mode)

    print("처리 한도:", args.limit)

    recover_expired_jobs(args.target)

    while (
        args.limit is None
        or processed < args.limit
    ):

        job = claim_job(
            worker_id,
            args.wiki_mode,
            args.target,
        )

        if job is None:

            if not args.watch:

                print(
                    "\n현재 처리 가능한 준비 작업 없음"
                )

                break

            time.sleep(5)

            recover_expired_jobs(args.target)

            continue

        processed += 1

        cid = job["content_id"]

        print(
            f"\n[{processed}] "
            f"content={cid} "
            f"job={job['preparation_id']} "
            f"attempt={job['attempt_count']} "
            f"policy={job['wiki_policy']}",
            flush=True,
        )

        started = time.monotonic()

        try:

            with connect() as policy_conn:
                with policy_conn.cursor() as policy_cur:
                    require_eligible(policy_cur, cid)

            prepared = prepare_content(
                content_id=cid,

                preparation_id=(
                    job["preparation_id"]
                ),

                attempt_no=(
                    job["attempt_count"]
                ),

                wiki_policy=job["wiki_policy"],
            )

            result = complete_job(
                job,
                prepared,
                config_id,
            )

            status = result["status"]

            print(result)

        except LostLeaseError as error:

            status = "LOST_LEASE"

            print(str(error))

        except (InsufficientSourceError, ContentPolicyDenied, ExtractionConfigConflict) as error:

            try:

                status = fail_job(
                    job,
                    error,
                    held=True,
                )

            except LostLeaseError:

                status = "LOST_LEASE"

            print(status, str(error))

        except Exception as error:

            try:

                status = fail_job(
                    job,
                    error,
                )

            except LostLeaseError:

                status = "LOST_LEASE"

            print(status, str(error))

        stats[status] += 1

        print(
            "소요 시간:",
            round(
                time.monotonic() - started,
                2,
            ),
            "초",
        )

        if status == "LOST_LEASE":

            print(
                "작업 소유권 문제로 Worker 종료"
            )

            break

        if args.delay > 0:

            time.sleep(args.delay)

    print("\n=== 준비 Worker 결과 ===")

    print("처리 시도:", processed)

    print(dict(stats))

    print("LLM 호출 없음")


# ============================================================
# 10. CLI
# ============================================================

def main():

    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--target",
        choices=TARGETS,
        default="all",
    )

    parser.add_argument(
        "--wiki-mode",
        choices=[
            "all",
            "db-only",
            "wiki",
        ],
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

    if args.limit is not None and args.limit <= 0:

        parser.error(
            "--limit은 양수여야 함"
        )

    if args.delay < 0:

        parser.error(
            "--delay는 0 이상이어야 함"
        )

    config_id = get_config_id()
    if config_id != args.config_id:
        parser.error(f"Config mismatch: expected {args.config_id}, actual {config_id}; no work claimed")

    print_queue()

    if not args.run:

        print("\n[DRY RUN]")

        print("DB 변경 없음")

        print("LLM 호출 없음")

        return

    # 기본 모드는 기존 단독 실행 정책 유지
    # 명시적 병렬 모드에서만 경로별 2개 허용
    parallel = (
        os.getenv("ENRICHMENT_PARALLEL_PREPARE") == "1"
        and args.wiki_mode in ("db-only", "wiki")
    )

    with connect() as guard:
        guard.autocommit = True

        lock_fn = (
            "pg_try_advisory_lock_shared"
            if parallel
            else "pg_try_advisory_lock"
        )

        locked = guard.execute(
            f"SELECT {lock_fn}(%s) AS acquired",
            (WORKER_LOCK,),
        ).fetchone()["acquired"]

        if not locked:
            raise RuntimeError("기존 단독 준비 Worker 실행 중")

        if parallel:
            slots = (
                (1, 2)
                if args.wiki_mode == "db-only"
                else (3, 4)
            )

            acquired_slot = None

            for slot in slots:
                locked = guard.execute(
                    "SELECT pg_try_advisory_lock(%s, %s) AS acquired",
                    (18472031, slot),
                ).fetchone()["acquired"]

                if locked:
                    acquired_slot = slot
                    break

            if acquired_slot is None:
                raise RuntimeError("해당 준비 Worker 슬롯이 모두 사용 중")

            print("Parallel preparation slot:", acquired_slot)

        run_worker(args, config_id)

        # DB 연결 종료 시 세션 advisory lock 자동 해제


if __name__ == "__main__":
    main()