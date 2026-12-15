#!/usr/bin/env python3

"""전체 개념 관계 검증용 블라인드 배치 생성."""

import json
import random
import hashlib
from pathlib import Path
from collections import Counter


ROOT = Path(__file__).resolve().parents[2]

BASE = ROOT / "build_relations/serving/results"

OUT = BASE / "relation_review_full_v1"

OLD = (
    BASE / "relation_review_v1"
    / "llm_calibration_somsom_v1"
)

SNAPSHOT = OUT / "relations_snapshot.jsonl"

PROMPT = (
    ROOT / "build_relations/serving/prompts"
    / "concept_relation_review_v1.txt"
)

OLD_EVALUATION = (
    OLD / "evaluation"
    / "merged_evaluation.jsonl"
)

BATCH_SIZE = 50

SEED = 20261128

HOLDOUT_COUNTS = {
    "R1": 30,
    "R2": 30,
    "R3": 200,
    "R4": 30,
    "R5": 20,
    "BOOK_CO_TOPIC": 30,
}

EXPECTED_SNAPSHOT_SHA = (
    "ae6cbef322c043ad0ca84b1bd878379910"
    "a852e5e496cdb4633d82e214dd4154"
)

EXPECTED_PROMPT_SHA = (
    "422568670ae1a94d2920c5727c7c9e802"
    "03dabb6dfd54b2e8024e48b73d157fe"
)

LABELS = {
    "DIRECT",
    "INDIRECT",
    "IRRELEVANT",
    "UNCERTAIN",
}


def sha256(path):
    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


def read_json(path):
    return json.loads(
        path.read_text(encoding="utf-8")
    )


def read_jsonl(path):
    with path.open(encoding="utf-8") as f:
        return [
            json.loads(line)
            for line in f
            if line.strip()
        ]


def save_bytes(path, data):

    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    if path.exists():

        if path.read_bytes() != data:
            raise RuntimeError(
                f"기존 파일과 내용 불일치: {path}"
            )

        return

    tmp = path.with_suffix(
        path.suffix + ".tmp"
    )

    tmp.write_bytes(data)
    tmp.replace(path)


def save_json(path, data):
    save_bytes(
        path,
        (
            json.dumps(
                data,
                ensure_ascii=False,
                indent=2,
            ) + "\n"
        ).encode("utf-8")
    )


def save_jsonl(path, rows):

    content = "".join(
        json.dumps(
            row,
            ensure_ascii=False,
        ) + "\n"
        for row in rows
    )

    save_bytes(
        path,
        content.encode("utf-8"),
    )


def pair_key(row):
    return tuple(sorted([
        row["concept_a"],
        row["concept_b"],
    ]))


def signature(row):

    result = set()

    for expression in row["relations"]:

        parts = expression.split("→")

        if len(parts) != 2:
            raise ValueError(
                f"관계 표현 오류: {expression}"
            )

        labels = [
            " ".join(x.split())
            for x in parts
        ]

        result.add(
            tuple(sorted(labels))
        )

    return frozenset(result)


def blind_row(row):
    return {
        "review_id": row["review_id"],
        "relations": row["relations"],
    }


# ==================================================
# 1. 원본 데이터 및 실행 조건 검증
# ==================================================

