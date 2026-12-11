
import json
import os
import time
import fcntl
import argparse
import importlib

from pathlib import Path
from collections import Counter
from datetime import datetime, timezone


ROOT = Path(__file__).resolve().parents[3]

BASE = (
    ROOT
    / "data/enrichment/enrichment_v2"
    / "embeddings/topics"
)

ce = importlib.import_module(
    "build_relations.enrichment_v2."
    "topic_relations.06_score_all_topic_candidates"
)


# ==========================================
# 1. 서비스 후보 불러오기
# ==========================================

def load_candidates(snapshot_id):

    source = (
        BASE
        / snapshot_id
        / "service_topic_candidates_v1"
    )

    summary = ce.read_json(
        source / "summary.json"
    )

    path = source / "candidates.jsonl"

    ce.check_hash(
        path,
        summary["candidate_file_sha256"],
    )

    assert summary["snapshot_id"] == snapshot_id

    rows = []
    seen = set()

    with path.open(encoding="utf-8") as f:

        for line in f:

            if not line.strip():
                continue

            row = json.loads(line)

            key = ce.pair_key(row)

            assert key not in seen
            assert row["topic_a"] < row["topic_b"]
            assert row["content_a"] != row["content_b"]

            assert row["context_a"].strip()
            assert row["context_b"].strip()

            assert not row["relation_accepted"]

            seen.add(key)

            # 기존 점수 계산 함수의 필수 입력.
            # 실제 위험 판정은 아직 수행하지 않음.

            row["v1_group"] = "SERVICE_UNCLASSIFIED"
            row["risk_flags"] = ["NOT_SCREENED"]

            rows.append(row)

    assert len(rows) == summary["candidate_count"]
    assert rows

    rows.sort(key=ce.pair_key)

    return rows, summary


# ==========================================
# 2. 실행 설정 기록
# ==========================================

def prepare_plan(
    out,
    snapshot_id,
    summary,
    device,
):

    import torch
    import transformers

    plan = {

        "purpose":
            "SERVICE_CROSS_ENCODER_SCORING",

        "snapshot_id":
            snapshot_id,

        "candidate_count":
            summary["candidate_count"],

        "candidate_file_sha256":
            summary["candidate_file_sha256"],

        "model_id":
            ce.MODEL_ID,

        "model_revision":
            ce.MODEL_REVISION,

        "device":
            device,

        "dtype":
            "float32",

        "batch_size":
            ce.BATCH_SIZE,

        "chunk_size":
            ce.CHUNK_SIZE,

        "max_length":
            ce.MAX_LENGTH,

        "score_method":
            "BIDIRECTIONAL_LOGIT_MEAN",

        "torch_version":
            str(torch.__version__),

        "transformers_version":
            transformers.__version__,

        "scorer_code_sha256":
            ce.sha256_file(Path(ce.__file__)),

        "runner_code_sha256":
            ce.sha256_file(Path(__file__)),

        "risk_screening_completed":
            False,

        "quality_evaluation":
            False,

        "automatic_acceptance":
            False,
    }

    path = out / "scoring_plan.json"

    if path.exists():

        if ce.read_json(path) != plan:

            raise RuntimeError(
                "기존 실행 설정과 불일치. "
                "체크포인트 혼합 방지."
            )

        print("[PASS] 기존 실행 설정 일치")

    else:

        ce.atomic_json(path, plan)

    return ce.sha256_file(path)


# ==========================================
# 3. 체크포인트 단위 점수 계산
# ==========================================

def calculate(
    rows,
    chunks,
    plan_hash,
    device_name,
):

    tokenizer = None
    model = None
    device = None

    completed = 0
    resumed = 0

    start_time = time.perf_counter()

    total_chunks = (
        len(rows) + ce.CHUNK_SIZE - 1
    ) // ce.CHUNK_SIZE

    for chunk_index, start in enumerate(
        range(0, len(rows), ce.CHUNK_SIZE),
        1,
    ):

        batch = rows[
            start:start + ce.CHUNK_SIZE
        ]

        path = (
            chunks
            / f"chunk_{chunk_index:06d}.json"
        )

        if path.exists():

            ce.validate_chunk(
                path,
                batch,
                plan_hash,
                device_name,
            )

            resumed += len(batch)

        else:

            # 계산이 필요한 경우에만 모델 로딩

            if model is None:

                tokenizer, model, device = (
                    ce.load_model(device_name)
                )

            scores = ce.score_chunk(
                batch,
                tokenizer,
                model,
                device,
                set(),
            )

            ce.atomic_json(path, {

                "plan_sha256": plan_hash,

                "device": device_name,

                "rows": scores,
            })

            ce.validate_chunk(
                path,
                batch,
                plan_hash,
                device_name,
            )

        completed += len(batch)

        elapsed = (
            time.perf_counter() - start_time
        )

        print(
            f"[{chunk_index}/{total_chunks}] "
            f"{completed:,}/{len(rows):,} | "
            f"{completed / len(rows):.2%} | "
            f"재사용 {resumed:,} | "
            f"경과 {elapsed:.1f}초",
            flush=True,
        )

    return resumed


