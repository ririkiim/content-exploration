
import json
import hashlib
import argparse
import tempfile
import time

from pathlib import Path
from collections import Counter
from datetime import datetime, timezone

import numpy as np


ROOT = Path(__file__).resolve().parents[3]

SNAPSHOT_ID = "20261126T112015675981Z"

EVAL_DIR = (
    ROOT
    / "data/enrichment/enrichment_v2"
    / "embeddings/topics"
    / SNAPSHOT_ID
    / "b04_topic_candidates_v1"
    / "evaluation_1"
)

RESULT_DIR = EVAL_DIR / "evaluation_results_v1"

INPUT = RESULT_DIR / "cross_encoder_diagnostic.json"
REPORT = RESULT_DIR / "evaluation_report.json"

BASE = EVAL_DIR / "cross_encoder_v1"
PLAN = BASE / "experiment_plan.json"
OUTPUT = BASE / "results"

MODEL_ID = "BAAI/bge-reranker-v2-m3"

MAX_LENGTH = 512
BATCH_SIZE = 4
BOOTSTRAP_ITERATIONS = 2000
SEED = 20261127
MIN_DELTA_AUC = 0.10

BASELINE_KEYS = (
    "name_similarity",
    "name_context_similarity",
)

NEW_KEY = "cross_encoder_score"


# ==================================================
# 1. 파일 검증
# ==================================================

def sha256_file(path):
    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


def read_json(path):
    return json.loads(
        path.read_text(encoding="utf-8")
    )


def write_json(path, data):
    path.write_text(
        json.dumps(
            data,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        ) + "\n",
        encoding="utf-8",
    )


def load_data():
    report = read_json(REPORT)

    expected = report["output_sha256"][
        INPUT.name
    ]

    if sha256_file(INPUT) != expected:
        raise RuntimeError("진단 데이터 해시 불일치")

    rows = read_json(INPUT)

    if len(rows) != 108:
        raise RuntimeError("진단 표본 수 불일치")

    if len({
        r["sample_id"] for r in rows
    }) != len(rows):
        raise RuntimeError("표본 ID 중복")

    counts = Counter(
        r["diagnostic_label"]
        for r in rows
    )

    if counts != {
        1: 43,
        0: 31,
        None: 34,
    }:
        raise RuntimeError(
            f"평가 라벨 분포 불일치: {counts}"
        )

    for row in rows:
        if row["group"] == "G0_DUPLICATE_RISK":
            raise RuntimeError("G0 표본 발견")

        if row["human_verified"]:
            raise RuntimeError("평가 근거 불일치")

        for side in ("a", "b"):
            context = row[f"context_{side}"]
            name = row[f"topic_name_{side}"]

            if not context.startswith(name + "\n"):
                raise RuntimeError(
                    "기존 문맥 입력 형식 불일치: "
                    + row["sample_id"]
                )

        for key in BASELINE_KEYS:
            if not np.isfinite(row[key]):
                raise RuntimeError(
                    f"유효하지 않은 유사도: {key}"
                )

    rows.sort(key=lambda r: r["sample_id"])

    print("[PASS] 진단 데이터 검증")
    print("전체:", len(rows))
    print("긍정:", counts[1])
    print("부정:", counts[0])
    print("불일치:", counts[None])

    return rows


# ==================================================
# 2. 실험 계획 사전등록
# ==================================================

