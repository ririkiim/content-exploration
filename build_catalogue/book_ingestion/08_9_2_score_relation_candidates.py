import argparse
import csv
import hashlib
import json
import math
import sqlite3
import time

from collections import Counter
from importlib.metadata import version
from pathlib import Path

import numpy as np
import torch

from transformers import (
    AutoTokenizer,
    AutoModelForSequenceClassification,
)


# =====================================================
# 1. 실행 설정
# =====================================================

ROOT = Path(__file__).resolve().parents[2]

RUN_ID = "20261128T012655035422Z"

INPUT_DIR = (
    ROOT
    / "build_catalogue"
    / "book_ingestion"
    / "results"
    / "08_9_relation_features"
    / RUN_ID
)

OUTPUT_DIR = (
    ROOT
    / "build_catalogue"
    / "book_ingestion"
    / "results"
    / "08_9_cross_encoder"
    / RUN_ID
)

MODEL_ID = "BAAI/bge-reranker-v2-m3"

MODEL_REVISION = (
    "953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e"
)

RULE_VERSION = "book-cross-encoder-v1"

SELECTION_VERSION = "book-ce-input-v2"

MAX_LENGTH = 512

EXPECTED_BASE = 44657
EXPECTED_TOTAL = 71221


# =====================================================
# 2. 파일 및 JSON 유틸리티
# =====================================================

def sha256_file(path):

    h = hashlib.sha256()

    with path.open("rb") as f:

        for block in iter(
            lambda: f.read(1024 * 1024),
            b"",
        ):
            h.update(block)

    return h.hexdigest()


def write_json(path, obj):

    temp = path.with_suffix(
        path.suffix + ".tmp"
    )

    with temp.open(
        "w",
        encoding="utf-8",
    ) as f:

        json.dump(
            obj,
            f,
            ensure_ascii=False,
            indent=2,
        )

    temp.replace(path)


def pair_key(row):

    return (
        row["concept_a"],
        row["concept_b"],
    )


def parse_rank(value):

    if value is None or value == "":
        return 999

    return int(value)


# =====================================================
# 3. 08_9_1 입력 검증
# =====================================================

def verify_inputs():

    manifest_path = (
        INPUT_DIR / "manifest.json"
    )

    manifest = json.loads(
        manifest_path.read_text(
            encoding="utf-8"
        )
    )

    if manifest["status"] != "COMPLETE":
        raise ValueError("08_9_1 미완료")

    if manifest["run_id"] != RUN_ID:
        raise ValueError("RUN_ID 불일치")

    if (
        manifest["rule_version"]
        != "book-relation-features-v1"
    ):
        raise ValueError("관계 특징 정책 불일치")

    for name in [
        "relation_features.csv",
        "cross_encoder_candidates.csv",
    ]:

        actual = sha256_file(
            INPUT_DIR / name
        )

        expected = manifest["artifacts"][name]

        if actual != expected:

            raise ValueError(
                f"입력 해시 불일치: {name}"
            )

    print("08_9_1 입력 파일 검증: PASS")

    return manifest


# =====================================================
# 4. CE 평가 대상 선정
#
# 기존 후보는 전부 유지한다.
# 신규 개념의 낮은 DF를 고려하여 평가 범위만 확장.
# =====================================================

