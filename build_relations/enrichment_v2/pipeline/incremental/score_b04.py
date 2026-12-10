import argparse
import hashlib
import importlib
import json
import math
import os
import random
import time
import fcntl

from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import torch
import transformers

runner = importlib.import_module(
    "build_relations.enrichment_v2.topic_relations."
    "10_score_service_candidates"
)

ce = runner.ce

ROOT = Path(
    "data/enrichment/enrichment_v2/embeddings/topics"
)

PARENT = "20261127T073335048680Z"
SNAPSHOT = "20261203T053434674066Z"

OLD = ROOT / PARENT / "service_topic_candidates_v1"
NEW = ROOT / SNAPSHOT / "service_topic_candidates_v1"

OLD_CE = OLD / "cross_encoder_v1"
OUT = NEW / "cross_encoder_v1"
CHUNKS = OUT / "chunks"

DEVICE = "mps"
SEED = 20261204
PILOT_PER_GROUP = 500
PILOT_COUNT = 3000
MIN_SCORE = -3.0

MEDIA_PAIRS = {
    "book-book",
    "book-movie",
    "book-tv",
    "movie-movie",
    "movie-tv",
    "tv-tv",
}


def read_json(path):
    return json.loads(path.read_text())


def read_jsonl(path):
    with path.open(encoding="utf-8") as f:
        return [
            json.loads(line)
            for line in f
            if line.strip()
        ]


def digest(obj):
    return hashlib.sha256(
        json.dumps(
            obj,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":")
        ).encode()
    ).hexdigest()


def key(row):
    a = int(row["topic_a"])
    b = int(row["topic_b"])
    assert a < b
    return a, b


def media_pair(row):
    return "-".join(sorted([
        row["content_type_a"],
        row["content_type_b"]
    ]))


def signature(row):
    return (
        row["context_a"],
        row["context_b"],
        row["topic_name_a"],
        row["topic_name_b"],
        int(row["content_a"]),
        int(row["content_b"])
    )


def ensure_json(path, obj):
    if path.exists():
        assert read_json(path) == obj, (
            f"기존 실행 계획 불일치: {path}"
        )
    else:
        ce.atomic_json(path, obj)


def validate_score(row, source):
    assert key(row) == key(source)

    for k in ["content_a", "content_b"]:
        assert int(row[k]) == int(source[k])

    ab = row["cross_encoder_ab"]
    ba = row["cross_encoder_ba"]
    score = row["cross_encoder_score"]

    assert all(math.isfinite(v) for v in [
        ab, ba, score
    ])

    assert math.isclose(
        score, (ab + ba) / 2,
        rel_tol=0, abs_tol=1e-10
    )

    assert math.isclose(
        row["directional_difference"],
        abs(ab - ba),
        rel_tol=0, abs_tol=1e-10
    )

    assert row["score_band"] == ce.score_band(score)
    assert not row["relation_accepted"]

    assert row["input_tokens_ab"] > 0
    assert row["input_tokens_ba"] > 0


def rebuild_score(source, previous):
    """모델 점수만 재사용하고 현재 후보 특징값으로 갱신."""

    validate_score(previous, source)

    ab = float(previous["cross_encoder_ab"])
    ba = float(previous["cross_encoder_ba"])
    score = (ab + ba) / 2
    gap = abs(ab - ba)

    return {
        "topic_a": source["topic_a"],
        "topic_b": source["topic_b"],
        "content_a": source["content_a"],
        "content_b": source["content_b"],
        "name_similarity": source["name_similarity"],
        "name_context_similarity":
            source["name_context_similarity"],
        "shared_anchor_count":
            source["shared_anchor_count"],
        "shared_b03_concept_count":
            source["shared_b03_concept_count"],
        "cross_encoder_ab": ab,
        "cross_encoder_ba": ba,
        "cross_encoder_score": score,
        "directional_difference": gap,
        "high_direction_difference": gap >= 3.0,
        "score_band": ce.score_band(score),
        "input_tokens_ab": previous["input_tokens_ab"],
        "input_tokens_ba": previous["input_tokens_ba"],
        "status": "SCORED_ONLY",
        "relation_accepted": False,
        "b03_coverage": source["b03_coverage"],
        "risk_screening_status": "NOT_SCREENED",
        "service_activated": False,
    }