def prepare():
    from huggingface_hub import HfApi

    if PLAN.exists():
        raise FileExistsError(
            f"기존 실험 계획 보존: {PLAN}"
        )

    load_data()

    # 모델 가중치를 계산하거나 평가하지 않고
    # 사용할 모델의 정확한 revision만 조회
    revision = HfApi().model_info(
        MODEL_ID
    ).sha

    if not revision:
        raise RuntimeError("모델 revision 확인 실패")

    plan = {
        "experiment_key": (
            "b04-cross-encoder-diagnostic-v1"
        ),
        "snapshot_id": SNAPSHOT_ID,
        "created_at": datetime.now(
            timezone.utc
        ).isoformat(),

        "purpose": (
            "EXPLORATORY_RERANKER_DIAGNOSTIC"
        ),

        "model_id": MODEL_ID,
        "model_revision": revision,

        "input_format": (
            "EXISTING_NAME_CONTEXT"
        ),

        "input_fields": [
            "context_a",
            "context_b",
        ],

        "max_length": MAX_LENGTH,
        "batch_size": BATCH_SIZE,

        "direction": "BIDIRECTIONAL_MEAN",

        "score_type": "RAW_LOGIT_MEAN",

        "dtype": "FLOAT32",

        "sample_count": 108,
        "primary_positive": 43,
        "primary_negative": 31,
        "disagreement_count": 34,

        "excluded_g0_count": 9,

        "baselines": list(BASELINE_KEYS),

        "primary_metric": "ROC_AUC",

        "secondary_metrics": [
            "PRECISION_AT_10",
            "PRECISION_AT_20",
            "DIRECTIONAL_SCORE_DIFFERENCE",
        ],

        "success_criteria": {
            "minimum_delta_auc": MIN_DELTA_AUC,
            "comparison": (
                "BEST_OF_BOTH_BASELINES"
            ),
            "paired_bootstrap_ci95_lower_gt": 0,
            "bootstrap_iterations": (
                BOOTSTRAP_ITERATIONS
            ),
            "bootstrap_method": (
                "CLASS_STRATIFIED_PAIRED_ROW"
            ),
            "bootstrap_baseline_selection": (
                "MAX_BASELINE_AUC_PER_RESAMPLE"
            ),
            "seed": SEED,
        },

        "precision_scope": (
            "CONSENSUS_SAMPLE_ONLY"
        ),

        "disagreement_handling": (
            "DESCRIPTIVE_ONLY"
        ),

        "input_sha256": sha256_file(INPUT),
        "report_sha256": sha256_file(REPORT),

        "independent_test_set": False,
        "human_review_completed": False,

        "on_success": (
            "INDEPENDENT_VALIDATION_REQUIRED"
        ),

        "on_failure": (
            "STOP_B04_AUTO_ACCEPTANCE_EXPERIMENT"
        ),

        "v1_policy_changed": False,
        "auto_acceptance_enabled": False,

        "limitations": [
            "LLM consensus is not human ground truth",
            "Consensus selection favors easier cases",
            "Repeated topics and works induce dependence",
            "Row bootstrap is diagnostic only",
            "AUC does not establish service precision",
        ],
    }

    BASE.mkdir(parents=True, exist_ok=True)

    with PLAN.open("x", encoding="utf-8") as f:
        json.dump(
            plan,
            f,
            ensure_ascii=False,
            indent=2,
        )

    print("\n=== 실험 기준 사전등록 완료 ===")
    print("Model:", MODEL_ID)
    print("Revision:", revision)
    print("Plan:", PLAN)
    print("Plan SHA-256:", sha256_file(PLAN))
    print("모델 추론 없음")
    print("DB 변경 없음")


# ==================================================
# 3. 양방향 Cross-Encoder 점수 계산
# ==================================================

