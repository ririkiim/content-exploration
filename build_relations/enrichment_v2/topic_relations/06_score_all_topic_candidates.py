
import json
import math
import os
import runpy
import hashlib
import argparse
import time

from pathlib import Path
from collections import Counter
from datetime import datetime, timezone

import numpy as np


ROOT = Path(__file__).resolve().parents[3]

SNAPSHOT_ID = "20261126T112015675981Z"

BASE = (
    ROOT
    / "data/enrichment/enrichment_v2"
    / "embeddings/topics"
    / SNAPSHOT_ID
    / "b04_topic_candidates_v1"
)

EVAL_DIR = BASE / "evaluation_1"

DIAG_DIR = EVAL_DIR / "cross_encoder_v1"

V2_DIR = BASE / "cross_encoder_full_v1"

PLAN_FILE = V2_DIR / "validation_plan.json"

CHUNK_DIR = V2_DIR / "chunks"

OUTPUT_FILE = V2_DIR / "scored_candidates.jsonl"

SUMMARY_FILE = V2_DIR / "summary.json"

MODEL_ID = "BAAI/bge-reranker-v2-m3"

MODEL_REVISION = (
    "953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e"
)

CHUNK_SIZE = 200
BATCH_SIZE = 4
MAX_LENGTH = 512

EXPECTED_COUNT = 25918

SEED = 20261127


# ==================================================
# 1. 공통 유틸리티
# ==================================================

def read_json(path):
    return json.loads(
        path.read_text(encoding="utf-8")
    )


def sha256_file(path):
    digest = hashlib.sha256()

    with path.open("rb") as f:
        for chunk in iter(
            lambda: f.read(1024 * 1024),
            b"",
        ):
            digest.update(chunk)

    return digest.hexdigest()


def check_hash(path, expected):
    if sha256_file(path) != expected:
        raise RuntimeError(
            f"파일 해시 불일치: {path}"
        )


def atomic_json(path, data):

    temp = path.with_name(
        path.name + ".tmp"
    )

    with temp.open("w", encoding="utf-8") as f:

        json.dump(
            data,
            f,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        )

        f.write("\n")
        f.flush()

        os.fsync(f.fileno())

    os.replace(temp, path)


def pair_key(row):
    return (
        row["topic_a"],
        row["topic_b"],
    )


def work_key(row):
    return tuple(sorted((
        row["content_a"],
        row["content_b"],
    )))


def score_band(score):

    if score > -3.0:
        return "S1"

    if score > -4.5:
        return "S2"

    if score > -6.0:
        return "S3"

    return "S4"


# ==================================================
# 2. 기존 실험 및 후보 재사용
# ==================================================

