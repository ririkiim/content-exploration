"""BGE RRF 기반 기존 사전 1-hop 확장 실험.

- 기존 BGE RRF 기준선 유지
- R2 / GENERAL 확장 비교
- 동일한 검색 가능 개념 집합 유지
- 누적 판정 재사용
- 신규 후보 블라인드 평가표 생성
- 사전 관계 스냅샷 및 해시 기록
- DB 변경 및 API 호출 없음
"""

import argparse
import csv
import hashlib
import importlib
import json
import math
import random
import shutil

from collections import defaultdict, Counter
from datetime import datetime, timezone
from pathlib import Path


analysis = importlib.import_module(
    "build_relations.enrichment_v2.experiments."
    "11_analyze_full_search"
)

BASE_DIR = Path(
    "data/enrichment/enrichment_v2/"
    "experiments/full_search"
)

OUTPUT_DIR = Path(
    "data/enrichment/enrichment_v2/"
    "experiments/dictionary_expansion"
)

RELATION_FILE = Path(
    "data/enrichment/enrichment_v2/"
    "dictionary_snapshots/"
    "concept_relation_v1_topic_general.csv"
)

FIELDS = [
    "review_id",
    "topic",
    "context",
    "candidate_label",
    "relevance",
    "review_note",
]

RULES = {
    "BGE_RRF_R2": {"R2"},
    "BGE_RRF_GENERAL": {
        "R1", "R2", "R3", "R4", "R5"
    },
}

TOP_K = 10
SEED_K = 5


# ==========================================
# 01. 입력 경로
# ==========================================

def resolve_analysis(content_id, path):

    if path:
        return Path(path)

    files = sorted(
        (BASE_DIR / str(content_id)).glob(
            "*/*/analysis/*/summary.json"
        )
    )

    if len(files) != 1:
        raise ValueError(
            f"분석 결과 {len(files)}개 발견. "
            "--analysis-dir 지정 필요"
        )

    return files[0].parent


# ==========================================
# 02. 관계 사전 로드
# ==========================================

def load_relations(path, eligible_ids):

    adjacency = defaultdict(list)
    labels = {}
    relation_counts = Counter()
    versions = Counter()

    total = 0
    eligible_count = 0

    with path.open(
        encoding="utf-8-sig",
        newline="",
    ) as f:

        reader = csv.DictReader(f)

        required = {
            "concept_a",
            "label_a",
            "concept_b",
            "label_b",
            "rule_id",
            "weight",
            "relation_type",
            "role_group",
            "usage_scope",
            "rule_version",
        }

        if not required.issubset(
            reader.fieldnames or []
        ):
            raise ValueError("관계 CSV 컬럼 오류")

        for row in reader:

            total += 1

            if (
                row["usage_scope"] != "GENERAL"
                or row["role_group"] != "TOPIC_TOPIC"
            ):
                raise ValueError(
                    "관계 스냅샷 범위 불일치"
                )

            a = row["concept_a"]
            b = row["concept_b"]
            rule = row["rule_id"]

            if rule not in RULES["BGE_RRF_GENERAL"]:
                raise ValueError("정의되지 않은 규칙")

            weight = float(row["weight"])

            if not math.isfinite(weight):
                raise ValueError("비정상 가중치")

            if not 0 < weight <= 1:
                raise ValueError("가중치 범위 오류")

            relation_counts[rule] += 1
            versions[row["rule_version"]] += 1

            for cid, label in (
                (a, row["label_a"]),
                (b, row["label_b"]),
            ):

                if cid in labels and labels[cid] != label:
                    raise ValueError("개념 라벨 충돌")

                labels[cid] = label

            # 기존 검색에서 제외했던 개념은
            # 관계 확장에서도 제외한다.
            if (
                a not in eligible_ids
                or b not in eligible_ids
                or a == b
            ):
                continue

            eligible_count += 1

            evidence = {
                "rule_id": rule,
                "weight": weight,
                "relation_type": row["relation_type"],
                "rule_version": row["rule_version"],
            }

            # 기존 관계를 탐색용 무방향 연결로 사용.
            adjacency[a].append({
                "target_id": b,
                **evidence,
            })

            adjacency[b].append({
                "target_id": a,
                **evidence,
            })

    stats = {
        "total_relation_rows": total,
        "eligible_relation_rows": eligible_count,
        "relation_counts": dict(relation_counts),
        "rule_versions": dict(versions),
        "relation_sha256": analysis.file_sha256(path),
    }

    return adjacency, labels, stats


# ==========================================
# 03. 누적 평가 데이터
# ==========================================

