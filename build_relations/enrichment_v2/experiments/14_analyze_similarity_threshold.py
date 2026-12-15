
"""BGE 토픽-개념 연결 임계값 탐색.

- 누적 445쌍 A/B cosine 재계산
- 기존 BGE RRF 순위 재현 검증
- A / B / OR / AND 임계값 비교
- Top 3 / 5 / 10 연결 정책 비교
- 정밀도, 유지율, 노이즈 제거율, 커버리지
- 단일 작품 개발용 임계값 분석
- DB 변경 및 LLM 호출 없음
"""

import argparse
import hashlib
import importlib
import json

from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import torch

from sentence_transformers import SentenceTransformer


analysis = importlib.import_module(
    "build_relations.enrichment_v2.experiments."
    "11_analyze_full_search"
)

base = importlib.import_module(
    "build_relations.enrichment_v2.experiments."
    "02_compare_anchor_search"
)

ROOT = Path("data/enrichment/enrichment_v2")

EXPANSION_DIR = (
    ROOT / "experiments/dictionary_expansion"
)

VECTOR_DIR = (
    ROOT / "embeddings/bge_m3_dense_1024_len128_v1"
)

OUTPUT_DIR = (
    ROOT / "experiments/similarity_threshold"
)

MODEL_ID = "BAAI/bge-m3"

MODEL_REVISION = (
    "5617a9f61b028005a4858fdac845db406aefb181"
)

THRESHOLDS = [
    round(float(x), 2)
    for x in np.arange(0.30, 0.96, 0.05)
]


# ==========================================
# 01. 입력 파일
# ==========================================

def resolve_analysis(content_id, path):

    if path:
        return Path(path)

    matches = sorted(
        (EXPANSION_DIR / str(content_id)).glob(
            "*/*/analysis/*/summary.json"
        )
    )

    if len(matches) != 1:
        raise ValueError(
            "분석 결과가 하나가 아닙니다. "
            "--analysis-dir 지정 필요"
        )

    return matches[0].parent


def load_sources(folder, content_id):

    summary = analysis.read_json(
        folder / "summary.json"
    )

    if summary["content_id"] != content_id:
        raise ValueError("content_id 불일치")

    if not summary[
        "evaluation_config_independently_verified"
    ]:
        raise ValueError("평가 설정 미검증")

    expansion_dir = folder.parents[1]

    expansion_path = (
        expansion_dir / "comparison.json"
    )

    if analysis.file_sha256(expansion_path) != (
        summary["source_files"]["comparison_sha256"]
    ):
        raise ValueError("확장 비교 파일 변경됨")

    expansion = analysis.read_json(expansion_path)

    previous_analysis = Path(
        expansion["source_files"]["analysis_dir"]
    )

    full_dir = previous_analysis.parents[1]

    comparison_path = full_dir / "comparison.json"

    if analysis.file_sha256(comparison_path) != (
        expansion["source_files"]["comparison_sha256"]
    ):
        raise ValueError("기존 검색 결과 변경됨")

    comparison = analysis.read_json(comparison_path)

    snapshot_path = full_dir / "eligible_snapshot.json"

    if analysis.file_sha256(snapshot_path) != (
        expansion["source_files"]["eligible_snapshot_sha256"]
    ):
        raise ValueError("검색 대상 스냅샷 변경됨")

    snapshot = analysis.read_json(snapshot_path)

    reviews = analysis.read_csv(
        folder / "cumulative_reviews.csv"
    )

    keys = analysis.read_json(
        folder / "cumulative_review_key.json"
    )

    if len(reviews) != summary["cumulative_review_count"]:
        raise ValueError("누적 평가 개수 불일치")

    if comparison["pilot_run_id"] != summary["pilot_run_id"]:
        raise ValueError("파일럿 실행 ID 불일치")

    if comparison["evaluation_version"] != (
        "topic-relevance-blind-v1"
    ):
        raise ValueError("평가 버전 불일치")

    return comparison, snapshot, reviews, keys


# ==========================================
# 02. BGE 벡터 및 모델
# ==========================================