def load_inputs():

    # 기존 DB 등록 코드의 읽기·검증 함수만 재사용.
    # main 및 DB 연결 함수는 실행하지 않음.

    previous = runpy.run_path(
        str(
            Path(__file__).with_name(
                "04_register_topic_relation_policy.py"
            )
        )
    )

    summary, old_plan, old_report = (
        previous["load_inputs"]()
    )

    rows, decisions, _, groups = (
        previous["load_candidates"](old_plan)
    )

    diagnostic_plan = read_json(
        DIAG_DIR / "experiment_plan.json"
    )

    diagnostic_report = read_json(
        DIAG_DIR
        / "results"
        / "diagnostic_report.json"
    )

    check_hash(
        DIAG_DIR / "experiment_plan.json",
        diagnostic_report[
            "experiment_plan_sha256"
        ],
    )

    for name, expected in (
        diagnostic_report["output_sha256"].items()
    ):
        check_hash(
            DIAG_DIR / "results" / name,
            expected,
        )

    if not diagnostic_report["diagnostic_passed"]:
        raise RuntimeError(
            "Cross-Encoder 진단 기준 미충족"
        )

    if (
        diagnostic_plan["model_id"] != MODEL_ID
        or diagnostic_plan["model_revision"]
        != MODEL_REVISION
        or diagnostic_report["model_revision"]
        != MODEL_REVISION
        or diagnostic_plan["max_length"]
        != MAX_LENGTH
        or diagnostic_plan["batch_size"]
        != BATCH_SIZE
        or diagnostic_plan["score_type"]
        != "RAW_LOGIT_MEAN"
        or diagnostic_plan["direction"]
        != "BIDIRECTIONAL_MEAN"
    ):
        raise RuntimeError(
            "기존 Cross-Encoder 설정 불일치"
        )

    decision_map = {
        pair_key(row): row
        for row in decisions
    }

    eligible = []

    excluded = []

    for row in rows:

        decision = decision_map[pair_key(row)]

        if decision["group"] == "G0_DUPLICATE_RISK":

            excluded.append(row)

            continue

        for side in ("a", "b"):

            context = row[f"context_{side}"]

            name = row[f"topic_name_{side}"]

            if not context.startswith(name + "\n"):

                raise RuntimeError(
                    "토픽 입력 형식 불일치: "
                    + str(pair_key(row))
                )

        eligible.append({
            **row,
            "v1_group": decision["group"],
            "risk_flags": decision["risk_flags"],
        })

    eligible.sort(key=pair_key)

    if (
        len(eligible) != EXPECTED_COUNT
        or len(excluded) != 9
        or len({
            pair_key(r) for r in eligible
        }) != EXPECTED_COUNT
    ):
        raise RuntimeError(
            "전체 후보 구성 불일치"
        )

    # 기존 평가에서 사용한 작품 쌍 보존
    audit = read_json(
        EVAL_DIR / "sample_audit.json"
    )

    previous_work_pairs = {
        work_key(r["candidate"])
        for r in audit
    }

    manifest = {
        "candidate_sha256": sha256_file(
            BASE / "candidates.jsonl"
        ),

        "evaluation_plan_sha256": sha256_file(
            EVAL_DIR / "evaluation_plan.json"
        ),

        "sample_audit_sha256": sha256_file(
            EVAL_DIR / "sample_audit.json"
        ),

        "diagnostic_plan_sha256": sha256_file(
            DIAG_DIR / "experiment_plan.json"
        ),

        "diagnostic_report_sha256": sha256_file(
            DIAG_DIR
            / "results"
            / "diagnostic_report.json"
        ),
    }

    print("[PASS] 기존 B04 평가 결과 검증")
    print("[PASS] Cross-Encoder 모델 설정 확인")
    print("[PASS] 전체 후보 구성 확인")

    print("전체 후보:", len(rows))
    print("G0 제외:", len(excluded))
    print("추론 대상:", len(eligible))

    print(
        "기존 평가 작품 쌍:",
        len(previous_work_pairs),
    )

    return (
        eligible,
        previous_work_pairs,
        manifest,
    )


# ==================================================
# 3. v2 평가 프롬프트 및 기준 고정
# ==================================================

PROMPT = """
당신은 콘텐츠 탐색 시스템의 연결 품질 평가자입니다.

서로 다른 두 작품에서 추출한 토픽 이름과
상세 문맥을 비교하여, 사용자가 한 토픽에서
다른 작품으로 이동하는 것이 의미 있는지 판단하세요.

두 표현이 완전히 동일할 필요는 없습니다.
다만 구체적인 주제, 문제의식, 인과 구조,
인간관계 또는 서사적 공통점이 존재해야 합니다.

[판정 라벨]

RELEVANT:
구체적인 공통점이 존재하며,
한 작품의 토픽에 관심 있는 사용자가
다른 작품을 탐색할 가치가 있음.

IRRELEVANT:
같은 단어나 범용 소재를 사용하지만
구체적인 의미, 동기, 문제의식이 다르거나
탐색에 활용하기에는 공통점이 부족함.

UNCERTAIN:
제공된 정보만으로 판단하기 어려움.

[판정 원칙]

1. 사랑, 갈등, 죽음, 가족, 사회 등
   범용적인 소재만 공유하면 관련성의
   충분한 근거로 인정하지 마세요.

2. 시대, 장소, 인물, 사건이 달라도
   구체적인 공통 구조나 문제의식이 존재하면
   RELEVANT로 판단할 수 있습니다.

3. 같은 표현이라도 원인, 대상, 역할,
   사회적 의미가 다르면 구별하세요.

4. 두 토픽의 상세 문맥에 없는 내용을
   임의로 추론하여 공통점을 만들지 마세요.

5. 관련성 판정과 중복 위험은 분리하세요.

[중복 위험 라벨]

NONE
POSSIBLE_SAME_WORK_FAMILY
POSSIBLE_SHARED_BOILERPLATE
UNCERTAIN

동일 작품의 판본 또는 공통 소개문에 의해
유사성이 발생한 것으로 의심되면
별도의 risk 라벨로 기록하세요.

[출력]

입력된 모든 sample_id에 대해
다음 필드를 포함한 JSON 배열만 반환하세요.

sample_id
verdict
risk
reason

reason에는 판정 근거를 1~2문장으로 작성하세요.
""".strip()