def select_candidates(manifest):

    rows = []

    counts = Counter()

    seen = set()

    base_keys = set()

    with (
        INPUT_DIR
        / "relation_features.csv"
    ).open(
        encoding="utf-8",
        newline="",
    ) as f:

        reader = csv.DictReader(f)

        for row in reader:

            counts["all_pairs"] += 1

            key = pair_key(row)

            if key in seen:
                raise ValueError("개념 쌍 중복")

            seen.add(key)

            if (
                row["relation_accepted"] != "0"
                or row["graph_export_eligible"] != "0"
            ):
                raise ValueError("후보 상태 오류")

            base = (
                row["ce_eligible"] == "1"
            )

            if base:
                base_keys.add(key)

            if (
                row["general_role_candidate"]
                != "1"
            ):

                if base:
                    raise ValueError(
                        "일반 역할 제외 정책 불일치"
                    )

                continue

            rank_ab = parse_rank(
                row["rank_ab"]
            )

            rank_ba = parse_rank(
                row["rank_ba"]
            )

            mutual_rank = parse_rank(
                row["mutual_rank"]
            )

            # 신규 개념이 직접 검색한 Top-3
            new_top3 = (

                (
                    row["node_type_a"]
                    == "BOOK_CANDIDATE"

                    and rank_ab <= 3
                )

                or

                (
                    row["node_type_b"]
                    == "BOOK_CANDIDATE"

                    and rank_ba <= 3
                )
            )

            # 저빈도 개념의 공동 출현 1건 보완
            co1_mutual10 = (

                int(
                    row["co_occurrence_works"]
                ) == 1

                and mutual_rank <= 10
            )

            # 합성어 구조는 평가 입력 근거일 뿐
            # 의미 관계를 확정하지 않는다.
            compound = (
                row["compound_hint"] == "1"
            )

            reasons = []

            if base:

                reasons.append("BASE_V1")

                counts["base"] += 1

            if new_top3:

                reasons.append("NEW_OUTGOING_TOP3")

                if not base:
                    counts["extra_new_top3"] += 1

            if co1_mutual10:

                reasons.append("CO1_MUTUAL_TOP10")

                if not base:
                    counts["extra_co1_mutual10"] += 1

            if compound:

                reasons.append("COMPOUND_HINT")

                if not base:
                    counts["extra_compound"] += 1

            if not reasons:
                continue

            if not base:

                counts["extra_union"] += 1

            row["ce_selection_version"] = (
                SELECTION_VERSION
            )

            row["ce_selection_reasons"] = (
                "|".join(reasons)
            )

            row["ce_selected_v2"] = "1"

            rows.append(row)

    # 기존 CE 후보 파일과 교차 검증
    with (
        INPUT_DIR
        / "cross_encoder_candidates.csv"
    ).open(
        encoding="utf-8",
        newline="",
    ) as f:

        original_keys = [
            pair_key(row)
            for row in csv.DictReader(f)
        ]

    if len(original_keys) != len(
        set(original_keys)
    ):
        raise ValueError("기존 CE 입력 중복")

    if set(original_keys) != base_keys:
        raise ValueError("기존 CE 입력 불일치")

    if counts["all_pairs"] != (
        manifest["counts"]["all_pairs"]
    ):
        raise ValueError("전체 후보 수 불일치")

    if counts["base"] != EXPECTED_BASE:
        raise ValueError("기존 후보 수 불일치")

    if len(rows) != EXPECTED_TOTAL:

        raise ValueError(
            f"확장 CE 후보 수 불일치: {len(rows)}"
        )

    counts["selected"] = len(rows)

    # 기존↔신규 관계를 먼저 평가
    rows.sort(
        key=lambda r: (
            0 if r["pair_scope"] == "OLD_NEW" else 1,
            r["concept_a"],
            r["concept_b"],
        )
    )

    print("\n=== CE 입력 선정 결과 ===")

    for name, value in counts.items():
        print(f"{name}: {value:,}")

    print("관계 범위:", dict(Counter(
        r["pair_scope"] for r in rows
    )))

    print("CE 입력 검증: PASS")

    return rows, dict(counts)


# =====================================================
# 5. 실행 설정 고정 및 재개 검증
# =====================================================

def prepare_run(
    args,
    device,
    manifest,
    rows,
):

    OUTPUT_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    config = {

        "run_id": RUN_ID,

        "rule_version": RULE_VERSION,

        "selection_version": SELECTION_VERSION,

        "model_id": MODEL_ID,

        "model_revision": MODEL_REVISION,

        "device": device,

        "dtype": "FLOAT32",

        "max_length": MAX_LENGTH,

        "batch_size": args.batch_size,

        "input_format": "RAW_LABEL_PAIR",

        "score_method": "BIDIRECTIONAL_MEAN_LOGIT",

        "candidate_count": len(rows),

        "torch_version": str(torch.__version__),

        "transformers_version":
            version("transformers"),

        "numpy_version": str(np.__version__),

        "input_artifacts":
            manifest["artifacts"],

        "input_manifest_sha256":
            sha256_file(INPUT_DIR / "manifest.json"),

    }

    path = OUTPUT_DIR / "run_config.json"

    if path.exists():

        previous = json.loads(
            path.read_text(
                encoding="utf-8"
            )
        )

        if previous != config:

            raise RuntimeError(
                "기존 실행 설정과 불일치. "
                "같은 설정으로 재개하세요."
            )

    else:

        write_json(path, config)

    return config