def stats(values):
    a = np.asarray(values, dtype=np.float64)

    if not len(a):
        return {"count": 0}

    return {
        "count": len(a),
        "mean": round(float(a.mean()), 4),
        "median": round(float(np.median(a)), 4),
        "p10": round(float(np.percentile(a, 10)), 4),
        "p25": round(float(np.percentile(a, 25)), 4),
        "p75": round(float(np.percentile(a, 75)), 4),
        "p90": round(float(np.percentile(a, 90)), 4),
        "pass_minus3": int((a >= MIN_SCORE).sum()),
        "pass_ratio": round(
            float((a >= MIN_SCORE).mean()), 5
        ),
    }


def prepare():
    global PILOT_COUNT
    print("=== 1. 모델·실행 설정 검증 ===")

    old_plan = read_json(OLD_CE / "scoring_plan.json")
    old_summary = read_json(OLD_CE / "summary.json")
    new_summary = read_json(NEW / "summary.json")

    expected = {
        "model_id": ce.MODEL_ID,
        "model_revision": ce.MODEL_REVISION,
        "device": DEVICE,
        "dtype": "float32",
        "batch_size": ce.BATCH_SIZE,
        "chunk_size": ce.CHUNK_SIZE,
        "max_length": ce.MAX_LENGTH,
        "score_method": "BIDIRECTIONAL_LOGIT_MEAN",
        "torch_version": str(torch.__version__),
        "transformers_version": transformers.__version__,
        "scorer_code_sha256":
            ce.sha256_file(Path(ce.__file__)),
        "runner_code_sha256":
            ce.sha256_file(Path(runner.__file__)),
    }

    assert torch.backends.mps.is_available()

    assert ce.sha256_file(
        NEW / "candidates.jsonl"
    ) == new_summary["candidate_file_sha256"]

    current = read_jsonl(NEW / "candidates.jsonl")

    assert len(current) == new_summary["candidate_count"]

    current_map = {key(r): r for r in current}
    assert len(current_map) == len(current)

    for row in current:
        assert row["content_a"] != row["content_b"]
        assert not row["relation_accepted"]
        row["v1_group"] = "SERVICE_UNCLASSIFIED"
        row["risk_flags"] = ["NOT_SCREENED"]

    reusable = {}
    baseline = []
    cache_sources = []

    for sid in dict.fromkeys([PARENT, *EXTRA_PARENTS]):
        path = ROOT / sid / "service_topic_candidates_v1"
        ce_path = path / "cross_encoder_v1"

        plan = read_json(ce_path / "scoring_plan.json")
        summary = read_json(ce_path / "summary.json")

        assert plan["snapshot_id"] == sid

        for k, v in expected.items():
            actual = (
                plan.get("legacy_runner_code_sha256",
                         plan.get(k))
                if k == "runner_code_sha256"
                else plan[k]
            )
            assert actual == v, (sid, k, actual, v)

        assert summary["cross_encoder_completed"]
        assert summary["scored_count"] == plan["candidate_count"]

        assert ce.sha256_file(
            ce_path / "scoring_plan.json"
        ) == summary["plan_sha256"]

        assert ce.sha256_file(
            ce_path / "scored_candidates.jsonl"
        ) == summary["output_sha256"]

        assert ce.sha256_file(
            path / "candidates.jsonl"
        ) == plan["candidate_file_sha256"]

        previous_keys = set()
        matched = set()
        movie_pairs = set()

        with (path / "candidates.jsonl").open() as f:
            for line in f:
                if not line.strip():
                    continue

                row = json.loads(line)
                k = key(row)

                assert k not in previous_keys
                previous_keys.add(k)

                if sid == PARENT and media_pair(row) == "movie-movie":
                    movie_pairs.add(k)

                if (
                    k in current_map
                    and k not in reusable
                    and signature(row) == signature(current_map[k])
                ):
                    matched.add(k)

        score_keys = set()
        before = len(reusable)

        with (ce_path / "scored_candidates.jsonl").open() as f:
            for line in f:
                if not line.strip():
                    continue

                row = json.loads(line)
                k = key(row)

                assert k not in score_keys
                assert k in previous_keys

                score_keys.add(k)

                if k in movie_pairs:
                    baseline.append(row["cross_encoder_score"])

                if k in matched:
                    reusable[k] = rebuild_score(current_map[k], row)

        assert score_keys == previous_keys
        assert len(score_keys) == plan["candidate_count"]
        assert len(reusable) - before == len(matched)

        cache_sources.append({
            "snapshot_id": sid,
            "candidate_sha256": plan["candidate_file_sha256"],
            "score_sha256": summary["output_sha256"],
            "plan_sha256": summary["plan_sha256"],
            "reused": len(matched)
        })

        print("캐시:", sid, "| 재사용:", len(matched))

    missing = [
        row for row in current if key(row) not in reusable
    ]

    baseline_stats = stats(baseline)

    assert len(reusable) + len(missing) == len(current)

    print("전체 후보:", len(current))
    print("검증된 기존 점수:", len(reusable))
    print("신규 채점 대상:", len(missing))

    print("\n=== 3. 층화 파일럿 선정 ===")

    groups = defaultdict(list)

    for row in missing:
        groups[media_pair(row)].append(row)

    assert set(groups) <= MEDIA_PAIRS

    rng = random.Random(SEED)
    pilot = []

    for group in sorted(groups):
        population = sorted(
            groups[group], key=key
        )

        sample = rng.sample(
            population,
            min(len(population), PILOT_PER_GROUP)
        )

        pilot.extend(sample)

        print(
            group,
            "신규:", len(population),
            "파일럿:", len(sample)
        )

    if len(pilot) < len(missing):
        n = len(pilot) // ce.CHUNK_SIZE * ce.CHUNK_SIZE
        pilot = pilot[:n] if n else sorted(missing, key=key)[:ce.CHUNK_SIZE]

    PILOT_COUNT = len(pilot)

    pilot_keys = {key(r) for r in pilot}

    assert len(pilot_keys) == PILOT_COUNT

    remainder = sorted(
        [
            r for r in missing
            if key(r) not in pilot_keys
        ],
        key=key
    )

    # 파일럿을 첫 15개 청크로 고정.
    # 본 실행에서도 같은 순서로 이어서 계산한다.
    schedule = pilot + remainder

    assert len(schedule) == len(missing)
    assert (
        len(pilot) == len(schedule)
        or len(pilot) % ce.CHUNK_SIZE == 0
    )

    plan = {
        **expected,
        "purpose": "SERVICE_CROSS_ENCODER_SCORING",
        "snapshot_id": SNAPSHOT,
        "parent_snapshot_id": PARENT,
        "candidate_count": len(current),
        "candidate_file_sha256":
            new_summary["candidate_file_sha256"],
        "parent_candidate_file_sha256":
            old_plan["candidate_file_sha256"],
        "parent_score_file_sha256":
            old_summary["output_sha256"],
        "parent_plan_sha256":
            old_summary["plan_sha256"],
        "runner_code_sha256":
            ce.sha256_file(Path(__file__)),
        "legacy_runner_code_sha256":
            expected["runner_code_sha256"],
        "scoring_mode": "INCREMENTAL",
        "cache_key": "SORTED_PAIR_AND_EXACT_INPUT",
        "reused_pair_count": len(reusable),
        "new_pair_count": len(schedule),
        "new_pair_order_sha256":
            digest([key(r) for r in schedule]),
        "pilot_count": PILOT_COUNT,
        "pilot_per_media_pair": PILOT_PER_GROUP,
        "pilot_seed": SEED,
        "pilot_pair_sha256":
            digest([key(r) for r in pilot]),
        "b03_policy_id": new_summary["b03_policy_id"],
        "cache_sources": cache_sources,
        "b03_evidence_usage":
            "SHARED_CONCEPT_FEATURE_NOT_FILTER",
        "risk_screening_completed": False,
        "quality_evaluation": False,
        "automatic_acceptance": False,
    }

    ensure_json(OUT / "scoring_plan.json", plan)

    ensure_json(
        OUT / "pilot_pairs.json",
        {
            "snapshot_id": SNAPSHOT,
            "seed": SEED,
            "pairs": [
                {
                    "topic_a": r["topic_a"],
                    "topic_b": r["topic_b"],
                    "media_pair": media_pair(r)
                }
                for r in pilot
            ]
        }
    )

    plan_hash = ce.sha256_file(
        OUT / "scoring_plan.json"
    )

    print("실행 계획 고정 PASS")

    return (
        current,
        reusable,
        schedule,
        baseline_stats,
        plan_hash,
    )