def make_plan(manifest):

    return {

        "validation_key": (
            "b04-cross-encoder-independent-v2"
        ),

        "snapshot_id": SNAPSHOT_ID,

        "candidate_count": EXPECTED_COUNT,

        "excluded_g0_count": 9,

        "input_manifest": manifest,

        "model": {
            "model_id": MODEL_ID,
            "revision": MODEL_REVISION,

            "dtype": "FLOAT32",
            "max_length": MAX_LENGTH,
            "batch_size": BATCH_SIZE,

            "input_fields": [
                "context_a",
                "context_b",
            ],

            "direction": "BIDIRECTIONAL_MEAN",

            "score_type": "RAW_LOGIT_MEAN",
        },

        "score_bands": {
            "S1": {"gt": -3.0},

            "S2": {
                "gt": -4.5,
                "lte": -3.0,
            },

            "S3": {
                "gt": -6.0,
                "lte": -4.5,
            },

            "S4": {"lte": -6.0},
        },

        "primary_validation": {
            "score_gt": -4.5,

            "sampling_method": (
                "SIMPLE_RANDOM_WITHOUT_REPLACEMENT"
            ),

            "sample_size": 60,

            "minimum_population": 60,

            "if_insufficient_population": (
                "NO_POLICY_PASS"
            ),

            "exclude_previous_work_pairs": True,

            "exclude_g0": True,

            "seed": SEED,
        },

        "secondary_diagnostics": {

            "exclude_primary_samples": True,

            "exclude_previous_work_pairs": True,

            "sample_per_score_band": 15,

            "high_direction_difference": {

                "threshold_gte": 3.0,

                "additional_sample_size": 10,
            },

            "sampling_method": (
                "RANDOM_WITHOUT_REPLACEMENT"
            ),

            "if_insufficient_population": (
                "TAKE_AVAILABLE_NO_REDISTRIBUTION"
            ),

            "seed": SEED + 1,

            "use_for_policy_selection": False,
        },

        "evaluation": {

            "prompt_version": (
                "topic-relation-blind-v2"
            ),

            "prompt": PROMPT,

            "reviewers": [
                "GPT",
                "CLAUDE",
            ],

            "labels": [
                "RELEVANT",
                "IRRELEVANT",
                "UNCERTAIN",
            ],

            "positive_definition": (
                "BOTH_RELEVANT_AND_BOTH_RISK_NONE"
            ),

            "disagreement_in_denominator": True,

            "uncertain_in_denominator": True,

            "risk_flagged_in_denominator": True,

            "missing_review_action": (
                "EVALUATION_INVALID"
            ),

            "human_review_completed": False,
        },

        "success_criteria": {

            "minimum_consensus_positive_rate": 0.80,

            "minimum_wilson_95_lower": 0.65,

            "wilson_z": 1.959963984540054,

            "evaluation_scope": (
                "PRIMARY_RANDOM_SAMPLE_ONLY"
            ),
        },

        "on_success": (
            "PROVISIONAL_SEMANTIC_SEARCH_POLICY_REVIEW"
        ),

        "on_failure": (
            "STOP_B04_AUTO_ACCEPTANCE_EXPERIMENT"
        ),

        "posthoc_threshold_adjustment": False,

        "v1_policy_changed": False,

        "auto_acceptance_enabled": False,

        "limitations": [

            "LLM consensus is not human ground truth",

            "Previous work pairs excluded, but individual works may overlap",

            "Wilson interval is descriptive under possible pair dependence",

            "Validation applies to candidate pairs in the eligible population",

            "No book validation has been performed",
        ],
    }


def prepare():

    if PLAN_FILE.exists():

        raise FileExistsError(
            f"기존 계획 보존: {PLAN_FILE}"
        )

    rows, previous_pairs, manifest = (
        load_inputs()
    )

    plan = make_plan(manifest)

    plan["created_at"] = datetime.now(
        timezone.utc
    ).isoformat()

    V2_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    CHUNK_DIR.mkdir(
        exist_ok=True
    )

    with PLAN_FILE.open(
        "x",
        encoding="utf-8",
    ) as f:

        json.dump(
            plan,
            f,
            ensure_ascii=False,
            indent=2,
        )

        f.write("\n")

        f.flush()

        os.fsync(f.fileno())

    print("\n=== v2 독립 검증 사전등록 완료 ===")

    print("Plan:", PLAN_FILE)

    print(
        "Plan SHA-256:",
        sha256_file(PLAN_FILE),
    )

    print("검증 점수 하한: > -4.5")

    print("주요 검증 표본: 60개")

    print("합의 긍정 비율 기준: 80%")

    print("Wilson 95% 하한 기준: 65%")

    print("DB 변경 없음")

    print("모델 추론 없음")