def load_review_pool(folder, comparison):

    rows = analysis.read_csv(
        folder / "cumulative_reviews.csv"
    )

    keys = analysis.read_json(
        folder / "cumulative_review_key.json"
    )

    key_map = {
        row["review_id"]: row
        for row in keys
    }

    if len(key_map) != len(keys):
        raise ValueError("누적 정답키 중복")

    if set(key_map) != {
        row["review_id"] for row in rows
    }:
        raise ValueError("누적 평가 ID 불일치")

    topics = {
        row["topic_index"]: row
        for row in comparison["results"]
    }

    pool = {}

    for row in rows:

        analysis.validate_review(row)

        rid = row["review_id"]
        key = key_map[rid]

        index = key["topic_index"]
        cid = key["concept_id"]

        expected = make_review_id(
            comparison, index, cid
        )

        if expected != rid:
            raise ValueError("평가 ID 규칙 불일치")

        topic = topics[index]

        if (
            row["topic"] != topic["topic"]
            or row["context"] != (
                topic["context"] or ""
            )
        ):
            raise ValueError("평가 토픽 불일치")

        pair = (index, cid)

        if pair in pool:
            raise ValueError("평가 쌍 중복")

        pool[pair] = row

    return pool


def make_review_id(comparison, index, cid):

    raw = (
        f"{comparison['content_id']}:"
        f"{comparison['pilot_run_id']}:"
        f"{index}:{cid}"
    )

    return hashlib.sha256(
        raw.encode("utf-8")
    ).hexdigest()[:24]


# ==========================================
# 04. 기준선
# ==========================================

def build_baseline(topic, eligible_ids, labels):

    hits = topic["methods"]["BGE_RRF"]

    if len(hits) != TOP_K:
        raise ValueError("기준선 Top-K 오류")

    output = []
    seen = set()

    for rank, hit in enumerate(hits, start=1):

        cid = hit["concept_id"]
        label = hit["concept_label"]
        score = float(hit["rrf_score"])

        if hit["rank"] != rank:
            raise ValueError("기준선 순위 오류")

        if cid in seen or cid not in eligible_ids:
            raise ValueError("기준선 개념 오류")

        if cid in labels and labels[cid] != label:
            raise ValueError("사전 라벨 변경 발견")

        if not math.isfinite(score) or score <= 0:
            raise ValueError("RRF 점수 오류")

        seen.add(cid)

        output.append({
            "rank": rank,
            "concept_id": cid,
            "concept_label": label,
            "score": score,
            "direct_score": score,
            "baseline_rank": rank,
            "origin": "DIRECT",
            "expansion_paths": [],
        })

    return output


# ==========================================
# 05. 1-hop 관계 확장
# ==========================================

def expand_topic(
    baseline,
    adjacency,
    labels,
    allowed_rules,
):

    candidates = {
        row["concept_id"]: {
            **row,
            "expansion_paths": [],
        }
        for row in baseline
    }

    # 확장된 후보를 다시 확장하지 않는다.
    seeds = baseline[:SEED_K]

    for parent in seeds:

        parent_id = parent["concept_id"]

        for edge in adjacency.get(parent_id, []):

            if edge["rule_id"] not in allowed_rules:
                continue

            target = edge["target_id"]

            score = (
                parent["score"]
                * edge["weight"]
            )

            path = {
                "parent_id": parent_id,
                "parent_label": parent["concept_label"],
                "parent_rank": parent["rank"],
                "parent_rrf_score": parent["score"],
                **edge,
                "expansion_score": score,
            }

            if target not in candidates:

                candidates[target] = {
                    "concept_id": target,
                    "concept_label": labels[target],
                    "score": score,
                    "direct_score": None,
                    "baseline_rank": None,
                    "origin": "EXPANDED",
                    "expansion_paths": [],
                }

            row = candidates[target]

            row["expansion_paths"].append(path)

            # 직접 검색 및 여러 확장 경로 중
            # 가장 높은 점수만 사용한다.
            row["score"] = max(
                row["score"],
                score,
            )

            if row["direct_score"] is not None:
                row["origin"] = "DIRECT_AND_EXPANDED"

    ordered = sorted(
        candidates.values(),
        key=lambda row: (
            -row["score"],
            row["concept_id"],
        ),
    )

    final = ordered[:TOP_K]

    for rank, row in enumerate(final, start=1):
        row["rank"] = rank

    return final, ordered


# ==========================================
# 06. 평가용 의미 그룹
# ==========================================

def build_groups(hits, adjacency):

    ids = {
        row["concept_id"] for row in hits
    }

    parent = {
        cid: cid for cid in ids
    }

    def find(x):

        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]

        return x

    def union(a, b):

        a = find(a)
        b = find(b)

        if a != b:
            parent[max(a, b)] = min(a, b)

    for cid in sorted(ids):

        for edge in adjacency.get(cid, []):

            other = edge["target_id"]

            if other not in ids:
                continue

            if (
                edge["rule_id"] in {"R1", "R2"}
                or edge["relation_type"].upper() == "SAME"
            ):
                union(cid, other)

    groups = defaultdict(list)

    for cid in sorted(ids):
        groups[find(cid)].append(cid)

    return list(groups.values())