def score_pairs(rows, plan, device_name):
    import torch
    import transformers

    from transformers import (
        AutoTokenizer,
        AutoModelForSequenceClassification,
    )

    if device_name == "mps":
        if not torch.backends.mps.is_available():
            raise RuntimeError(
                "MPS 사용 불가. CPU 실행 옵션 확인"
            )

    device = torch.device(device_name)

    revision = plan["model_revision"]

    print("\n=== 모델 로딩 ===")
    print("Model:", plan["model_id"])
    print("Revision:", revision)
    print("Device:", device)

    tokenizer = AutoTokenizer.from_pretrained(
        plan["model_id"],
        revision=revision,
        trust_remote_code=False,
    )

    model = (
        AutoModelForSequenceClassification
        .from_pretrained(
            plan["model_id"],
            revision=revision,
            trust_remote_code=False,
            use_safetensors=True,
        )
        .float()
        .to(device)
        .eval()
    )

    pairs = []

    for row in rows:

        # context에 이미 토픽명이 포함되어 있으므로
        # 이름을 다시 덧붙이지 않음
        a = row["context_a"]
        b = row["context_b"]

        pairs.extend([
            (a, b),
            (b, a),
        ])

    lengths = []

    scores = []

    start = time.monotonic()

    batch_size = plan["batch_size"]

    with torch.inference_mode():

        for offset in range(
            0, len(pairs), batch_size
        ):

            batch = pairs[
                offset:offset + batch_size
            ]

            left = [a for a, b in batch]
            right = [b for a, b in batch]

            untruncated = tokenizer(
                left,
                right,
                truncation=False,
                padding=False,
            )

            lengths.extend(
                len(ids)
                for ids in untruncated["input_ids"]
            )

            inputs = tokenizer(
                left,
                right,
                padding=True,
                truncation=True,
                max_length=plan["max_length"],
                return_tensors="pt",
            )

            inputs = {
                k: v.to(device)
                for k, v in inputs.items()
            }

            logits = model(**inputs).logits

            if logits.numel() != len(batch):
                raise RuntimeError(
                    "예상하지 못한 모델 출력 형식"
                )

            values = (
                logits.reshape(-1)
                .float()
                .cpu()
                .tolist()
            )

            if not all(
                np.isfinite(x) for x in values
            ):
                raise RuntimeError(
                    "모델 점수 NaN/Inf 발생"
                )

            scores.extend(values)

            print(
                f"[{len(scores)}/{len(pairs)}] "
                f"양방향 점수 계산",
                flush=True,
            )

    if len(scores) != len(rows) * 2:
        raise RuntimeError("점수 개수 불일치")

    scored = []

    for index, row in enumerate(rows):

        ab = float(scores[index * 2])
        ba = float(scores[index * 2 + 1])

        scored.append({
            **row,

            "cross_encoder_ab": ab,

            "cross_encoder_ba": ba,

            "cross_encoder_score": (
                (ab + ba) / 2
            ),

            "directional_difference": (
                abs(ab - ba)
            ),

            "input_tokens_ab": (
                lengths[index * 2]
            ),

            "input_tokens_ba": (
                lengths[index * 2 + 1]
            ),
        })

    runtime = {
        "device": str(device),
        "dtype": "FLOAT32",
        "torch_version": torch.__version__,
        "transformers_version": (
            transformers.__version__
        ),
        "numpy_version": np.__version__,
        "pair_count": len(scores),
        "inference_seconds": (
            time.monotonic() - start
        ),
        "truncated_input_count": sum(
            n > plan["max_length"]
            for n in lengths
        ),
        "max_input_tokens": max(lengths),
    }

    return scored, runtime


# ==================================================
# 4. AUC 계산
# ==================================================

def auc(y, scores):

    positive = scores[y == 1]
    negative = scores[y == 0]

    if not len(positive) or not len(negative):
        raise RuntimeError("AUC 계산 클래스 부족")

    # 긍정 점수가 부정 점수보다 높으면 1점,
    # 동점이면 0.5점
    comparisons = (
        positive[:, None] - negative[None, :]
    )

    return float(
        np.mean(
            (comparisons > 0)
            + 0.5 * (comparisons == 0)
        )
    )


def precision_at_k(rows, key, k):

    ranked = sorted(
        rows,
        key=lambda r: (
            -r[key],
            r["sample_id"],
        ),
    )[:k]

    return sum(
        r["diagnostic_label"] == 1
        for r in ranked
    ) / len(ranked)


def evaluate_methods(scored):

    primary = [
        row for row in scored
        if row["diagnostic_label"] is not None
    ]

    if len(primary) != 74:
        raise RuntimeError("주 평가 표본 수 불일치")

    y = np.array([
        r["diagnostic_label"]
        for r in primary
    ])

    methods = {}

    for key in (*BASELINE_KEYS, NEW_KEY):

        values = np.array([
            r[key] for r in primary
        ], dtype=np.float64)

        methods[key] = {
            "auc": auc(y, values),
            "precision_at_10": (
                precision_at_k(primary, key, 10)
            ),
            "precision_at_20": (
                precision_at_k(primary, key, 20)
            ),
        }

    return primary, y, methods