def load_vectors(comparison):

    path = VECTOR_DIR / "bge_embeddings.npz"

    vector_hash = analysis.file_sha256(path)

    if vector_hash != comparison["bge_vector_sha256"]:
        raise ValueError("BGE 벡터 파일 변경됨")

    if comparison["bge_revision"] != MODEL_REVISION:
        raise ValueError("BGE 모델 revision 불일치")

    with np.load(path, allow_pickle=False) as data:

        ids = data["concept_ids"].astype(str)

        labels = data["labels"].astype(str)

        vectors = data["embeddings"].astype(
            np.float64
        )

    if len(set(ids)) != len(ids):
        raise ValueError("개념 ID 중복")

    if len(labels) != len(ids):
        raise ValueError("개념 라벨 개수 오류")

    if vectors.shape != (len(ids), 1024):
        raise ValueError("BGE 벡터 차원 오류")

    norms = np.linalg.norm(
        vectors, axis=1, keepdims=True
    )

    if (
        not np.isfinite(vectors).all()
        or not np.isfinite(norms).all()
        or np.any(norms <= 0)
    ):
        raise ValueError("비정상 벡터")

    vectors /= norms

    return ids, labels, vectors, vector_hash


def load_model():

    device = (
        "mps"
        if torch.backends.mps.is_available()
        else "cpu"
    )

    model = SentenceTransformer(
        MODEL_ID,
        revision=MODEL_REVISION,
        device=device,
        local_files_only=True,
    )

    model.max_seq_length = 128
    model.float()
    model.eval()

    return model, device


def get_anchors(topic):

    anchors = []

    for item in topic["anchors"]:

        if isinstance(item, str):
            value = item.strip()

        else:
            value = (
                item.get("original_name")
                or item.get("normalized_name")
                or item.get("name")
                or ""
            ).strip()

        if value:
            anchors.append(value)

    return list(dict.fromkeys(anchors))


def encode_queries(model, topics):

    queries = []

    for topic in topics:

        queries.append(topic["topic"])
        queries.extend(get_anchors(topic))

    queries = list(dict.fromkeys(queries))

    vectors = base.encode(model, queries)

    return dict(zip(queries, vectors))


# ==========================================
# 03. 누적 평가 연결
# ==========================================

def build_review_lookup(
    comparison,
    reviews,
    keys,
    ids,
    labels,
):

    key_map = {
        row["review_id"]: row
        for row in keys
    }

    if len(key_map) != len(keys):
        raise ValueError("정답키 중복")

    if set(key_map) != {
        row["review_id"] for row in reviews
    }:
        raise ValueError("평가 ID 불일치")

    label_map = dict(zip(ids, labels))

    topics = {
        row["topic_index"]: row
        for row in comparison["results"]
    }

    lookup = {}

    for row in reviews:

        relevance = analysis.validate_review(row)

        rid = row["review_id"]

        key = key_map[rid]

        index = key["topic_index"]
        cid = key["concept_id"]

        topic = topics[index]

        raw = (
            f"{comparison['content_id']}:"
            f"{comparison['pilot_run_id']}:"
            f"{index}:{cid}"
        )

        expected = hashlib.sha256(
            raw.encode("utf-8")
        ).hexdigest()[:24]

        if rid != expected:
            raise ValueError("review_id 불일치")

        if row["topic"] != topic["topic"]:
            raise ValueError("토픽 불일치")

        if row["context"] != (topic["context"] or ""):
            raise ValueError("Context 불일치")

        if row["candidate_label"] != label_map[cid]:
            raise ValueError("개념 라벨 불일치")

        pair = (index, cid)

        if pair in lookup:
            raise ValueError("토픽-개념 평가 중복")

        lookup[pair] = {
            **row,
            "relevance": relevance,
        }

    return lookup


# ==========================================
# 04. 코사인 재계산 및 검색 재현
# ==========================================

