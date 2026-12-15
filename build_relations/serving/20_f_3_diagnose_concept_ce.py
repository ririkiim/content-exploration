import json
import time
import hashlib
import argparse
from pathlib import Path
from collections import Counter
from statistics import median

import numpy as np


ROOT = Path(__file__).resolve().parents[2]

BASE = (
    ROOT
    / "build_relations/serving/results"
    / "relation_review_v1"
)

INPUT = BASE / "relation_review_features.jsonl"
OUTPUT = BASE / "ce_diagnostic_v1"

MODEL_ID = "BAAI/bge-reranker-v2-m3"

MODEL_REVISION = (
    "953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e"
)

MAX_LENGTH = 512


# ==================================================
# 1. 데이터 로딩 및 검증
# ==================================================

def load_data():

    rows = [
        json.loads(line)
        for line in INPUT.read_text().splitlines()
        if line.strip()
    ]

    rows = [
        r for r in rows
        if r["rule_id"] == "R3"
    ]

    assert len(rows) == 115

    assert len({
        r["review_id"] for r in rows
    }) == len(rows)

    counts = Counter(
        r["decision"] for r in rows
    )

    assert counts == {
        "KEEP": 85,
        "BLOCK_CANDIDATE": 19,
        "DISAGREEMENT": 9,
        "HOLD": 2,
    }, counts

    for r in rows:

        assert r["label_a"]
        assert r["label_b"]

        assert r["max_similarity"] is not None
        assert r["mutual_rank"] is not None

        r["diagnostic_label"] = {
            "KEEP": 1,
            "BLOCK_CANDIDATE": 0,
        }.get(r["decision"])

    print("전체 진단 표본:", len(rows))
    print("판정 분포:", dict(counts))

    return rows


# ==================================================
# 2. Cross-Encoder 양방향 추론
# ==================================================

def score_pairs(rows, device_name, batch_size):

    import torch
    import transformers

    from transformers import (
        AutoTokenizer,
        AutoModelForSequenceClassification,
    )

    if device_name == "mps":
        assert torch.backends.mps.is_available(), (
            "MPS 사용 불가"
        )

    device = torch.device(device_name)

    print("\n=== 모델 로딩 ===")
    print("Model:", MODEL_ID)
    print("Revision:", MODEL_REVISION)
    print("Device:", device)
    print("Batch Size:", batch_size)

    tokenizer = AutoTokenizer.from_pretrained(
        MODEL_ID,
        revision=MODEL_REVISION,
        trust_remote_code=False,
    )

    model = (
        AutoModelForSequenceClassification
        .from_pretrained(
            MODEL_ID,
            revision=MODEL_REVISION,
            trust_remote_code=False,
            use_safetensors=True,
        )
        .float()
        .to(device)
        .eval()
    )

    pairs = []

    for r in rows:

        a = r["label_a"]
        b = r["label_b"]

        pairs.extend([
            (a, b),
            (b, a),
        ])

    scores = []
    lengths = []

    start = time.monotonic()

    with torch.inference_mode():

        for offset in range(
            0, len(pairs), batch_size
        ):

            batch = pairs[
                offset:offset + batch_size
            ]

            left = [a for a, b in batch]
            right = [b for a, b in batch]

            raw = tokenizer(
                left,
                right,
                truncation=False,
                padding=False,
            )

            lengths.extend(
                len(ids)
                for ids in raw["input_ids"]
            )

            inputs = tokenizer(
                left,
                right,
                padding=True,
                truncation=True,
                max_length=MAX_LENGTH,
                return_tensors="pt",
            )

            inputs = {
                k: v.to(device)
                for k, v in inputs.items()
            }

            logits = model(**inputs).logits

            assert logits.numel() == len(batch)

            values = (
                logits.reshape(-1)
                .float()
                .cpu()
                .tolist()
            )

            assert all(
                np.isfinite(x) for x in values
            )

            scores.extend(values)

            print(
                f"[{len(scores)}/{len(pairs)}]"
                " 양방향 추론 완료",
                flush=True,
            )

    elapsed = time.monotonic() - start

    assert len(scores) == len(rows) * 2

    for i, r in enumerate(rows):

        ab = float(scores[i * 2])
        ba = float(scores[i * 2 + 1])

        r["ce_score_ab"] = ab
        r["ce_score_ba"] = ba

        r["ce_score_mean"] = (
            ab + ba
        ) / 2

        r["ce_direction_difference"] = abs(
            ab - ba
        )

        r["input_token_length_ab"] = lengths[i * 2]
        r["input_token_length_ba"] = lengths[i * 2 + 1]

    info = {
        "model_id": MODEL_ID,
        "model_revision": MODEL_REVISION,
        "device": device_name,
        "dtype": "float32",
        "batch_size": batch_size,
        "max_length": MAX_LENGTH,
        "input_mode": "RAW_LABEL_PAIR",
        "score_mode": "BIDIRECTIONAL_MEAN_LOGIT",
        "torch_version": str(torch.__version__),
        "transformers_version": transformers.__version__,
        "relation_count": len(rows),
        "directional_inputs": len(pairs),
        "max_token_length": max(lengths),
        "truncated_inputs": sum(
            n > MAX_LENGTH for n in lengths
        ),
        "inference_seconds": elapsed,
    }

    return rows, info