def load_chunk_scores(rows, plan_hash):
    result = {}

    for index, start in enumerate(
        range(0, len(rows), ce.CHUNK_SIZE), 1
    ):
        batch = rows[start:start + ce.CHUNK_SIZE]

        path = CHUNKS / f"chunk_{index:06d}.json"

        scores = ce.validate_chunk(
            path, batch, plan_hash, DEVICE
        )

        for row, score in zip(batch, scores):
            k = key(row)
            assert k not in result

            result[k] = rebuild_score(
                row, score
            )

    assert len(result) == len(rows)

    return result


def run_pilot(schedule, baseline, plan_hash):
    print("\n=== 4. CE 파일럿 실행 ===")

    rows = schedule[:PILOT_COUNT]

    start = time.perf_counter()

    resumed = runner.calculate(
        rows, CHUNKS, plan_hash, DEVICE
    ) if rows else 0

    elapsed = time.perf_counter() - start

    scores = load_chunk_scores(rows, plan_hash)

    by_media = defaultdict(list)
    by_channel = defaultdict(list)

    max_tokens = 0
    truncated = 0

    for row in rows:
        score = scores[key(row)]
        value = score["cross_encoder_score"]

        by_media[media_pair(row)].append(value)

        channel = "+".join(sorted(
            row["discovery_methods"]
        ))

        by_channel[channel].append(value)

        length = max(
            score["input_tokens_ab"],
            score["input_tokens_ba"]
        )

        max_tokens = max(max_tokens, length)
        truncated += int(length > ce.MAX_LENGTH)

    report = {
        "snapshot_id": SNAPSHOT,
        "plan_sha256": plan_hash,
        "pilot_count": len(scores),
        "previous_movie_movie": baseline,
        "by_media_pair": {
            k: stats(v)
            for k, v in sorted(by_media.items())
        },
        "by_discovery_channel": {
            k: stats(v)
            for k, v in sorted(by_channel.items())
        },
        "max_input_tokens": max_tokens,
        "truncated_pair_count": truncated,
        "completed": True,
    }

    ensure_json(
        OUT / "pilot_summary.json", report
    )

    print("\n=== 5. 파일럿 CE 결과 ===")

    print("기존 영화-영화 기준:", baseline)

    for group, result in report[
        "by_media_pair"
    ].items():
        print(group, result)

    print("\n=== 검색 채널별 결과 ===")

    for group, result in report[
        "by_discovery_channel"
    ].items():
        print(group, result)

    print("\n=== 처리 시간 ===")

    new_count = PILOT_COUNT - resumed

    print("파일럿 전체:", PILOT_COUNT)
    print("기존 체크포인트 재사용:", resumed)
    print("이번 실행 실제 계산:", new_count)
    print("이번 실행 시간:", round(elapsed, 3))

    if new_count > 0:
        rate = new_count / elapsed

        remaining = len(schedule) - PILOT_COUNT

        print("초당 신규 쌍:", round(rate, 3))
        print("남은 계산:", remaining)

        print(
            "본 실행 예상 시간(h):",
            round(remaining / rate / 3600, 3)
        )

    print("최대 입력 토큰:", max_tokens)
    print("잘린 후보 쌍:", truncated)
    print("파일럿 점수 저장 및 검증 PASS")
    print("전체 CE 계산은 실행하지 않음")
    print("DB 변경 없음")