def calculate_scores(
    comparison,
    snapshot,
    ids,
    labels,
    vectors,
    queries,
    lookup,
):

    position = {
        cid: i for i, cid in enumerate(ids)
    }

    eligible_ids = set(snapshot["eligible_ids"])

    if len(eligible_ids) != comparison["eligible_count"]:
        raise ValueError("검색 대상 개수 불일치")

    if not eligible_ids.issubset(position):
        raise ValueError("검색 대상 벡터 누락")

    if eligible_ids & set(snapshot["work_concept_ids"]):
        raise ValueError("기존 작품 키워드 포함")

    eligible_mask = np.array([
        cid in eligible_ids for cid in ids
    ])

    eligible_indices = np.flatnonzero(
        eligible_mask
    )

    rows = []

    baseline_rows = []

    max_score_error = 0.0

    for topic in comparison["results"]:

        index = topic["topic_index"]

        a_scores = vectors @ queries[topic["topic"]]

        anchors = get_anchors(topic)

        b_scores = None

        matched_anchors = None

        if anchors:

            matrix = np.stack([
                queries[anchor]
                for anchor in anchors
            ])

            similarities = vectors @ matrix.T

            b_scores = similarities.max(axis=1)

            matched_anchors = similarities.argmax(
                axis=1
            )

        rank_maps = {}

        # 기존 BGE A/B Top 10 재현 확인.
        for method, scores in (
            ("BGE_A", a_scores),
            ("BGE_B", b_scores),
        ):

            old_hits = topic["methods"][method]

            if scores is None:

                if old_hits:
                    raise ValueError("Anchor 결과 불일치")

                rank_maps[method] = {}

                continue

            ordered = sorted(
                eligible_indices,
                key=lambda i: (
                    -float(scores[i]),
                    ids[i],
                ),
            )[:10]

            new_ids = [
                ids[i] for i in ordered
            ]

            old_ids = [
                hit["concept_id"]
                for hit in old_hits
            ]

            if new_ids != old_ids:
                raise ValueError(
                    f"검색 순위 재현 실패: "
                    f"{index}, {method}"
                )

            rank_maps[method] = {
                ids[i]: rank
                for rank, i in enumerate(
                    ordered, start=1
                )
            }

            for i, hit in zip(ordered, old_hits):

                error = abs(
                    float(scores[i])
                    - float(hit["similarity"])
                )

                max_score_error = max(
                    max_score_error, error
                )

                if error > 1e-4:
                    raise ValueError(
                        "기존 코사인 점수 재현 실패"
                    )

        # RRF 순위 재현 확인.
        rrf_k = comparison["rrf_k"]

        fused = {}

        for ranks in rank_maps.values():

            for cid, rank in ranks.items():

                fused[cid] = (
                    fused.get(cid, 0.0)
                    + 1.0 / (rrf_k + rank)
                )

        ordered_rrf = sorted(
            fused,
            key=lambda cid: (-fused[cid], cid),
        )[:10]

        old_rrf = topic["methods"]["BGE_RRF"]

        if ordered_rrf != [
            hit["concept_id"] for hit in old_rrf
        ]:
            raise ValueError("RRF 순위 재현 실패")

        baseline_ranks = {
            hit["concept_id"]: hit["rank"]
            for hit in old_rrf
        }

        for hit in old_rrf:

            cid = hit["concept_id"]

            if not np.isclose(
                fused[cid],
                hit["rrf_score"],
                rtol=1e-10,
                atol=1e-12,
            ):
                raise ValueError("RRF 점수 불일치")

        # 모든 누적 평가 후보의 A/B 점수 계산.
        for (topic_id, cid), review in lookup.items():

            if topic_id != index:
                continue

            i = position[cid]

            rank = baseline_ranks.get(cid)

            row = {
                "review_id": review["review_id"],
                "topic_index": index,
                "topic": topic["topic"],
                "concept_id": cid,
                "candidate_label": labels[i],
                "relevance": review["relevance"],
                "review_note": review["review_note"],
                "language": analysis.classify_language(
                    labels[i]
                ),
                "cosine_a": float(a_scores[i]),
                "cosine_b": (
                    float(b_scores[i])
                    if b_scores is not None
                    else None
                ),
                "matched_anchor": (
                    anchors[matched_anchors[i]]
                    if matched_anchors is not None
                    else None
                ),
                "eligible": cid in eligible_ids,
                "rrf_rank": rank,
                "rrf_score": fused.get(cid),
                "a_top10_rank": rank_maps[
                    "BGE_A"
                ].get(cid),
                "b_top10_rank": rank_maps[
                    "BGE_B"
                ].get(cid),
            }

            rows.append(row)

            if rank is not None:
                baseline_rows.append(row)

    expected_count = (
        len(comparison["results"]) * 10
    )

    if len(baseline_rows) != expected_count:
        raise ValueError("기준선 평가 누락")

    if len(rows) != len(lookup):
        raise ValueError("누적 평가 후보 누락")

    baseline_rows.sort(
        key=lambda row: (
            row["topic_index"],
            row["rrf_rank"],
        )
    )

    return rows, baseline_rows, max_score_error