# =====================================================
# 6. 체크포인트 DB
#
# PostgreSQL이 아닌 로컬 SQLite
# 모델 평가 결과만 저장한다.
# =====================================================

def open_checkpoint(rows):

    conn = sqlite3.connect(
        OUTPUT_DIR / "checkpoint.sqlite3"
    )

    conn.execute("PRAGMA journal_mode=WAL")

    conn.execute("PRAGMA synchronous=FULL")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS scores (

            concept_a TEXT NOT NULL,

            concept_b TEXT NOT NULL,

            score_ab REAL NOT NULL,

            score_ba REAL NOT NULL,

            PRIMARY KEY (
                concept_a,
                concept_b
            )
        )
    """)

    conn.commit()

    completed = {}

    valid_keys = {
        pair_key(row)
        for row in rows
    }

    for a, b, ab, ba in conn.execute("""
        SELECT
            concept_a,
            concept_b,
            score_ab,
            score_ba
        FROM scores
    """):

        key = (a, b)

        if key not in valid_keys:

            raise ValueError(
                "체크포인트에 다른 후보 존재"
            )

        if not (
            math.isfinite(ab)
            and math.isfinite(ba)
        ):

            raise ValueError(
                "체크포인트 점수 오류"
            )

        completed[key] = (ab, ba)

    print(
        "\n기존 완료 후보:",
        len(completed)
    )

    return conn, completed


# =====================================================
# 7. 기존 BGE reranker 로드
# =====================================================

def load_model(device):

    print("\n=== Cross-Encoder 모델 ===")

    print("Model:", MODEL_ID)
    print("Revision:", MODEL_REVISION)
    print("Device:", device)

    tokenizer = AutoTokenizer.from_pretrained(

        MODEL_ID,

        revision=MODEL_REVISION,

        local_files_only=True,

    )

    model = (
        AutoModelForSequenceClassification
        .from_pretrained(

            MODEL_ID,

            revision=MODEL_REVISION,

            local_files_only=True,

        )
    )

    model = model.float()

    model = model.to(device)

    model.eval()

    return tokenizer, model


# =====================================================
# 8. 방향별 점수 추론
#
# sigmoid 확률 변환하지 않음
# raw logit을 그대로 보존
# =====================================================

@torch.inference_mode()
def infer(
    tokenizer,
    model,
    device,
    text_a,
    text_b,
):

    encoded = tokenizer(

        text_a,

        text_b,

        padding=True,

        truncation=True,

        max_length=MAX_LENGTH,

        return_tensors="pt",

    )

    encoded = {

        key: value.to(device)

        for key, value in encoded.items()
    }

    output = model(**encoded)

    logits = (
        output.logits
        .detach()
        .float()
        .cpu()
        .numpy()
        .reshape(-1)
    )

    if len(logits) != len(text_a):

        raise ValueError(
            "Cross-Encoder 출력 shape 오류"
        )

    if not np.isfinite(logits).all():

        raise ValueError(
            "비정상 Cross-Encoder 점수"
        )

    return logits


# =====================================================
# 9. 양방향 관계 평가 및 체크포인트 저장
# =====================================================

def score_candidates(
    args,
    rows,
    device,
    conn,
    completed,
):

    pending = [

        row for row in rows

        if pair_key(row) not in completed
    ]

    print("이번 실행 대상:", len(pending))

    print("이번 추론 입력:", 2 * len(pending))

    if not pending:
        return completed, 0.0

    tokenizer, model = load_model(device)

    started = time.perf_counter()

    initial_count = len(completed)

    for start in range(
        0,
        len(pending),
        args.batch_size,
    ):

        batch = pending[
            start:start + args.batch_size
        ]

        labels_a = [
            r["label_a"] for r in batch
        ]

        labels_b = [
            r["label_b"] for r in batch
        ]

        # A → B
        scores_ab = infer(

            tokenizer,

            model,

            device,

            labels_a,

            labels_b,

        )

        # B → A
        scores_ba = infer(

            tokenizer,

            model,

            device,

            labels_b,

            labels_a,

        )

        records = []

        for row, ab, ba in zip(

            batch,

            scores_ab,

            scores_ba,

        ):

            a, b = pair_key(row)

            records.append((

                a,

                b,

                float(ab),

                float(ba),

            ))

        # 배치 단위 트랜잭션
        # 양방향 평가가 끝난 배치만 저장

        with conn:

            conn.executemany("""
                INSERT INTO scores (

                    concept_a,

                    concept_b,

                    score_ab,

                    score_ba

                )

                VALUES (?, ?, ?, ?)
            """, records)

        for a, b, ab, ba in records:

            completed[(a, b)] = (ab, ba)

        done = len(completed)

        processed = done - initial_count

        elapsed = (
            time.perf_counter() - started
        )

        if (
            (start // args.batch_size) % 25 == 0

            or done == len(rows)
        ):

            rate = processed / max(
                elapsed, 1e-9
            )

            print(

                f"CE: {done:,}/{len(rows):,} | "

                f"{rate:.2f} pairs/s | "

                f"elapsed={elapsed:.1f}s",

                flush=True,
            )

    elapsed = time.perf_counter() - started

    del model

    if device == "mps":
        torch.mps.empty_cache()

    return completed, elapsed


# =====================================================
# 10. 점수 분포
# =====================================================

def describe(values):

    arr = np.asarray(
        values,
        dtype=np.float64,
    )

    if not len(arr):

        return {"count": 0}

    return {

        "count": len(arr),

        "min": float(arr.min()),

        "p10": float(np.quantile(arr, 0.10)),

        "p25": float(np.quantile(arr, 0.25)),

        "median": float(np.median(arr)),

        "mean": float(arr.mean()),

        "p75": float(np.quantile(arr, 0.75)),

        "p90": float(np.quantile(arr, 0.90)),

        "max": float(arr.max()),

    }


# =====================================================
# 11. 최종 점수 저장
# =====================================================

def export_scores(rows, completed):

    if len(rows) != len(completed):

        raise ValueError(
            "Cross-Encoder 평가 누락"
        )

    output = (
        OUTPUT_DIR
        / "scored_relation_candidates.csv"
    )

    temp = output.with_suffix(".csv.tmp")

    fields = list(rows[0]) + [

        "ce_score_ab",

        "ce_score_ba",

        "ce_score_mean",

        "ce_score_min",

        "ce_direction_gap",

        "ce_model_id",

        "ce_model_revision",

        "ce_rule_version",

    ]

    values = []

    gaps = []

    groups = {}

    examples = []

    example_labels = {

        "전체주의",

        "공진화",

        "과학혁명",

        "농업혁명",

        "인지혁명",

        "스토아",

        "스토아철학",

        "양자컴퓨터",

        "자유무역",

    }

    with temp.open(

        "w",

        encoding="utf-8",

        newline="",

    ) as f:

        writer = csv.DictWriter(
            f,
            fieldnames=fields,
        )

        writer.writeheader()

        for source in rows:

            row = dict(source)

            ab, ba = completed[
                pair_key(row)
            ]

            mean = (ab + ba) / 2

            gap = abs(ab - ba)

            row.update({

                "ce_score_ab": ab,

                "ce_score_ba": ba,

                "ce_score_mean": mean,

                "ce_score_min": min(ab, ba),

                "ce_direction_gap": gap,

                "ce_model_id": MODEL_ID,

                "ce_model_revision":
                    MODEL_REVISION,

                "ce_rule_version":
                    RULE_VERSION,

            })

            writer.writerow(row)

            values.append(mean)

            gaps.append(gap)

            group = row["pair_scope"]

            groups.setdefault(
                group, []
            ).append(mean)

            group = (

                "CROSS_SCRIPT"

                if row["cross_script"] == "1"

                else "NON_CROSS_SCRIPT"
            )

            groups.setdefault(
                group, []
            ).append(mean)

            group = (

                "CO_OCCURRENCE_2_PLUS"

                if row["has_co_occurrence"] == "1"

                else "NO_CO_OCCURRENCE_2_PLUS"
            )

            groups.setdefault(
                group, []
            ).append(mean)

            group = (

                "BASE_V1"

                if row["ce_eligible"] == "1"

                else "EXPANDED_V2"
            )

            groups.setdefault(
                group, []
            ).append(mean)

            if (

                row["label_a"] in example_labels

                or row["label_b"] in example_labels

            ):

                examples.append(row)

    temp.replace(output)

    report = {

        "score_distribution":
            describe(values),

        "direction_gap":
            describe(gaps),

        "group_distributions": {

            name: describe(scores)

            for name, scores
            in sorted(groups.items())

        },

    }

    print("\n=== 전체 CE 점수 분포 ===")

    print(json.dumps(

        report["score_distribution"],

        indent=2,

    ))

    print("\n=== 그룹별 CE 점수 분포 ===")

    for name, stats in (
        report["group_distributions"].items()
    ):

        print(name, stats)

    # 확인용 대표 개념 결과
    print("\n=== 대표 개념 CE 상위 관계 ===")

    for label in sorted(example_labels):

        items = [

            r for r in examples

            if label in {
                r["label_a"],
                r["label_b"],
            }
        ]

        items.sort(

            key=lambda r: (
                -r["ce_score_mean"],
                -int(r["co_occurrence_works"]),
            )

        )

        print(f"\n[{label}]")

        for row in items[:10]:

            other = (

                row["label_b"]

                if row["label_a"] == label

                else row["label_a"]

            )

            print(

                f"{other:20s} | "

                f"CE={row['ce_score_mean']:.4f} | "

                f"Jina={float(row['max_similarity']):.4f} | "

                f"co={row['co_occurrence_works']}"

            )

    # 기존에 관찰된 표기 잡음도 함께 확인
    print("\n=== 대표 품질 비교 ===")

    probes = {

        frozenset(("공진화", "공진")),

        frozenset(("공진화", "공정화")),

        frozenset(("전체주의", "독재")),

        frozenset(("전체주의", "whole")),

        frozenset(("농업혁명", "농업")),

        frozenset(("스토아", "스토아철학")),

        frozenset(("스토아철학", "철학")),

        frozenset(("양자컴퓨터", "양자역학")),

        frozenset(("자유무역", "무역")),

    }

    for row in examples:

        key = frozenset((

            row["label_a"],

            row["label_b"],

        ))

        if key not in probes:
            continue

        print(

            f"{row['label_a']} ↔ "

            f"{row['label_b']} | "

            f"CE={row['ce_score_mean']:.4f} | "

            f"Jina={float(row['max_similarity']):.4f} | "

            f"co={row['co_occurrence_works']}"

        )

    write_json(

        OUTPUT_DIR / "score_summary.json",

        report,

    )

    return report


# =====================================================
# 12. 전체 실행
# =====================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(

        "--batch-size",

        type=int,

        default=16,

    )

    args = parser.parse_args()

    if args.batch_size <= 0:
        raise ValueError("batch-size 오류")

    device = (

        "mps"

        if torch.backends.mps.is_available()

        else "cpu"

    )

    manifest = verify_inputs()

    rows, counts = select_candidates(
        manifest
    )

    config = prepare_run(

        args,

        device,

        manifest,

        rows,

    )

    conn, completed = open_checkpoint(
        rows
    )

    try:

        completed, elapsed = score_candidates(

            args,

            rows,

            device,

            conn,

            completed,

        )

    finally:

        conn.close()

    report = export_scores(

        rows,

        completed,

    )

    output_manifest = {

        **config,

        "status": "COMPLETE",

        "selection_counts": counts,

        "scored_pairs": len(completed),

        "total_directional_inputs":
            2 * len(completed),

        "current_run_inference_seconds":
            elapsed,

        "score_distribution":
            report["score_distribution"],

        "artifacts": {

            name: sha256_file(
                OUTPUT_DIR / name
            )

            for name in [

                "run_config.json",

                "scored_relation_candidates.csv",

                "score_summary.json",

            ]

        },

        "relation_accepted": False,

        "graph_export_eligible": False,

        "database_modified": False,

        "local_checkpoint_created": True,

    }

    write_json(

        OUTPUT_DIR / "manifest.json",

        output_manifest,

    )

    print("\n=== STEP 08_9_2 완료 ===")

    print("평가 완료:", len(completed))

    print("양방향 입력:", 2 * len(completed))

    print("이번 실행 추론 시간:", elapsed)

    print("출력 경로:", OUTPUT_DIR)


if __name__ == "__main__":

    main()