# ==========================================
# 4. 최종 서비스 점수 파일 생성
# ==========================================

def finalize(
    rows,
    chunks,
    out,
    plan_hash,
    device_name,
    resumed,
):

    output = out / "scored_candidates.jsonl"

    temporary = out / "scored_candidates.jsonl.tmp"

    bands = Counter()

    max_tokens = 0
    truncated_pairs = 0
    count = 0

    with temporary.open(
        "w",
        encoding="utf-8",
    ) as f:

        for index, start in enumerate(
            range(0, len(rows), ce.CHUNK_SIZE),
            1,
        ):

            original = rows[
                start:start + ce.CHUNK_SIZE
            ]

            scores = ce.validate_chunk(
                chunks / f"chunk_{index:06d}.json",
                original,
                plan_hash,
                device_name,
            )

            for score, source in zip(
                scores, original
            ):

                # 기존 실험에만 사용하던 필드 제거

                for key in (
                    "v1_group",
                    "primary_score_eligible",
                    "previously_reviewed_work_pair",
                    "risk_flags",
                ):

                    score.pop(key, None)

                score["b03_coverage"] = (
                    source["b03_coverage"]
                )

                score["risk_screening_status"] = (
                    "NOT_SCREENED"
                )

                score["service_activated"] = False

                bands[score["score_band"]] += 1

                length = max(
                    score["input_tokens_ab"],
                    score["input_tokens_ba"],
                )

                max_tokens = max(
                    max_tokens,
                    length,
                )

                truncated_pairs += int(
                    length > ce.MAX_LENGTH
                )

                f.write(
                    json.dumps(
                        score,
                        ensure_ascii=False,
                        allow_nan=False,
                    ) + "\n"
                )

                count += 1

        f.flush()
        os.fsync(f.fileno())

    assert count == len(rows)

    os.replace(temporary, output)

    summary = {

        "created_at":
            datetime.now(timezone.utc).isoformat(),

        "purpose":
            "SERVICE_CROSS_ENCODER_SCORING",

        "candidate_count":
            len(rows),

        "scored_count":
            count,

        "directional_score_count":
            count * 2,

        "checkpoint_reused_count":
            resumed,

        "score_band_counts":
            dict(bands),

        "s1_count":
            bands["S1"],

        "s1_ratio":
            bands["S1"] / count,

        "max_input_tokens":
            max_tokens,

        "truncated_pair_count":
            truncated_pairs,

        "plan_sha256":
            plan_hash,

        "output_sha256":
            ce.sha256_file(output),

        "cross_encoder_completed":
            True,

        "risk_screening_completed":
            False,

        "quality_evaluation_completed":
            False,

        "accepted_count":
            0,

        "service_activated":
            False,

        "db_changed":
            False,

        "llm_api_called":
            False,
    }

    ce.atomic_json(
        out / "summary.json",
        summary,
    )

    print("\n=== 서비스 점수 계산 완료 ===")

    print(json.dumps(
        summary,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n저장:", output)

    print("DB 변경 없음")
    print("LLM API 호출 없음")


# ==========================================
# 5. Main
# ==========================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--snapshot-id",
        required=True,
    )

    parser.add_argument(
        "--device",
        default="mps",
        choices=["mps", "cpu"],
    )

    args = parser.parse_args()

    out = (
        BASE
        / args.snapshot_id
        / "service_topic_candidates_v1"
        / "cross_encoder_v1"
    )

    chunks = out / "chunks"

    chunks.mkdir(
        parents=True,
        exist_ok=True,
    )

    # 동일 스냅샷 중복 실행 방지

    with (out / ".run.lock").open("a") as lock:

        fcntl.flock(
            lock.fileno(),
            fcntl.LOCK_EX | fcntl.LOCK_NB,
        )

        rows, summary = load_candidates(
            args.snapshot_id
        )

        print("=== 서비스 후보 검증 완료 ===")
        print("후보 수:", len(rows))
        print("양방향 추론 수:", len(rows) * 2)

        plan_hash = prepare_plan(
            out,
            args.snapshot_id,
            summary,
            args.device,
        )

        final_summary = out / "summary.json"

        if final_summary.exists():

            saved = ce.read_json(final_summary)

            assert saved["plan_sha256"] == plan_hash
            assert saved["scored_count"] == len(rows)
            assert saved["cross_encoder_completed"]

            ce.check_hash(
                out / "scored_candidates.jsonl",
                saved["output_sha256"],
            )

            print("이미 계산 완료된 스냅샷입니다.")
            return

        resumed = calculate(
            rows,
            chunks,
            plan_hash,
            args.device,
        )

        finalize(
            rows,
            chunks,
            out,
            plan_hash,
            args.device,
            resumed,
        )


if __name__ == "__main__":
    main()