# ==========================================
# 05. 관련성별 유사도 분포
# ==========================================

def describe_distribution(rows):

    output = {}

    for field in ("cosine_a", "cosine_b"):

        output[field] = {}

        for relevance in (0, 1, 2):

            values = np.array([
                row[field]
                for row in rows
                if row["relevance"] == relevance
                and row[field] is not None
            ])

            if not len(values):
                continue

            output[field][str(relevance)] = {
                "count": len(values),
                "min": float(values.min()),
                "p10": float(
                    np.quantile(values, 0.10)
                ),
                "p25": float(
                    np.quantile(values, 0.25)
                ),
                "median": float(
                    np.median(values)
                ),
                "mean": float(values.mean()),
                "p75": float(
                    np.quantile(values, 0.75)
                ),
                "p90": float(
                    np.quantile(values, 0.90)
                ),
                "max": float(values.max()),
            }

    return output


def build_score_bins(rows):

    output = []

    edges = [
        -1.0,
        *THRESHOLDS,
        1.000001,
    ]

    for field in ("cosine_a", "cosine_b"):

        for lo, hi in zip(edges, edges[1:]):

            selected = [
                row["relevance"]
                for row in rows
                if row[field] is not None
                and lo <= row[field] < hi
            ]

            output.append({
                "score_type": field,
                "lower": lo,
                "upper": hi,
                **analysis.precision_stats(selected),
            })

    return output


# ==========================================
# 06. 임계값 필터
# ==========================================

def passes(row, mode, ta, tb):

    a = row["cosine_a"] >= ta

    b = (
        row["cosine_b"] is not None
        and row["cosine_b"] >= tb
    )

    if mode == "NONE":
        return True

    if mode == "A":
        return a

    if mode == "B":
        return b

    if mode == "OR":
        return a or b

    if mode == "AND":
        return a and b

    raise ValueError(f"알 수 없는 정책: {mode}")


def safe_ratio(a, b):

    return a / b if b else None


def evaluate_policy(
    baseline,
    mode,
    ta,
    tb,
    top_k,
):

    # 기존 RRF 순위를 유지하며,
    # Top-K 안에서만 연결 후보를 필터링한다.
    source = [
        row for row in baseline
        if row["rrf_rank"] <= top_k
    ]

    selected = [
        row for row in source
        if passes(row, mode, ta, tb)
    ]

    counts = Counter(
        row["relevance"] for row in selected
    )

    full_counts = Counter(
        row["relevance"] for row in baseline
    )

    source_counts = Counter(
        row["relevance"] for row in source
    )

    topics = {
        row["topic_index"] for row in baseline
    }

    covered = {
        row["topic_index"] for row in selected
    }

    strict_covered = {
        row["topic_index"]
        for row in selected
        if row["relevance"] == 2
    }

    total = len(selected)

    return {
        "mode": mode,

        "threshold_a": (
            ta if mode in {"A", "OR", "AND"}
            else None
        ),

        "threshold_b": (
            tb if mode in {"B", "OR", "AND"}
            else None
        ),

        "top_k": top_k,

        "selected_count": total,

        "relevance_2": counts[2],
        "relevance_1": counts[1],
        "relevance_0": counts[0],

        "strict_precision": safe_ratio(
            counts[2], total
        ),

        "relaxed_precision": safe_ratio(
            counts[2] + counts[1], total
        ),

        # 모든 정책에서 동일한 Top10 기준.
        "strict_retention": safe_ratio(
            counts[2], full_counts[2]
        ),

        "relaxed_retention": safe_ratio(
            counts[2] + counts[1],
            full_counts[2] + full_counts[1],
        ),

        "noise_removal": (
            1 - counts[0] / full_counts[0]
            if full_counts[0]
            else None
        ),

        # 같은 Top-K 내부 필터 효과도 별도 계산.
        "within_k_strict_retention": safe_ratio(
            counts[2], source_counts[2]
        ),

        "within_k_noise_removal": (
            1 - counts[0] / source_counts[0]
            if source_counts[0]
            else None
        ),

        "topic_coverage": safe_ratio(
            len(covered), len(topics)
        ),

        "strict_topic_coverage": safe_ratio(
            len(strict_covered), len(topics)
        ),

        "empty_topics": len(topics - covered),

        "mean_links": safe_ratio(
            total, len(topics)
        ),
    }