# ==================================================
# 5. Paired Bootstrap
# ==================================================

def bootstrap(primary, y, plan):

    config = plan["success_criteria"]

    rng = np.random.default_rng(
        config["seed"]
    )

    scores = {
        key: np.array([
            r[key] for r in primary
        ], dtype=np.float64)
        for key in (*BASELINE_KEYS, NEW_KEY)
    }

    positive = np.flatnonzero(y == 1)
    negative = np.flatnonzero(y == 0)

    differences = []

    for _ in range(
        config["bootstrap_iterations"]
    ):

        # 긍정 및 부정의 표본 수를 유지하고
        # 세 모델에 동일한 추출 인덱스를 사용
        indices = np.concatenate([
            rng.choice(
                positive,
                size=len(positive),
                replace=True,
            ),
            rng.choice(
                negative,
                size=len(negative),
                replace=True,
            ),
        ])

        yy = y[indices]

        baseline = max(
            auc(yy, scores[key][indices])
            for key in BASELINE_KEYS
        )

        new_auc = auc(
            yy,
            scores[NEW_KEY][indices],
        )

        differences.append(
            new_auc - baseline
        )

    lower, upper = np.percentile(
        differences,
        [2.5, 97.5],
    )

    return {
        "iterations": len(differences),

        "delta_auc_ci95": [
            float(lower),
            float(upper),
        ],

        "mean_bootstrap_delta": float(
            np.mean(differences)
        ),

        "interpretation": (
            "EXPLORATORY_ROW_BOOTSTRAP"
        ),
    }


# ==================================================
# 6. 사례 분석
# ==================================================

def score_distribution(scored):

    result = {}

    for group in (
        "BOTH_POSITIVE",
        "BOTH_NEGATIVE",
        "DISAGREEMENT",
    ):

        subset = [
            r for r in scored
            if r["consensus"] == group
        ]

        result[group] = {
            "count": len(subset),
        }

        for key in (
            *BASELINE_KEYS,
            NEW_KEY,
        ):

            values = np.array([
                r[key] for r in subset
            ])

            result[group][key] = {
                "min": float(values.min()),
                "median": float(
                    np.median(values)
                ),
                "max": float(values.max()),
            }

    return result


def summarize_cases(scored):

    positives = [
        r for r in scored
        if r["diagnostic_label"] == 1
    ]

    negatives = [
        r for r in scored
        if r["diagnostic_label"] == 0
    ]

    return {
        "lowest_scoring_positives": sorted(
            positives,
            key=lambda r: (
                r[NEW_KEY],
                r["sample_id"],
            ),
        )[:10],

        "highest_scoring_negatives": sorted(
            negatives,
            key=lambda r: (
                -r[NEW_KEY],
                r["sample_id"],
            ),
        )[:10],

        "largest_directional_differences": sorted(
            scored,
            key=lambda r: (
                -r["directional_difference"],
                r["sample_id"],
            ),
        )[:10],
    }


# ==================================================
# 7. 실험 실행 및 결과 저장
# ==================================================