def run_full(current, reusable, schedule, plan_hash):
    pilot_report = read_json(
        OUT / "pilot_summary.json"
    )

    assert pilot_report["completed"]
    assert pilot_report["plan_sha256"] == plan_hash
    assert pilot_report["pilot_count"] == PILOT_COUNT

    load_chunk_scores(
        schedule[:PILOT_COUNT], plan_hash
    )

    print("\n=== 전체 신규 CE 계산 ===")

    start = time.perf_counter()

    resumed = runner.calculate(
        schedule, CHUNKS, plan_hash, DEVICE
    ) if schedule else 0

    calculated = load_chunk_scores(
        schedule, plan_hash
    )

    assert not (
        set(reusable) & set(calculated)
    )

    assert len(reusable) + len(calculated) == len(current)

    output = OUT / "scored_candidates.jsonl"
    temp = OUT / "scored_candidates.jsonl.tmp"

    bands = Counter()
    max_tokens = 0
    truncated = 0
    count = 0

    with temp.open("w", encoding="utf-8") as f:
        for source in current:
            k = key(source)

            score = (
                reusable[k]
                if k in reusable
                else calculated[k]
            )

            validate_score(score, source)

            bands[score["score_band"]] += 1

            length = max(
                score["input_tokens_ab"],
                score["input_tokens_ba"]
            )

            max_tokens = max(max_tokens, length)
            truncated += int(length > ce.MAX_LENGTH)

            f.write(json.dumps(
                score,
                ensure_ascii=False,
                allow_nan=False
            ) + "\n")

            count += 1

        f.flush()
        os.fsync(f.fileno())

    assert count == len(current)

    os.replace(temp, output)

    summary = {
        "created_at": datetime.now(
            timezone.utc
        ).isoformat(),
        "purpose": "SERVICE_CROSS_ENCODER_SCORING",
        "candidate_count": len(current),
        "scored_count": count,
        "directional_score_count": count * 2,
        "parent_cache_reused_count": len(reusable),
        "incremental_scored_count": len(calculated),
        "checkpoint_reused_count": resumed,
        "pilot_reused_count": PILOT_COUNT,
        "score_band_counts": dict(bands),
        "s1_count": bands["S1"],
        "s1_ratio": bands["S1"] / count,
        "max_input_tokens": max_tokens,
        "truncated_pair_count": truncated,
        "plan_sha256": plan_hash,
        "output_sha256": ce.sha256_file(output),
        "cross_encoder_completed": True,
        "risk_screening_completed": False,
        "quality_evaluation_completed": False,
        "accepted_count": 0,
        "service_activated": False,
        "db_changed": False,
        "llm_api_called": False,
        "elapsed_seconds": round(
            time.perf_counter() - start, 3
        ),
    }

    ce.atomic_json(
        OUT / "summary.json", summary
    )

    print(json.dumps(
        summary, ensure_ascii=False, indent=2
    ))

    print("전체 CE 저장 완료:", output)
    print("DB 변경 없음")
    print("PASS")