# ==========================================
# 07. 임계값 조합 탐색
# ==========================================

def sweep_thresholds(baseline):

    rows = []

    for top_k in (3, 5, 10):

        rows.append(
            evaluate_policy(
                baseline, "NONE", 0, 0, top_k
            )
        )

        for threshold in THRESHOLDS:

            rows.append(
                evaluate_policy(
                    baseline, "A",
                    threshold, 0, top_k
                )
            )

            rows.append(
                evaluate_policy(
                    baseline, "B",
                    0, threshold, top_k
                )
            )

        for ta in THRESHOLDS:

            for tb in THRESHOLDS:

                for mode in ("OR", "AND"):

                    rows.append(
                        evaluate_policy(
                            baseline, mode,
                            ta, tb, top_k
                        )
                    )

    return rows


def select_policy_candidates(rows):

    # 임의의 단일 최적 임계값을 강제하지 않고
    # 유지율 요구 조건별 후보를 제공한다.
    output = {}

    for retention in (0.50, 0.70, 0.80, 0.90):

        candidates = [
            row for row in rows
            if row["selected_count"] > 0
            and row["strict_retention"] >= retention
            and row["topic_coverage"] >= 0.80
        ]

        ordered = sorted(
            candidates,
            key=lambda row: (
                -row["strict_precision"],
                -row["noise_removal"],
                -row["strict_retention"],
                -row["topic_coverage"],
                row["selected_count"],
            ),
        )

        output[str(retention)] = ordered[:10]

    return output


# ==========================================
# 08. Pareto frontier
# ==========================================

def pareto_frontier(rows):

    valid = [
        row for row in rows
        if row["selected_count"] > 0
    ]

    # 직접 관련 유지율, 노이즈 제거율,
    # 엄격 정밀도 및 토픽 커버리지의
    # 다목적 비교에서 지배되지 않는 정책.
    fields = (
        "strict_retention",
        "noise_removal",
        "strict_precision",
        "topic_coverage",
    )

    unique = {}

    for row in valid:

        point = tuple(
            row[field] for field in fields
        )

        unique.setdefault(point, row)

    points = list(unique)

    result = []

    for point in points:

        dominated = any(
            all(x >= y for x, y in zip(other, point))
            and any(
                x > y for x, y in zip(other, point)
            )
            for other in points
            if other != point
        )

        if not dominated:
            result.append(unique[point])

    return sorted(
        result,
        key=lambda row: (
            -row["strict_retention"],
            -row["strict_precision"],
        ),
    )