def run(device_name):

    if not PLAN.exists():
        raise RuntimeError(
            "--prepare를 먼저 실행하세요."
        )

    if OUTPUT.exists():
        raise FileExistsError(
            f"기존 실험 결과 보존: {OUTPUT}"
        )

    plan = read_json(PLAN)

    if plan["model_id"] != MODEL_ID:
        raise RuntimeError("모델 설정 불일치")

    if plan["snapshot_id"] != SNAPSHOT_ID:
        raise RuntimeError("스냅샷 불일치")

    if (
        plan["max_length"] != MAX_LENGTH
        or plan["batch_size"] != BATCH_SIZE
        or plan["baselines"] != list(BASELINE_KEYS)
        or plan["direction"] != "BIDIRECTIONAL_MEAN"
    ):
        raise RuntimeError("사전등록 설정 불일치")

    if sha256_file(INPUT) != plan["input_sha256"]:
        raise RuntimeError("사전등록 입력 변경")

    if sha256_file(REPORT) != plan["report_sha256"]:
        raise RuntimeError("기존 평가 결과 변경")

    rows = load_data()

    scored, runtime = score_pairs(
        rows, plan, device_name
    )

    primary, y, methods = evaluate_methods(
        scored
    )

    bootstrap_result = bootstrap(
        primary, y, plan
    )

    best_baseline = max(
        BASELINE_KEYS,
        key=lambda key: methods[key]["auc"],
    )

    delta = (
        methods[NEW_KEY]["auc"]
        - methods[best_baseline]["auc"]
    )

    criteria = plan["success_criteria"]

    lower = bootstrap_result[
        "delta_auc_ci95"
    ][0]

    passed = (
        delta >= criteria["minimum_delta_auc"]
        and lower > criteria[
            "paired_bootstrap_ci95_lower_gt"
        ]
    )

    direction_values = [
        r["directional_difference"]
        for r in scored
    ]

    report = {
        "experiment_key": (
            plan["experiment_key"]
        ),

        "experiment_plan_sha256": (
            sha256_file(PLAN)
        ),

        "model_id": plan["model_id"],

        "model_revision": (
            plan["model_revision"]
        ),

        "runtime": runtime,

        "sample_count": len(scored),

        "primary_sample_count": len(primary),

        "methods": methods,

        "best_baseline": best_baseline,

        "delta_auc": delta,

        "bootstrap": bootstrap_result,

        "diagnostic_passed": passed,

        "directional_difference": {
            "mean": float(
                np.mean(direction_values)
            ),
            "median": float(
                np.median(direction_values)
            ),
            "max": float(
                np.max(direction_values)
            ),
        },

        "score_distribution": (
            score_distribution(scored)
        ),

        "next_action": (
            plan["on_success"]
            if passed
            else plan["on_failure"]
        ),

        "human_review_completed": False,
        "independent_test_set": False,
        "auto_acceptance_enabled": False,
        "v1_policy_changed": False,
        "db_changed": False,
        "llm_api_called": False,
    }

    temp_dir = Path(tempfile.mkdtemp(
        prefix=".results_",
        dir=BASE,
    ))

    outputs = {
        "scored_candidates.json": scored,

        "failure_cases.json": (
            summarize_cases(scored)
        ),

        "disagreement_scores.json": [
            r for r in scored
            if r["diagnostic_label"] is None
        ],
    }

    hashes = {}

    for name, data in outputs.items():

        path = temp_dir / name

        write_json(path, data)

        hashes[name] = sha256_file(path)

    report["output_sha256"] = hashes

    write_json(
        temp_dir / "diagnostic_report.json",
        report,
    )

    temp_dir.rename(OUTPUT)

    print("\n=== 모델별 비교 결과 ===")

    for key, stats in methods.items():

        print(
            f"{key:28s} | "
            f"AUC={stats['auc']:.4f} | "
            f"P@10={stats['precision_at_10']:.2%} | "
            f"P@20={stats['precision_at_20']:.2%}"
        )

    print("\n=== 개선 여부 ===")

    print("최선 기준선:", best_baseline)

    print(f"Delta AUC: {delta:+.4f}")

    print(
        "95% Bootstrap CI:",
        bootstrap_result["delta_auc_ci95"],
    )

    print("진단 기준 통과:", passed)
    print("다음 결정:", report["next_action"])

    print("\n=== 실행 정보 ===")

    print(json.dumps(
        runtime,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n=== 결과 저장 완료 ===")

    for path in sorted(OUTPUT.iterdir()):
        print(path)

    print("\n기존 B04 HELD 정책 유지")
    print("DB 변경 없음")
    print("LLM API 호출 없음")


def main():

    parser = argparse.ArgumentParser()

    mode = parser.add_mutually_exclusive_group(
        required=True
    )

    mode.add_argument(
        "--prepare",
        action="store_true",
    )

    mode.add_argument(
        "--run",
        action="store_true",
    )

    parser.add_argument(
        "--device",
        choices=["mps", "cpu"],
        default="mps",
    )

    args = parser.parse_args()

    if args.prepare:
        prepare()
    else:
        run(args.device)


if __name__ == "__main__":
    main()
