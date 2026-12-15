import json
import hashlib
from pathlib import Path
from collections import defaultdict, Counter

import numpy as np


ROOT = Path(__file__).resolve().parents[2]

BASE = (
    ROOT
    / "build_relations/serving/results"
    / "relation_review_v1/context_diagnostic_v1"
)


def read_jsonl(path):

    with path.open(encoding="utf-8") as f:

        return [
            json.loads(line)
            for line in f
            if line.strip()
        ]


def auc(rows, score_key):

    positives = [
        r[score_key]
        for r in rows
        if r["decision"] == "KEEP"
        and r.get(score_key) is not None
    ]

    negatives = [
        r[score_key]
        for r in rows
        if r["decision"] == "BLOCK_CANDIDATE"
        and r.get(score_key) is not None
    ]

    if not positives or not negatives:
        return None

    wins = sum(
        1 if p > n
        else 0.5 if p == n
        else 0

        for p in positives
        for n in negatives
    )

    return wins / (
        len(positives) * len(negatives)
    )


def describe(values):

    if not values:
        return None

    a = np.asarray(
        values,
        dtype=np.float64,
    )

    return {
        "count": len(a),
        "min": float(a.min()),
        "p25": float(np.quantile(a, 0.25)),
        "median": float(np.median(a)),
        "p75": float(np.quantile(a, 0.75)),
        "max": float(a.max()),
    }


def evaluate_thresholds(rows, min_works):

    keep = [
        r for r in rows
        if r["decision"] == "KEEP"
    ]

    block = [
        r for r in rows
        if r["decision"] == "BLOCK_CANDIDATE"
    ]

    def eligible(r):

        return (
            r["context_similarity"] is not None
            and r["min_work_count"] >= min_works
        )

    # 점수 미확인 관계는 차단하지 않음

    thresholds = sorted({
        r["context_similarity"]
        for r in rows
        if r["decision"] in {
            "KEEP", "BLOCK_CANDIDATE"
        }
        and eligible(r)
    })

    thresholds = [
        float("-inf")
    ] + [
        float(np.nextafter(t, np.inf))
        for t in thresholds
    ]

    trials = []

    for threshold in thresholds:

        false_blocks = sum(
            eligible(r)
            and r["context_similarity"] < threshold
            for r in keep
        )

        detected = sum(
            eligible(r)
            and r["context_similarity"] < threshold
            for r in block
        )

        trials.append({
            "threshold": (
                threshold
                if np.isfinite(threshold)
                else None
            ),
            "normal_loss": false_blocks,
            "normal_loss_rate": (
                false_blocks / len(keep)
            ),
            "error_detected": detected,
            "error_detection_rate": (
                detected / len(block)
            ),
        })

    results = []

    for budget in [0.0, 0.05, 0.10, 0.20]:

        allowed = [
            t for t in trials
            if t["normal_loss_rate"] <= budget
        ]

        best = max(
            allowed,
            key=lambda t: (
                t["error_detected"],
                -t["normal_loss"],
            )
        )

        results.append({
            "min_works": min_works,
            "loss_budget": budget,
            "eligible_keep": sum(
                eligible(r) for r in keep
            ),
            "eligible_block": sum(
                eligible(r) for r in block
            ),
            **best,
        })

    return results