# ==========================================
# 09. 실행
# ==========================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--content-id",
        required=True,
        type=int,
    )

    parser.add_argument(
        "--analysis-dir",
        default=None,
    )

    args = parser.parse_args()

    folder = resolve_analysis(
        args.content_id,
        args.analysis_dir,
    )

    comparison, snapshot, reviews, keys = (
        load_sources(folder, args.content_id)
    )

    ids, labels, vectors, vector_hash = (
        load_vectors(comparison)
    )

    lookup = build_review_lookup(
        comparison,
        reviews,
        keys,
        ids,
        labels,
    )

    model, device = load_model()

    compatibility = (
        base.verify_embedding_compatibility(
            model, labels, vectors
        )
    )

    queries = encode_queries(
        model,
        comparison["results"],
    )

    rows, baseline, max_error = calculate_scores(
        comparison,
        snapshot,
        ids,
        labels,
        vectors,
        queries,
        lookup,
    )

    print("기존 BGE 검색 재현: PASS")
    print("최대 cosine 오차:", max_error)

    counts = Counter(
        row["relevance"] for row in baseline
    )

    expected = {
        2: 48,
        1: 50,
        0: 32,
    }

    if args.content_id == 42844:
        if dict(counts) != expected:
            raise ValueError("기준선 평가 결과 불일치")

    distributions = {
        "all_judged_pairs": describe_distribution(
            rows
        ),
        "bge_rrf_top10": describe_distribution(
            baseline
        ),
    }

    bins = build_score_bins(baseline)

    policies = sweep_thresholds(baseline)

    candidates = select_policy_candidates(policies)

    frontier = pareto_frontier(policies)

    run_id = datetime.now(
        timezone.utc
    ).strftime("%Y%m%dT%H%M%S%fZ")

    output = (
        OUTPUT_DIR
        / str(args.content_id)
        / comparison["pilot_run_id"]
        / run_id
    )

    output.mkdir(
        parents=True,
        exist_ok=False,
    )

    summary = {
        "content_id": args.content_id,

        "pilot_run_id": comparison["pilot_run_id"],

        "evaluation_version": (
            "topic-relevance-blind-v1"
        ),

        "evaluation_scope": (
            "single_work_development_only"
        ),

        "human_verified": False,

        "threshold_status": "PROVISIONAL",

        "model_id": MODEL_ID,

        "model_revision": MODEL_REVISION,

        "device": device,

        "vector_sha256": vector_hash,

        "compatibility": compatibility,

        "search_reproduction_verified": True,

        "max_cosine_reproduction_error": max_error,

        "total_judged_pairs": len(rows),

        "baseline_pairs": len(baseline),

        "baseline_counts": dict(counts),

        "threshold_grid": THRESHOLDS,

        "total_policies": len(policies),

        "distributions": distributions,

        "candidate_policies": candidates,

        "pareto_policy_count": len(frontier),

        "selection_constraints": {
            "minimum_topic_coverage": 0.80,
            "strict_retention_levels": [
                0.50, 0.70, 0.80, 0.90
            ],
        },

        "source_files": {
            "analysis_dir": str(folder),

            "reviews_sha256": analysis.file_sha256(
                folder / "cumulative_reviews.csv"
            ),

            "keys_sha256": analysis.file_sha256(
                folder / "cumulative_review_key.json"
            ),
        },

        "notes": [
            "임계값 개발용 단일 작품 평가",

            "445쌍 전체는 유사도 분포 분석에 활용",

            "운영 정책 비교는 BGE RRF Top10 기준",

            "Retention은 전체 사전 Recall이 아님",

            "기존 RRF 순서 유지, 후보 재충원 없음",

            "독립 다중 작품 평가 전 최종 임계값 미확정",
        ],
    }

    analysis.write_json(
        output / "summary.json",
        summary,
    )

    analysis.write_csv(
        output / "all_pair_scores.csv",
        rows,
        list(rows[0]),
    )

    analysis.write_csv(
        output / "baseline_scores.csv",
        baseline,
        list(baseline[0]),
    )

    analysis.write_csv(
        output / "similarity_bins.csv",
        bins,
        list(bins[0]),
    )

    analysis.write_csv(
        output / "threshold_grid.csv",
        policies,
        list(policies[0]),
    )

    analysis.write_csv(
        output / "pareto_frontier.csv",
        frontier,
        list(frontier[0]),
    )

    print("\n=== 관련성별 유사도 분포 ===")

    print(json.dumps(
        distributions,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n=== 임시 정책 후보 ===")

    for retention, items in candidates.items():

        print(f"\n최소 2점 유지율: {retention}")

        for item in items[:3]:

            print(
                item["mode"],
                "K=", item["top_k"],
                "A=", item["threshold_a"],
                "B=", item["threshold_b"],
                "P=", round(
                    item["strict_precision"], 4
                ),
                "유지율=", round(
                    item["strict_retention"], 4
                ),
                "노이즈 제거=", round(
                    item["noise_removal"], 4
                ),
                "채택=", item["selected_count"],
            )

    print("\n누적 평가:", len(rows))
    print("기준선 평가:", len(baseline))
    print("정책 비교 수:", len(policies))

    print("\n저장:", output)

    print("DB 변경 없음")
    print("LLM API 호출 없음")


if __name__ == "__main__":
    main()