def main():
    global PARENT, SNAPSHOT, OLD, NEW, OLD_CE, OUT, CHUNKS
    global EXTRA_PARENTS
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--phase",
        choices=["plan", "pilot", "full"],
        default="pilot"
    )

    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--parent", required=True)
    parser.add_argument("--extra-parent", action="append", default=[])
    args = parser.parse_args()

    SNAPSHOT = args.snapshot
    PARENT = args.parent
    EXTRA_PARENTS = args.extra_parent

    assert SNAPSHOT not in [PARENT, *EXTRA_PARENTS]

    OLD = ROOT / PARENT / "service_topic_candidates_v1"
    NEW = ROOT / SNAPSHOT / "service_topic_candidates_v1"
    OLD_CE = OLD / "cross_encoder_v1"
    OUT = NEW / "cross_encoder_v1"
    CHUNKS = OUT / "chunks"

    OUT.mkdir(parents=True, exist_ok=True)
    CHUNKS.mkdir(exist_ok=True)

    with (OUT / ".execution.lock").open("a") as lock:

        fcntl.flock(
            lock,
            fcntl.LOCK_EX | fcntl.LOCK_NB
        )

        if (OUT / "summary.json").exists():
            saved = read_json(OUT / "summary.json")

            assert saved["cross_encoder_completed"]

            assert ce.sha256_file(
                OUT / "scored_candidates.jsonl"
            ) == saved["output_sha256"]

            print("이미 전체 CE 계산 완료")
            return

        (
            current,
            reusable,
            schedule,
            baseline,
            plan_hash
        ) = prepare()

        if args.phase == "plan":
            return

        if args.phase == "pilot":
            run_pilot(
                schedule, baseline, plan_hash
            )
        else:
            run_full(
                current, reusable,
                schedule, plan_hash
            )


if __name__ == "__main__":
    main()