# ==================================================
# 3. ROC-AUC 계산
# 높은 점수일수록 유효 관계라고 판단
# ==================================================

def calculate_auc(rows, score_fn):

    positives = [
        score_fn(r)
        for r in rows
        if r["diagnostic_label"] == 1
    ]

    negatives = [
        score_fn(r)
        for r in rows
        if r["diagnostic_label"] == 0
    ]

    wins = 0.0

    for p in positives:
        for n in negatives:

            if p > n:
                wins += 1

            elif p == n:
                wins += 0.5

    return wins / (
        len(positives) * len(negatives)
    )


# ==================================================
# 4. 검증 신호 비교
# ==================================================

def compare_signals(rows):

    primary = [
        r for r in rows
        if r["diagnostic_label"] is not None
    ]

    assert len(primary) == 104

    signals = {
        "embedding_similarity":
            lambda r: r["max_similarity"],

        "mutual_rank":
            lambda r: -r["mutual_rank"],

        "rule_weight":
            lambda r: r["weight"],

        "cross_encoder":
            lambda r: r["ce_score_mean"],
    }

    metrics = {}

    print("\n=== ROC-AUC 비교 ===")

    for name, fn in signals.items():

        auc = calculate_auc(primary, fn)
        metrics[name] = auc

        print(
            name,
            "| AUC:",
            round(auc, 4)
        )

    return metrics


# ==================================================
# 5. 판정별 CE 점수 분포
# ==================================================

def describe_scores(rows):

    print("\n=== 판정별 CE 점수 분포 ===")

    report = {}

    for decision in [
        "KEEP",
        "BLOCK_CANDIDATE",
        "DISAGREEMENT",
        "HOLD",
    ]:

        values = [
            r["ce_score_mean"]
            for r in rows
            if r["decision"] == decision
        ]

        summary = {
            "count": len(values),
            "min": min(values),
            "p25": float(np.percentile(values, 25)),
            "median": median(values),
            "p75": float(np.percentile(values, 75)),
            "max": max(values),
        }

        report[decision] = summary

        print("\n", decision)

        for k, v in summary.items():
            print(
                k,
                ":",
                round(v, 4)
            )

    return report


# ==================================================
# 6. CE 기준별 오류 탐지 / 정상 관계 손실
# 점수가 threshold 미만인 관계를 제외한다고 가정
# ==================================================