def main():

    if sha256(SNAPSHOT) != EXPECTED_SNAPSHOT_SHA:
        raise RuntimeError(
            "스냅샷 해시 불일치"
        )

    if sha256(PROMPT) != EXPECTED_PROMPT_SHA:
        raise RuntimeError(
            "프롬프트 해시 불일치"
        )

    old_plan = read_json(
        OLD / "plan.json"
    )

    assert old_plan["model"] == "gpt-6-luna"

    assert (
        old_plan["prompt_sha256"]
        == EXPECTED_PROMPT_SHA
    )

    assert old_plan["provider"] == "SOMSOM"

    assert (
        old_plan["api_type"]
        == "chat_completions"
    )

    rows = read_jsonl(SNAPSHOT)
    old_rows = read_jsonl(OLD_EVALUATION)

    assert len(rows) == 42886
    assert len(old_rows) == 220

    current = {
        pair_key(r): r
        for r in rows
    }

    assert len(current) == len(rows)

    assert len({
        r["review_id"]
        for r in rows
    }) == len(rows)

    assert all(
        r["traversal_eligible"] is True
        for r in rows
    )

    # 기존 API 평가 결과와 실행 기록 확인

    old_api = {}

    for i in range(1, 6):

        stem = f"batch_{i:02d}"

        report = read_json(
            OLD / "usage" / f"{stem}.json"
        )

        assert report["output_validated"]

        assert (
            report["response_model"]
            == "gpt-6-luna"
        )

        assert (
            report["prompt_sha256"]
            == EXPECTED_PROMPT_SHA
        )

        judgments = read_json(
            OLD / "judgments" / f"{stem}.json"
        )

        for judgment in judgments:

            rid = judgment["review_id"]

            if rid in old_api:
                raise ValueError(
                    f"기존 평가 중복: {rid}"
                )

            old_api[rid] = judgment

    assert len(old_api) == 220

    # ==================================================
    # 2. 기존 평가 재사용
    # ==================================================

    reused = []

    reused_ids = set()

    for old in old_rows:

        key = pair_key(old)

        if key not in current:
            raise RuntimeError(
                "기존 관계가 스냅샷에 없음"
            )

        row = current[key]

        if signature(old) != signature(row):
            raise RuntimeError(
                "기존 관계 라벨 불일치"
            )

        if (
            old["luna"]
            != old_api[old["review_id"]]
        ):
            raise RuntimeError(
                "기존 Luna 평가 원본 불일치"
            )

        rid = row["review_id"]

        if rid in reused_ids:
            raise ValueError(
                f"재사용 관계 중복: {rid}"
            )

        assert old["luna"]["label"] in LABELS

        reused_ids.add(rid)

        reused.append({

            "review_id": rid,

            "previous_review_id":
                old["review_id"],

            "concept_a": row["concept_a"],

            "concept_b": row["concept_b"],

            "relations": row["relations"],

            "rule_id": row["rule_id"],

            "luna": {
                **old["luna"],
                "review_id": rid,
            },

            "previous_consensus":
                old["decision"],

            "previous_gpt": old["gpt"],

            "previous_claude": old["claude"],

            "review_source":
                "CALIBRATION_REUSED",

            "prompt_sha256":
                EXPECTED_PROMPT_SHA,

        })

    pending = [
        r for r in rows
        if r["review_id"] not in reused_ids
    ]

    assert len(reused) == 220
    assert len(pending) == 42666

    # ==================================================
    # 3. 독립 홀드아웃 사전 고정
    # ==================================================

    rng = random.Random(SEED)

    holdout = []

    for rule, count in HOLDOUT_COUNTS.items():

        population = sorted(
            [
                r for r in pending
                if r["rule_id"] == rule
            ],
            key=lambda r: r["review_id"]
        )

        selected = rng.sample(
            population,
            count,
        )

        holdout.extend(selected)

    holdout_ids = {
        r["review_id"]
        for r in holdout
    }

    assert len(holdout) == 340
    assert len(holdout_ids) == 340

    assert not (
        holdout_ids & reused_ids
    )

    save_jsonl(
        OUT / "holdout_manifest.jsonl",
        holdout,
    )

    # 고성능 심사자에게 제공할 블라인드 입력

    holdout_blind = [
        blind_row(r)
        for r in holdout
    ]

    random.Random(SEED + 1).shuffle(
        holdout_blind
    )

    for i in range(
        0, len(holdout_blind), BATCH_SIZE
    ):

        batch_no = i // BATCH_SIZE + 1

        save_json(
            OUT / "holdout_blind"
            / f"blind_batch_{batch_no:03d}.json",

            holdout_blind[i:i + BATCH_SIZE],
        )

    # ==================================================
    # 4. 전체 Luna 블라인드 배치
    # ==================================================

    pending = sorted(
        pending,
        key=lambda r: r["review_id"],
    )

    random.Random(SEED + 2).shuffle(
        pending
    )

    batch_manifest = []

    all_batch_ids = []

    for i in range(
        0, len(pending), BATCH_SIZE
    ):

        batch_no = i // BATCH_SIZE + 1

        subset = pending[
            i:i + BATCH_SIZE
        ]

        blind = [
            blind_row(r)
            for r in subset
        ]

        name = (
            f"blind_batch_{batch_no:04d}.json"
        )

        path = OUT / "blind" / name

        save_json(path, blind)

        ids = [
            r["review_id"]
            for r in blind
        ]

        all_batch_ids.extend(ids)

        batch_manifest.append({

            "batch_no": batch_no,

            "filename": name,

            "relation_count": len(blind),

            "sha256": sha256(path),

            "review_ids": ids,

        })

    assert len(batch_manifest) == 854

    assert len(all_batch_ids) == 42666

    assert (
        len(set(all_batch_ids))
        == len(all_batch_ids)
    )

    assert not (
        set(all_batch_ids) & reused_ids
    )

    assert (
        set(all_batch_ids) | reused_ids
    ) == {
        r["review_id"]
        for r in rows
    }

    # 홀드아웃도 전체 Luna 평가에 포함됨.

    assert holdout_ids.issubset(
        set(all_batch_ids)
    )

    # ==================================================
    # 5. 실행 계획 및 재사용 결과 저장
    # ==================================================

    save_jsonl(
        OUT / "reused_judgments.jsonl",
        reused,
    )

    save_jsonl(
        OUT / "pending_relations.jsonl",
        pending,
    )

    save_jsonl(
        OUT / "batch_manifest.jsonl",
        batch_manifest,
    )

    plan = {

        "provider": "SOMSOM",

        "api_type": "chat_completions",

        "model": "gpt-6-luna",

        "reasoning_effort":
            old_plan["reasoning_effort"],

        "max_output_tokens":
            old_plan["max_output_tokens"],

        "prompt_sha256": sha256(PROMPT),

        "snapshot_sha256": sha256(SNAPSHOT),

        "old_evaluation_sha256":
            sha256(OLD_EVALUATION),

        "batch_manifest_sha256":
            sha256(OUT / "batch_manifest.jsonl"),

        "reused_judgments_sha256":
            sha256(OUT / "reused_judgments.jsonl"),

        "holdout_manifest_sha256":
            sha256(OUT / "holdout_manifest.jsonl"),

        "total_relations": len(rows),

        "reused_relations": len(reused),

        "pending_relations": len(pending),

        "batch_size": BATCH_SIZE,

        "batch_count": len(batch_manifest),

        "seed": SEED,

        "holdout_counts": HOLDOUT_COUNTS,

        "holdout_total": len(holdout),

        "holdout_included_in_luna": True,

        "rule_counts": dict(
            Counter(
                r["rule_id"] for r in rows
            )
        ),

        "pending_rule_counts": dict(
            Counter(
                r["rule_id"] for r in pending
            )
        ),

        "pricing_basis":
            "SOMSOM_EMPIRICAL_ESTIMATE",

        "estimated_credits_per_relation":
            7.87 / 220,

        "estimated_total_credits":
            len(pending) * 7.87 / 220,

        "api_called": False,

        "db_changed": False,

    }

    save_json(
        OUT / "plan.json",
        plan,
    )

    print("=== 전체 검증 배치 준비 완료 ===")

    print(json.dumps(
        plan,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n=== 기존 평가 재사용 ===")

    print(dict(Counter(
        r["previous_consensus"]
        for r in reused
    )))

    print("\n=== 독립 홀드아웃 ===")

    print(dict(Counter(
        r["rule_id"]
        for r in holdout
    )))

    print("\n=== 배치 크기 ===")

    print(dict(Counter(
        b["relation_count"]
        for b in batch_manifest
    )))

    print("\n=== 첫 배치 예시 ===")

    first = read_json(
        OUT / "blind"
        / batch_manifest[0]["filename"]
    )

    print(json.dumps(
        first[:5],
        ensure_ascii=False,
        indent=2,
    ))

    print("\nAPI 호출 없음")
    print("DB 변경 없음")


if __name__ == "__main__":
    main()