# ==========================================
# 07. 검색 비교
# ==========================================

def compare(
    comparison,
    adjacency,
    labels,
    eligible_ids,
):

    results = []

    for topic in comparison["results"]:

        baseline = build_baseline(
            topic, eligible_ids, labels
        )

        methods = {
            "BGE_RRF": baseline
        }

        candidate_pools = {}

        for method, rules in RULES.items():

            final, pool = expand_topic(
                baseline,
                adjacency,
                labels,
                rules,
            )

            methods[method] = final
            candidate_pools[method] = pool

        baseline_ids = {
            row["concept_id"] for row in baseline
        }

        changes = {}

        for method, hits in methods.items():

            current_ids = {
                row["concept_id"] for row in hits
            }

            changes[method] = {
                "added_ids": sorted(
                    current_ids - baseline_ids
                ),
                "displaced_ids": sorted(
                    baseline_ids - current_ids
                ),
                "meaning_groups": build_groups(
                    hits, adjacency
                ),
            }

        results.append({
            "topic_index": topic["topic_index"],
            "topic": topic["topic"],
            "context": topic["context"],
            "anchors": topic["anchors"],
            "methods": methods,
            "changes": changes,
            "candidate_pools": candidate_pools,
        })

    return results


# ==========================================
# 08. 평가 재사용 및 신규 평가표
# ==========================================

def build_reviews(comparison, results, pool):

    all_rows = []
    pending = []
    keys = []

    for topic in results:

        index = topic["topic_index"]

        candidates = {}

        for method, hits in topic["methods"].items():

            for hit in hits:

                cid = hit["concept_id"]

                entry = candidates.setdefault(
                    cid,
                    {
                        "label": hit["concept_label"],
                        "methods": {},
                    },
                )

                if entry["label"] != hit["concept_label"]:
                    raise ValueError("후보 라벨 충돌")

                entry["methods"][method] = hit

        for cid, candidate in candidates.items():

            rid = make_review_id(
                comparison, index, cid
            )

            row = {
                "review_id": rid,
                "topic": topic["topic"],
                "context": topic["context"] or "",
                "candidate_label": candidate["label"],
                "relevance": "",
                "review_note": "",
            }

            existing = pool.get((index, cid))

            if existing is not None:

                analysis.verify_identity(
                    row, existing
                )

                row["relevance"] = existing["relevance"]
                row["review_note"] = existing["review_note"]

                source = "REUSED_V1"

            else:

                pending.append(dict(row))
                source = "PENDING_V1"

            all_rows.append(row)

            keys.append({
                "review_id": rid,
                "topic_index": index,
                "concept_id": cid,
                "evaluation_source": source,
                "methods": candidate["methods"],
            })

    if len({
        row["review_id"] for row in all_rows
    }) != len(all_rows):
        raise ValueError("평가 ID 중복")

    random.Random(42).shuffle(pending)

    return all_rows, pending, keys


# ==========================================
# 09. 평가 전 확장 현황
# ==========================================

def summarize(results, pool):

    output = {}

    for method in ("BGE_RRF", *RULES):

        counts = Counter()

        for topic in results:

            index = topic["topic_index"]

            hits = topic["methods"][method]
            change = topic["changes"][method]

            counts["total_hits"] += len(hits)

            counts["added_hits"] += len(
                change["added_ids"]
            )

            counts["displaced_hits"] += len(
                change["displaced_ids"]
            )

            counts["total_meaning_groups"] += len(
                change["meaning_groups"]
            )

            for hit in hits:

                cid = hit["concept_id"]
                existing = pool.get((index, cid))

                counts[hit["origin"]] += 1

                if existing is None:
                    counts["pending_hits"] += 1
                else:
                    counts["reviewed_hits"] += 1
                    counts[
                        f"relevance_{existing['relevance']}"
                    ] += 1

        total = counts["total_hits"]

        complete = counts["pending_hits"] == 0

        output[method] = {
            **dict(counts),
            "evaluation_complete": complete,
            "strict_p10": (
                counts["relevance_2"] / total
                if complete and total
                else None
            ),
            "relaxed_p10": (
                (
                    counts["relevance_2"]
                    + counts["relevance_1"]
                ) / total
                if complete and total
                else None
            ),
        }

    return output