def evaluate_thresholds(rows):

    primary = [
        r for r in rows
        if r["diagnostic_label"] is not None
    ]

    positive = [
        r for r in primary
        if r["diagnostic_label"] == 1
    ]

    negative = [
        r for r in primary
        if r["diagnostic_label"] == 0
    ]

    scores = sorted({
        r["ce_score_mean"]
        for r in primary
    })

    thresholds = [
        scores[0] - 1.0,
        *[
            (a + b) / 2
            for a, b in zip(
                scores[:-1],
                scores[1:]
            )
        ],
        scores[-1] + 1.0,
    ]

    results = []

    for threshold in thresholds:

        detected = sum(
            r["ce_score_mean"] < threshold
            for r in negative
        )

        lost = sum(
            r["ce_score_mean"] < threshold
            for r in positive
        )

        results.append({
            "threshold": threshold,
            "detected_errors": detected,
            "lost_valid": lost,
            "error_recall": detected / len(negative),
            "false_block_rate": lost / len(positive),
            "valid_retention": 1 - lost / len(positive),
        })

    print("\n=== 정상 관계 손실 허용 범위별 결과 ===")

    best_cases = []

    for budget in [0, 0.05, 0.10, 0.20]:

        feasible = [
            r for r in results
            if r["false_block_rate"] <= budget
        ]

        best = max(
            feasible,
            key=lambda r: (
                r["error_recall"],
                -r["false_block_rate"],
                -r["threshold"],
            )
        )

        best_cases.append({
            "false_block_budget": budget,
            **best,
        })

        print(
            f"정상 손실 허용 {budget:.0%}",
            "| threshold:",
            round(best["threshold"], 4),

            "| 오류 탐지:",
            f'{best["detected_errors"]}/19',

            "| 정상 손실:",
            f'{best["lost_valid"]}/85',

            "| 오류 탐지율:",
            f'{best["error_recall"]:.1%}',
        )

    return results, best_cases


# ==================================================
# 7. 오류 관계별 실제 CE 점수
# ==================================================

def show_errors(rows):

    print("\n=== 기존 오류 관계의 CE 점수 ===")

    errors = sorted(
        [
            r for r in rows
            if r["decision"] == "BLOCK_CANDIDATE"
        ],
        key=lambda r: r["ce_score_mean"],
        reverse=True,
    )

    for r in errors:

        print(
            r["review_id"],
            f'{r["ce_score_mean"]:+.4f}',
            "|",
            " / ".join(r["relations"]),
            "| 방향 차이:",
            round(
                r["ce_direction_difference"], 4
            ),
        )


# ==================================================
# 8. 실행 및 저장
# ==================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--device",
        choices=["mps", "cpu"],
        default="mps",
    )

    parser.add_argument(
        "--batch-size",
        type=int,
        default=16,
    )

    args = parser.parse_args()

    assert args.batch_size > 0

    OUTPUT.mkdir(
        parents=True,
        exist_ok=True,
    )

    rows = load_data()

    rows, info = score_pairs(
        rows,
        args.device,
        args.batch_size,
    )

    auc = compare_signals(rows)

    distribution = describe_scores(rows)

    thresholds, best_cases = evaluate_thresholds(
        rows
    )

    show_errors(rows)

    scored_path = (
        OUTPUT / "scored_relations.jsonl"
    )

    scored_path.write_text(
        "".join(
            json.dumps(
                r,
                ensure_ascii=False,
                allow_nan=False,
            ) + "\n"
            for r in rows
        )
    )

    report = {
        "experiment":
            "r3-concept-ce-diagnostic-v1",

        "input_sha256":
            hashlib.sha256(
                INPUT.read_bytes()
            ).hexdigest(),

        "inference": info,

        "evaluation": {
            "primary_count": 104,
            "positive_count": 85,
            "negative_count": 19,
            "uncertain_excluded": 11,
            "ground_truth":
                "GPT_CLAUDE_CONSENSUS_PROXY",
            "human_verified": False,
        },

        "auc": auc,

        "score_distribution": distribution,

        "threshold_diagnostics": best_cases,

        "limitations": [
            "Development sample only",
            "LLM consensus is not human ground truth",
            "Thresholds are not independently validated",
            "No automatic blocking applied",
        ],
    }

    (OUTPUT / "diagnostic_report.json").write_text(
        json.dumps(
            report,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        ) + "\n"
    )

    (OUTPUT / "thresholds.json").write_text(
        json.dumps(
            thresholds,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        ) + "\n"
    )

    print("\n=== 실행 정보 ===")

    print(
        "추론 시간:",
        round(info["inference_seconds"], 3),
        "초"
    )

    print(
        "최대 입력 토큰:",
        info["max_token_length"]
    )

    print(
        "잘린 입력:",
        info["truncated_inputs"]
    )

    print("저장:", OUTPUT)
    print("DB 변경 없음")
    print("=== DIAGNOSTIC COMPLETED ===")


if __name__ == "__main__":
    main()