def main():

    pairs = read_jsonl(
        BASE / "input_pairs.jsonl"
    )

    memberships = read_jsonl(
        BASE / "concept_work_memberships.jsonl"
    )

    works = read_jsonl(
        BASE / "unique_works.jsonl"
    )

    concepts = json.loads(
        (BASE / "target_concepts.json")
        .read_text()
    )

    plan = json.loads(
        (BASE / "embedding_plan.json")
        .read_text()
    )

    input_hash = hashlib.sha256(
        (BASE / "unique_works.jsonl")
        .read_bytes()
    ).hexdigest()

    assert input_hash == plan["input_sha256"]

    vector_path = BASE / "work_embeddings.npz"

    output_hash = hashlib.sha256(
        vector_path.read_bytes()
    ).hexdigest()

    assert output_hash == plan["output_sha256"]

    with np.load(
        vector_path,
        allow_pickle=False,
    ) as data:

        content_ids = data["content_ids"]
        vectors = data["vectors"].astype(
            np.float64
        )

    assert len(pairs) == 115
    assert len(concepts) == 168
    assert vectors.shape == (1325, 1024)

    assert len(set(content_ids.tolist())) == 1325

    assert set(content_ids.tolist()) == {
        r["content_id"] for r in works
    }

    assert np.isfinite(vectors).all()

    assert np.allclose(
        np.linalg.norm(vectors, axis=1),
        1.0,
        atol=1e-5,
    )

    labels = Counter(
        r["decision"] for r in pairs
    )

    assert labels == {
        "KEEP": 85,
        "BLOCK_CANDIDATE": 19,
        "DISAGREEMENT": 9,
        "HOLD": 2,
    }

    work_vectors = dict(
        zip(content_ids.tolist(), vectors)
    )

    members = defaultdict(set)

    for r in memberships:

        members[
            r["concept_key"]
        ].add(r["content_id"])

    centroids = {}
    stats = {}

    for key, label in sorted(
        concepts.items()
    ):

        all_ids = members[key]

        valid_ids = sorted(
            cid for cid in all_ids
            if cid in work_vectors
        )

        stats[key] = {
            "concept_key": key,
            "label": label,
            "total_works": len(all_ids),
            "valid_works": len(valid_ids),
            "centroid_norm": None,
        }

        if not valid_ids:
            continue

        matrix = np.stack([
            work_vectors[cid]
            for cid in valid_ids
        ])

        mean = matrix.mean(axis=0)

        norm = float(
            np.linalg.norm(mean)
        )

        assert np.isfinite(norm)
        assert norm > 0

        centroids[key] = mean / norm

        stats[key]["centroid_norm"] = norm

    results = []

    for r in pairs:

        a = r["pair_low"]
        b = r["pair_high"]

        score = None

        if a in centroids and b in centroids:

            score = float(np.clip(
                np.dot(
                    centroids[a],
                    centroids[b],
                ),
                -1.0,
                1.0,
            ))

        n_a = stats[a]["valid_works"]
        n_b = stats[b]["valid_works"]

        results.append({
            **r,

            "context_similarity": score,

            "work_count_a": n_a,
            "work_count_b": n_b,

            "min_work_count": min(n_a, n_b),

            "centroid_norm_a":
                stats[a]["centroid_norm"],

            "centroid_norm_b":
                stats[b]["centroid_norm"],

            "shared_work_count": len(
                members[a] & members[b]
            ),
        })

    assert all(
        r["shared_work_count"] == 0
        for r in results
    )

    scoreable = [
        r for r in results
        if r["context_similarity"] is not None
    ]

    coverage = Counter(
        r["decision"] for r in scoreable
    )

    assert coverage == {
        "KEEP": 81,
        "BLOCK_CANDIDATE": 18,
        "DISAGREEMENT": 9,
        "HOLD": 2,
    }

    print("=== 개념 중심 벡터 ===")

    print("전체 개념:", len(concepts))
    print("벡터 생성:", len(centroids))

    print("벡터 없음:",
          len(concepts) - len(centroids))

    print("\n=== 검증 가능 관계 ===")

    print(dict(coverage))

    print("\n=== 점수 분포 ===")

    distributions = {}

    for decision in [
        "KEEP",
        "BLOCK_CANDIDATE",
        "DISAGREEMENT",
        "HOLD",
    ]:

        values = [
            r["context_similarity"]
            for r in scoreable
            if r["decision"] == decision
        ]

        d = describe(values)

        distributions[decision] = d

        print(decision, d)

    print("\n=== ROC-AUC 비교 ===")

    comparisons = []

    for min_works in [1, 3, 5]:

        cohort = [
            r for r in scoreable
            if r["min_work_count"] >= min_works
        ]

        counts = Counter(
            r["decision"]
            for r in cohort
        )

        # 동일 표본에서 기존 신호와 비교

        comparison_rows = [
            {
                **r,
                "rank_score": (
                    -float(r["mutual_rank"])
                    if r["mutual_rank"] is not None
                    else None
                ),
            }
            for r in cohort
        ]

        report = {
            "min_works": min_works,
            "counts": dict(counts),

            "context_auc": auc(
                comparison_rows,
                "context_similarity",
            ),

            "embedding_auc": auc(
                comparison_rows,
                "max_similarity",
            ),

            "mutual_rank_auc": auc(
                comparison_rows,
                "rank_score",
            ),

            "weight_auc": auc(
                comparison_rows,
                "weight",
            ),
        }

        comparisons.append(report)

        print(json.dumps(
            report,
            ensure_ascii=False,
        ))

    print("\n=== 차단 기준 탐색 ===")

    thresholds = []

    for min_works in [1, 3, 5]:

        reports = evaluate_thresholds(
            results,
            min_works,
        )

        thresholds.extend(reports)

        for report in reports:

            print(json.dumps(
                report,
                ensure_ascii=False,
            ))

    print("\n=== 오류 관계 중 높은 맥락 유사도 ===")

    errors = sorted(
        [
            r for r in scoreable
            if r["decision"] == "BLOCK_CANDIDATE"
        ],
        key=lambda r:
            -r["context_similarity"],
    )

    for r in errors[:10]:

        print(
            r["review_id"],
            r["label_a"],
            "<->",
            r["label_b"],
            "| score:",
            round(r["context_similarity"], 4),
            "| DF:",
            r["work_count_a"],
            r["work_count_b"],
        )

    print("\n=== 정상 관계 중 낮은 맥락 유사도 ===")

    normal = sorted(
        [
            r for r in scoreable
            if r["decision"] == "KEEP"
        ],
        key=lambda r:
            r["context_similarity"],
    )

    for r in normal[:10]:

        print(
            r["review_id"],
            r["label_a"],
            "<->",
            r["label_b"],
            "| score:",
            round(r["context_similarity"], 4),
            "| DF:",
            r["work_count_a"],
            r["work_count_b"],
        )

    (BASE / "scored_relations.jsonl").write_text(
        "".join(
            json.dumps(
                r,
                ensure_ascii=False,
                allow_nan=False,
            ) + "\n"
            for r in results
        )
    )

    (BASE / "concept_context_stats.jsonl").write_text(
        "".join(
            json.dumps(
                r,
                ensure_ascii=False,
                allow_nan=False,
            ) + "\n"
            for r in stats.values()
        )
    )

    centroid_keys = sorted(centroids)

    np.savez_compressed(
        BASE / "concept_centroids.npz",

        concept_keys=np.array(
            centroid_keys,
            dtype=str,
        ),

        vectors=np.stack([
            centroids[k]
            for k in centroid_keys
        ]).astype(np.float32),
    )

    success = [
        r for r in thresholds
        if r["min_works"] == 1
        and r["loss_budget"] == 0.05
    ][0]

    passed = (
        success["normal_loss"] <= 4
        and success["error_detected"] >= 10
    )

    summary = {
        "input_pairs": len(pairs),
        "target_concepts": len(concepts),
        "centroid_count": len(centroids),
        "coverage": dict(coverage),
        "distributions": distributions,
        "auc_comparisons": comparisons,
        "threshold_results": thresholds,
        "diagnostic_criterion_passed": passed,
        "independent_validation_completed": False,
        "policy_applied": False,
        "db_changed": False,
    }

    (BASE / "diagnostic_report.json").write_text(
        json.dumps(
            summary,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        ) + "\n"
    )

    print("\n=== 사전 성공 기준 ===")

    print("정상 손실:", success["normal_loss"], "/ 85")
    print("오류 탐지:", success["error_detected"], "/ 19")

    print("기준 충족:", passed)

    print("독립 검증 미수행")
    print("서비스 정책 미적용")
    print("DB 변경 없음")

    print("=== VALIDATION PASSED ===")


if __name__ == "__main__":
    main()