# ==========================================
# 10. 실행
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

    parser.add_argument(
        "--relation-file",
        type=Path,
        default=RELATION_FILE,
    )

    args = parser.parse_args()

    folder = resolve_analysis(
        args.content_id,
        args.analysis_dir,
    )

    experiment_dir = folder.parents[1]

    comparison_path = (
        experiment_dir / "comparison.json"
    )

    comparison = analysis.read_json(
        comparison_path
    )

    previous_summary = analysis.read_json(
        folder / "summary.json"
    )

    if comparison["content_id"] != args.content_id:
        raise ValueError("content_id 불일치")

    if previous_summary["source_files"][
        "comparison_sha256"
    ] != analysis.file_sha256(comparison_path):
        raise ValueError("기준선 검색 파일 변경됨")

    if comparison["evaluation_version"] != (
        "topic-relevance-blind-v1"
    ):
        raise ValueError("평가 버전 불일치")

    snapshot_path = (
        experiment_dir / "eligible_snapshot.json"
    )

    snapshot = analysis.read_json(snapshot_path)

    eligible_ids = set(snapshot["eligible_ids"])

    if len(eligible_ids) != comparison["eligible_count"]:
        raise ValueError("검색 대상 개수 불일치")

    if len(eligible_ids) != len(snapshot["eligible_ids"]):
        raise ValueError("검색 대상 ID 중복")

    if eligible_ids & set(snapshot["work_concept_ids"]):
        raise ValueError("기존 작품 개념 포함 오류")

    adjacency, labels, relation_stats = load_relations(
        args.relation_file,
        eligible_ids,
    )

    pool = load_review_pool(folder, comparison)

    results = compare(
        comparison,
        adjacency,
        labels,
        eligible_ids,
    )

    all_rows, pending, keys = build_reviews(
        comparison,
        results,
        pool,
    )

    methods = summarize(results, pool)

    baseline = methods["BGE_RRF"]

    if not baseline["evaluation_complete"]:
        raise ValueError("기준선 미평가 후보 존재")

    expected = previous_summary["methods"][
        "BGE_RRF"
    ]["p10"]["strict_precision"]

    if not math.isclose(
        baseline["strict_p10"], expected
    ):
        raise ValueError("기준선 정밀도 불일치")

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

    # 실제 사용한 관계 스냅샷 보존
    copied = output / "relation_snapshot.csv"

    shutil.copyfile(
        args.relation_file,
        copied,
    )

    if analysis.file_sha256(copied) != (
        relation_stats["relation_sha256"]
    ):
        raise ValueError("관계 스냅샷 변경 발견")

    summary = {
        "content_id": args.content_id,
        "pilot_run_id": comparison["pilot_run_id"],
        "evaluation_version": "topic-relevance-blind-v1",
        "human_verified": False,
        "total_topics": len(results),
        "seed_k": SEED_K,
        "final_k": TOP_K,
        "expansion_depth": 1,
        "eligible_count": len(eligible_ids),
        "relation_snapshot": relation_stats,
        "previous_review_pool": len(pool),
        "current_review_pool": len(all_rows),
        "reused_reviews": len(all_rows) - len(pending),
        "pending_reviews": len(pending),
        "methods": methods,
        "source_files": {
            "analysis_dir": str(folder),
            "comparison_sha256": analysis.file_sha256(
                comparison_path
            ),
            "eligible_snapshot_sha256": (
                analysis.file_sha256(snapshot_path)
            ),
            "cumulative_review_sha256": (
                analysis.file_sha256(
                    folder / "cumulative_reviews.csv"
                )
            ),
            "cumulative_key_sha256": (
                analysis.file_sha256(
                    folder / "cumulative_review_key.json"
                )
            ),
        },
    }

    analysis.write_json(
        output / "comparison.json",
        {
            "policy": {
                "seed_k": SEED_K,
                "final_k": TOP_K,
                "depth": 1,
                "direction": "UNDIRECTED",
                "score": "parent_rrf_score * weight",
                "aggregation": "MAX",
                "scope": "GENERAL_TOPIC_TOPIC",
                "rules": {
                    method: sorted(rules)
                    for method, rules in RULES.items()
                },
                "meaning_group_rules": [
                    "R1", "R2", "SAME"
                ],
                "meaning_group_policy": (
                    "induced_connected_components"
                ),
            },
            **summary,
            "results": results,
        },
    )

    analysis.write_json(
        output / "summary.json",
        summary,
    )

    analysis.write_json(
        output / "review_key.json",
        keys,
    )

    analysis.write_csv(
        output / "all_reviews.csv",
        all_rows,
        FIELDS,
    )

    analysis.write_csv(
        output / "blind_review.csv",
        pending,
        FIELDS,
    )

    print("\n=== 사전 확장 실험 ===")

    print(json.dumps(
        summary,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n저장:", output)
    print("DB 변경 없음")
    print("LLM API 호출 없음")


if __name__ == "__main__":
    main()