# ==================================================
# 4. 모델 로딩
# ==================================================

def load_model(device_name):

    import torch

    from transformers import (
        AutoTokenizer,
        AutoModelForSequenceClassification,
    )

    if device_name == "mps":

        if not torch.backends.mps.is_available():

            raise RuntimeError(
                "MPS 사용 불가"
            )

    device = torch.device(device_name)

    print("\n=== Cross-Encoder 모델 로딩 ===")

    print("Model:", MODEL_ID)
    print("Revision:", MODEL_REVISION)
    print("Device:", device)

    tokenizer = AutoTokenizer.from_pretrained(
        MODEL_ID,

        revision=MODEL_REVISION,

        trust_remote_code=False,

        local_files_only=True,
    )

    model = (
        AutoModelForSequenceClassification
        .from_pretrained(
            MODEL_ID,

            revision=MODEL_REVISION,

            trust_remote_code=False,

            use_safetensors=True,

            local_files_only=True,
        )
        .float()
        .to(device)
        .eval()
    )

    return tokenizer, model, device


# ==================================================
# 5. 200개 후보 단위 양방향 점수 계산
# ==================================================

def score_chunk(
    rows,
    tokenizer,
    model,
    device,
    previous_work_pairs,
):

    import torch

    pairs = []

    for row in rows:

        a = row["context_a"]
        b = row["context_b"]

        pairs.extend([
            (a, b),
            (b, a),
        ])

    scores = []

    lengths = []

    with torch.inference_mode():

        for start in range(
            0, len(pairs), BATCH_SIZE
        ):

            batch = pairs[
                start:start + BATCH_SIZE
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

            encoded = tokenizer(
                left,
                right,

                padding=True,

                truncation=True,

                max_length=MAX_LENGTH,

                return_tensors="pt",
            )

            encoded = {
                k: v.to(device)
                for k, v in encoded.items()
            }

            logits = model(
                **encoded
            ).logits

            if logits.numel() != len(batch):

                raise RuntimeError(
                    "모델 출력 크기 불일치"
                )

            values = (
                logits.reshape(-1)
                .float()
                .cpu()
                .tolist()
            )

            if not all(
                math.isfinite(v)
                for v in values
            ):

                raise RuntimeError(
                    "NaN 또는 Inf 점수 발생"
                )

            scores.extend(values)

    if (
        len(scores) != 2 * len(rows)
        or len(lengths) != len(scores)
    ):
        raise RuntimeError("점수 수량 불일치")

    result = []

    for i, row in enumerate(rows):

        ab = float(scores[2 * i])

        ba = float(scores[2 * i + 1])

        score = (ab + ba) / 2

        gap = abs(ab - ba)

        result.append({

            "topic_a": row["topic_a"],

            "topic_b": row["topic_b"],

            "content_a": row["content_a"],

            "content_b": row["content_b"],

            "v1_group": row["v1_group"],

            "risk_flags": row["risk_flags"],

            "name_similarity": row[
                "name_similarity"
            ],

            "name_context_similarity": row[
                "name_context_similarity"
            ],

            "shared_anchor_count": row[
                "shared_anchor_count"
            ],

            "shared_b03_concept_count": row[
                "shared_b03_concept_count"
            ],

            "cross_encoder_ab": ab,

            "cross_encoder_ba": ba,

            "cross_encoder_score": score,

            "directional_difference": gap,

            "high_direction_difference": (
                gap >= 3.0
            ),

            "score_band": score_band(score),

            "primary_score_eligible": (
                score > -4.5
            ),

            "previously_reviewed_work_pair": (
                work_key(row) in previous_work_pairs
            ),

            "input_tokens_ab": lengths[2 * i],

            "input_tokens_ba": lengths[2 * i + 1],

            "status": "SCORED_ONLY",

            "relation_accepted": False,
        })

    return result


# ==================================================
# 6. 중간 저장 데이터 검증
# ==================================================

def validate_chunk(
    path,
    expected_rows,
    plan_hash,
    device_name,
):

    saved = read_json(path)

    if saved["plan_sha256"] != plan_hash:

        raise RuntimeError(
            f"실험 계획 해시 불일치: {path.name}"
        )

    if saved["device"] != device_name:

        raise RuntimeError(
            "기존 실행과 device 불일치. "
            "서로 다른 실행 환경의 점수 혼합 방지."
        )

    rows = saved["rows"]

    if (
        [pair_key(r) for r in rows]
        != [pair_key(r) for r in expected_rows]
    ):

        raise RuntimeError(
            f"중간 결과 토픽 ID 불일치: {path.name}"
        )

    for row, original in zip(
        rows, expected_rows
    ):

        ab = row["cross_encoder_ab"]

        ba = row["cross_encoder_ba"]

        score = row["cross_encoder_score"]

        if not all(
            math.isfinite(v)
            for v in (ab, ba, score)
        ):
            raise RuntimeError("유효하지 않은 점수")

        if not math.isclose(
            score,
            (ab + ba) / 2,
            abs_tol=1e-10,
        ):
            raise RuntimeError("양방향 평균 불일치")

        if not math.isclose(
            row["directional_difference"],
            abs(ab - ba),
            abs_tol=1e-10,
        ):
            raise RuntimeError("방향 차이 불일치")

        if row["score_band"] != score_band(score):
            raise RuntimeError("점수 구간 불일치")

        if work_key(row) != work_key(original):
            raise RuntimeError("작품 쌍 불일치")

        if row["v1_group"] != original["v1_group"]:
            raise RuntimeError("기존 그룹 불일치")

        if row["relation_accepted"]:
            raise RuntimeError("채택 상태 오류")

    return rows


# ==================================================
# 7. 최종 점수 파일 생성
# ==================================================

def finalize(rows, previous_work_pairs, plan_hash):

    if len(rows) != EXPECTED_COUNT:

        raise RuntimeError("최종 후보 수 불일치")

    if len({
        pair_key(r) for r in rows
    }) != EXPECTED_COUNT:

        raise RuntimeError("최종 후보 중복")

    rows.sort(key=pair_key)

    bands = Counter(
        r["score_band"]
        for r in rows
    )

    independent = [
        r for r in rows
        if work_key(r) not in previous_work_pairs
    ]

    independent_bands = Counter(
        r["score_band"]
        for r in independent
    )

    primary = [
        r for r in independent
        if r["cross_encoder_score"] > -4.5
    ]

    scores = np.array([
        r["cross_encoder_score"]
        for r in rows
    ])

    temp = OUTPUT_FILE.with_name(
        OUTPUT_FILE.name + ".tmp"
    )

    with temp.open("w", encoding="utf-8") as f:

        for row in rows:

            f.write(
                json.dumps(
                    row,
                    ensure_ascii=False,
                    allow_nan=False,
                )
                + "\n"
            )

        f.flush()

        os.fsync(f.fileno())

    os.replace(temp, OUTPUT_FILE)

    summary = {

        "snapshot_id": SNAPSHOT_ID,

        "plan_sha256": plan_hash,

        "model_id": MODEL_ID,

        "model_revision": MODEL_REVISION,

        "candidate_count": len(rows),

        "excluded_g0_count": 9,

        "directional_inference_count": (
            len(rows) * 2
        ),

        "score_band_counts": {
            band: bands[band]
            for band in ("S1", "S2", "S3", "S4")
        },

        "independent_score_band_counts": {
            band: independent_bands[band]
            for band in ("S1", "S2", "S3", "S4")
        },

        "score_distribution": {

            "min": float(scores.min()),

            "median": float(
                np.median(scores)
            ),

            "p90": float(
                np.percentile(scores, 90)
            ),

            "p95": float(
                np.percentile(scores, 95)
            ),

            "max": float(scores.max()),
        },

        "high_direction_difference_count": sum(
            r["high_direction_difference"]
            for r in rows
        ),

        "truncated_directional_input_count": sum(
            r["input_tokens_ab"] > MAX_LENGTH
            for r in rows
        ) + sum(
            r["input_tokens_ba"] > MAX_LENGTH
            for r in rows
        ),

        "previous_work_pair_candidate_count": (
            len(rows) - len(independent)
        ),

        "independent_candidate_count": (
            len(independent)
        ),

        "score_gt_minus_4_5_count": sum(
            r["cross_encoder_score"] > -4.5
            for r in rows
        ),

        "primary_validation_population": (
            len(primary)
        ),

        "primary_validation_unique_work_pairs": (
            len({
                work_key(r)
                for r in primary
            })
        ),

        "primary_sample_possible": (
            len(primary) >= 60
        ),

        "output_sha256": sha256_file(
            OUTPUT_FILE
        ),

        "evaluation_completed": False,

        "human_review_completed": False,

        "accepted_count": 0,

        "v1_held_count": 25927,

        "policy_changed": False,

        "db_changed": False,

        "llm_api_called": False,
    }

    atomic_json(
        SUMMARY_FILE,
        summary,
    )

    print("\n=== 전체 점수 계산 완료 ===")

    print(json.dumps(
        summary,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n저장:", OUTPUT_FILE)

    print("저장:", SUMMARY_FILE)

    print("기존 B04 v1 HELD 유지")


# ==================================================
# 8. 실행 및 재개
# ==================================================

def run(device_name):

    import fcntl

    import torch

    import transformers

    if not PLAN_FILE.exists():

        raise RuntimeError(
            "--prepare 먼저 실행"
        )

    if SUMMARY_FILE.exists():

        raise FileExistsError(
            "이미 최종 결과가 존재합니다."
        )

    lock_path = V2_DIR / "scoring.lock"

    with lock_path.open("a") as lock:

        try:

            fcntl.flock(
                lock.fileno(),

                fcntl.LOCK_EX
                | fcntl.LOCK_NB,
            )

        except BlockingIOError:

            raise RuntimeError(
                "이미 점수 계산 프로세스가 실행 중"
            )

        rows, previous_pairs, manifest = (
            load_inputs()
        )

        plan = read_json(PLAN_FILE)

        expected_plan = make_plan(manifest)

        actual_plan = {
            k: v for k, v in plan.items()
            if k != "created_at"
        }

        if actual_plan != expected_plan:

            raise RuntimeError(
                "사전등록 계획 또는 코드 설정 변경"
            )

        plan_hash = sha256_file(PLAN_FILE)

        chunks = [

            rows[start:start + CHUNK_SIZE]

            for start in range(
                0, len(rows), CHUNK_SIZE
            )
        ]

        valid_paths = {

            f"chunk_{i:05d}.json"

            for i in range(len(chunks))
        }

        unexpected = {

            p.name

            for p in CHUNK_DIR.glob(
                "chunk_*.json"
            )

        } - valid_paths

        if unexpected:
            raise RuntimeError(
                f"예상하지 못한 체크포인트: {unexpected}"
            )

        scored = []

        pending = []

        for i, chunk in enumerate(chunks):

            path = CHUNK_DIR / (
                f"chunk_{i:05d}.json"
            )

            if path.exists():

                scored.extend(
                    validate_chunk(
                        path,
                        chunk,
                        plan_hash,
                        device_name,
                    )
                )

                saved = read_json(path)

                if (
                    saved["torch_version"]
                    != torch.__version__

                    or saved["transformers_version"]
                    != transformers.__version__
                ):
                    raise RuntimeError(
                        "이전 실행 라이브러리 버전 불일치"
                    )

            else:

                pending.append(
                    (i, chunk, path)
                )

        print("\n=== 실행 상태 ===")

        print("전체 후보:", len(rows))

        print("기존 완료:", len(scored))

        print(
            "남은 후보:",
            len(rows) - len(scored),
        )

        print("남은 청크:", len(pending))

        if pending:

            tokenizer, model, device = (
                load_model(device_name)
            )

            start = time.monotonic()

            initial_count = len(scored)

            for i, chunk, path in pending:

                output = score_chunk(
                    chunk,
                    tokenizer,
                    model,
                    device,
                    previous_pairs,
                )

                atomic_json(
                    path,
                    {

                        "plan_sha256": plan_hash,

                        "chunk_index": i,

                        "device": device_name,

                        "torch_version": (
                            torch.__version__
                        ),

                        "transformers_version": (
                            transformers.__version__
                        ),

                        "rows": output,
                    },
                )

                checked = validate_chunk(
                    path,
                    chunk,
                    plan_hash,
                    device_name,
                )

                scored.extend(checked)

                elapsed = (
                    time.monotonic() - start
                )

                processed = (
                    len(scored) - initial_count
                )

                rate = processed / max(
                    elapsed, 1e-9
                )

                print(
                    f"[{len(scored):,}/{len(rows):,}] "
                    f"chunk={i:05d} | "
                    f"{rate:.2f} candidates/s",
                    flush=True,
                )

        finalize(
            scored,
            previous_pairs,
            plan_hash,
        )


# ==================================================
# 9. Main
# ==================================================

def main():

    parser = argparse.ArgumentParser()

    mode = (
        parser.add_mutually_exclusive_group(
            required=True
        )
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
