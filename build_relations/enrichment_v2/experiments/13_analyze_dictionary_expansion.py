
"""기존 사전 1-hop 확장 실험 최종 평가.

- BGE RRF / R2 / GENERAL 비교
- P@3, P@5, P@10, nDCG
- 관련 의미 그룹 수
- 확장 순이득 및 규칙별 분석
- 누적 평가 데이터 보존
- 평가 설정 동일성 검증
- DB 변경 및 API 호출 없음
"""

import argparse
import importlib
import json
import math

from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np


analysis = importlib.import_module(
    "build_relations.enrichment_v2.experiments."
    "11_analyze_full_search"
)

BASE_DIR = Path(
    "data/enrichment/enrichment_v2/"
    "experiments/dictionary_expansion"
)

METHODS = (
    "BGE_RRF",
    "BGE_RRF_R2",
    "BGE_RRF_GENERAL",
)

FIELDS = [
    "review_id",
    "topic",
    "context",
    "candidate_label",
    "relevance",
    "review_note",
]


# ==========================================
# 01. 실험 경로 확인
# ==========================================

def resolve_experiment(content_id, path):

    if path:
        return Path(path)

    files = sorted(
        (BASE_DIR / str(content_id)).glob(
            "*/*/comparison.json"
        )
    )

    if len(files) != 1:
        raise ValueError(
            f"확장 실험 {len(files)}개 발견. "
            "--experiment-dir 지정 필요"
        )

    return files[0].parent


def resolve_review(folder, path):

    if path:
        return Path(path)

    files = sorted(
        folder.glob(
            "llm_review/*/reviewed.csv"
        )
    )

    if len(files) != 1:
        raise ValueError(
            f"평가 결과 {len(files)}개 발견. "
            "--review-file 지정 필요"
        )

    return files[0]


# ==========================================
# 02. 평가 설정 검증
# ==========================================

def evaluation_settings(config):

    # 입력 데이터에 따라 달라지는 해시는
    # 평가 설정 비교에서 제외한다.
    return {
        key: value
        for key, value in config.items()
        if key not in {
            "input_hash",
            "config_hash",
        }
    }


def verify_evaluation_configs(
    comparison,
    review_path,
):

    analysis_dir = Path(
        comparison["source_files"]["analysis_dir"]
    )

    full_search_dir = analysis_dir.parents[1]

    full_comparison = analysis.read_json(
        full_search_dir / "comparison.json"
    )

    full_summary = analysis.read_json(
        analysis_dir / "summary.json"
    )

    old_review = Path(
        full_comparison["previous_review_file"]
    )

    full_review_files = sorted(
        full_search_dir.glob(
            "llm_review/*/reviewed.csv"
        )
    )

    # STEP 23에서 사용했던 신규 평가 파일을
    # 저장된 SHA-256으로 식별한다.
    full_review_files = [
        path
        for path in full_review_files
        if analysis.file_sha256(path)
        == full_summary["source_files"][
            "new_review_sha256"
        ]
    ]

    if len(full_review_files) != 1:
        raise ValueError(
            "STEP 23 평가 파일 식별 실패"
        )

    if analysis.file_sha256(old_review) != (
        full_comparison["previous_review_sha256"]
    ):
        raise ValueError(
            "최초 평가 파일 변경 발견"
        )

    paths = {
        "initial": old_review.parent / "config.json",

        "full_search": (
            full_review_files[0].parent
            / "config.json"
        ),

        "dictionary_expansion": (
            review_path.parent
            / "config.json"
        ),
    }

    configs = {
        name: analysis.read_json(path)
        for name, path in paths.items()
    }

    baseline = evaluation_settings(
        configs["initial"]
    )

    for name, config in configs.items():

        if evaluation_settings(config) != baseline:
            raise ValueError(
                f"평가 설정 불일치: {name}"
            )

    return {
        "verified": True,

        "comparison_policy": (
            "all_fields_except_input_hash_and_config_hash"
        ),

        "configs": {
            name: {
                "path": str(paths[name]),

                "config_hash": config.get(
                    "config_hash"
                ),

                "input_hash": config.get(
                    "input_hash"
                ),

                "file_sha256": analysis.file_sha256(
                    paths[name]
                ),
            }

            for name, config in configs.items()
        },

        "shared_settings": baseline,
    }


# ==========================================
# 03. 평가 결과 통합
# ==========================================

def merge_reviews(
    folder,
    review_path,
    comparison,
):

    analysis_dir = Path(
        comparison["source_files"]["analysis_dir"]
    )

    old_review_path = (
        analysis_dir / "cumulative_reviews.csv"
    )

    old_key_path = (
        analysis_dir / "cumulative_review_key.json"
    )

    expected = comparison["source_files"]

    if analysis.file_sha256(old_review_path) != (
        expected["cumulative_review_sha256"]
    ):
        raise ValueError(
            "기존 누적 평가 변경 발견"
        )

    if analysis.file_sha256(old_key_path) != (
        expected["cumulative_key_sha256"]
    ):
        raise ValueError(
            "기존 누적 정답키 변경 발견"
        )

    old_rows = analysis.read_csv(old_review_path)

    old_keys = analysis.read_json(old_key_path)

    all_rows = analysis.read_csv(
        folder / "all_reviews.csv"
    )

    blind_rows = analysis.read_csv(
        folder / "blind_review.csv"
    )

    new_rows = analysis.read_csv(review_path)

    current_keys = analysis.read_json(
        folder / "review_key.json"
    )

    old_map = {
        row["review_id"]: row
        for row in old_rows
    }

    blind_map = {
        row["review_id"]: row
        for row in blind_rows
    }

    new_map = {
        row["review_id"]: row
        for row in new_rows
    }

    key_map = {
        row["review_id"]: row
        for row in current_keys
    }

    if len(key_map) != len(current_keys):
        raise ValueError("현재 정답키 중복")

    if set(blind_map) != set(new_map):
        raise ValueError(
            "신규 평가 ID 누락 또는 불일치"
        )

    if set(key_map) != {
        row["review_id"] for row in all_rows
    }:
        raise ValueError(
            "현재 평가와 정답키 불일치"
        )

    pending_ids = {
        row["review_id"]
        for row in all_rows
        if not row["relevance"].strip()
    }

    if pending_ids != set(new_map):
        raise ValueError(
            "미평가 후보 집합 불일치"
        )

    if set(old_map) & set(new_map):
        raise ValueError(
            "기존/신규 평가 ID 중복"
        )

    if len(old_rows) != (
        comparison["previous_review_pool"]
    ):
        raise ValueError("누적 평가 개수 오류")

    if len(new_rows) != (
        comparison["pending_reviews"]
    ):
        raise ValueError("신규 평가 개수 오류")

    merged = []

    for row in all_rows:

        rid = row["review_id"]

        if rid in pending_ids:

            analysis.verify_identity(
                row,
                blind_map[rid],
            )

            result = new_map[rid]

            expected_source = "PENDING_V1"

        else:

            result = old_map[rid]

            expected_source = "REUSED_V1"

            if int(row["relevance"]) != int(
                result["relevance"]
            ):
                raise ValueError(
                    "재사용 평가 점수 변경 발견"
                )

        if key_map[rid]["evaluation_source"] != (
            expected_source
        ):
            raise ValueError(
                "평가 재사용 상태 불일치"
            )

        analysis.verify_identity(row, result)

        analysis.validate_review(result)

        merged.append({
            field: result[field]
            for field in FIELDS
        })

    cumulative = []

    for row in old_rows + new_rows:

        analysis.validate_review(row)

        cumulative.append({
            field: row[field]
            for field in FIELDS
        })

    cumulative_keys = {}

    for source in (old_keys, current_keys):

        if len({
            row["review_id"] for row in source
        }) != len(source):
            raise ValueError("정답키 중복")

        for row in source:

            rid = row["review_id"]

            item = {
                "review_id": rid,
                "topic_index": row["topic_index"],
                "concept_id": row["concept_id"],
            }

            if rid in cumulative_keys:

                if cumulative_keys[rid] != item:
                    raise ValueError(
                        "누적 정답키 충돌"
                    )

            cumulative_keys[rid] = item

    if set(cumulative_keys) != {
        row["review_id"]
        for row in cumulative
    }:
        raise ValueError(
            "누적 평가와 정답키 불일치"
        )

    return (
        merged,
        cumulative,
        list(cumulative_keys.values()),
        current_keys,
    )


# ==========================================
# 04. 검색 결과와 평가 연결
# ==========================================

def build_lookup(
    comparison,
    merged,
    keys,
):

    reviews = {
        row["review_id"]: row
        for row in merged
    }

    lookup = {}

    for key in keys:

        rid = key["review_id"]

        row = reviews[rid]

        pair = (
            key["topic_index"],
            key["concept_id"],
        )

        if pair in lookup:
            raise ValueError(
                "토픽-개념 평가 중복"
            )

        lookup[pair] = {
            **row,
            "relevance": int(row["relevance"]),

            "evaluation_source": (
                key["evaluation_source"]
            ),

            "methods": key["methods"],
        }

    found_pairs = set()

    final_k = comparison["final_k"]

    for topic in comparison["results"]:

        index = topic["topic_index"]

        for method in METHODS:

            hits = topic["methods"][method]

            if len(hits) != final_k:
                raise ValueError(
                    "최종 후보 수 불일치"
                )

            ids = [
                hit["concept_id"]
                for hit in hits
            ]

            if len(ids) != len(set(ids)):
                raise ValueError(
                    "검색 후보 중복"
                )

            for rank, hit in enumerate(
                hits,
                start=1,
            ):

                if hit["rank"] != rank:
                    raise ValueError(
                        "후보 순위 불일치"
                    )

                pair = (
                    index,
                    hit["concept_id"],
                )

                record = lookup[pair]

                if record["methods"].get(method) != hit:
                    raise ValueError(
                        "검색 결과와 정답키 불일치"
                    )

                if (
                    record["topic"] != topic["topic"]

                    or record["context"] != (
                        topic["context"] or ""
                    )

                    or record["candidate_label"] != (
                        hit["concept_label"]
                    )
                ):
                    raise ValueError(
                        "평가 입력 불일치"
                    )

                found_pairs.add(pair)

    if found_pairs != set(lookup):
        raise ValueError(
            "평가 후보 집합 불일치"
        )

    return lookup


# ==========================================
# 05. 의미 다양성
# ==========================================

def count_meaning_groups(
    groups,
    hits,
    index,
    lookup,
):

    expected_ids = {
        row["concept_id"]
        for row in hits
    }

    flattened = [
        cid
        for group in groups
        for cid in group
    ]

    if (
        set(flattened) != expected_ids

        or len(flattened) != len(expected_ids)
    ):
        raise ValueError(
            "의미 그룹 구성 오류"
        )

    strict_groups = 0
    relaxed_groups = 0

    for group in groups:

        if not group:
            raise ValueError("빈 의미 그룹")

        scores = [
            lookup[(index, cid)]["relevance"]
            for cid in group
        ]

        if max(scores) == 2:
            strict_groups += 1

        if max(scores) >= 1:
            relaxed_groups += 1

    return {
        "total_groups": len(groups),
        "strict_groups": strict_groups,
        "relaxed_groups": relaxed_groups,
    }


# ==========================================
# 06. 확장 순이득 계산
# ==========================================

def analyze_changes(
    baseline,
    hits,
    index,
    lookup,
):

    baseline_ids = {
        row["concept_id"]
        for row in baseline
    }

    current_ids = {
        row["concept_id"]
        for row in hits
    }

    added = current_ids - baseline_ids

    displaced = baseline_ids - current_ids

    added_scores = [
        lookup[(index, cid)]["relevance"]
        for cid in added
    ]

    displaced_scores = [
        lookup[(index, cid)]["relevance"]
        for cid in displaced
    ]

    return {
        "added_count": len(added),

        "displaced_count": len(displaced),

        "added_relevance_2": (
            added_scores.count(2)
        ),

        "added_relevance_1": (
            added_scores.count(1)
        ),

        "added_relevance_0": (
            added_scores.count(0)
        ),

        "displaced_relevance_2": (
            displaced_scores.count(2)
        ),

        "displaced_relevance_1": (
            displaced_scores.count(1)
        ),

        "displaced_relevance_0": (
            displaced_scores.count(0)
        ),

        "net_strict_gain": (
            added_scores.count(2)
            - displaced_scores.count(2)
        ),

        "net_relaxed_gain": (
            sum(s >= 1 for s in added_scores)
            - sum(s >= 1 for s in displaced_scores)
        ),
    }


# ==========================================
# 07. 전체 성능 평가
# ==========================================

def analyze_methods(
    comparison,
    lookup,
):

    summary = {}

    topic_rows = []

    for method in METHODS:

        scores_at_k = {
            3: [],
            5: [],
            10: [],
        }

        ndcg_values = []

        group_counts = Counter()

        changes = Counter()

        language_scores = defaultdict(list)

        for topic in comparison["results"]:

            index = topic["topic_index"]

            hits = topic["methods"][method]

            baseline = topic["methods"]["BGE_RRF"]

            scores = []

            for hit in hits:

                record = lookup[
                    (
                        index,
                        hit["concept_id"],
                    )
                ]

                relevance = record["relevance"]

                scores.append(relevance)

                language = analysis.classify_language(
                    hit["concept_label"]
                )

                language_scores[language].append(
                    relevance
                )

            for k in scores_at_k:

                scores_at_k[k].extend(
                    scores[:k]
                )

            # 모든 비교 방식에 동일한 ideal pool 적용.
            judged_pool = [
                row["relevance"]
                for (topic_id, _), row
                in lookup.items()
                if topic_id == index
            ]

            ndcg = analysis.ndcg_at_10(
                scores,
                judged_pool,
            )

            ndcg_values.append(ndcg)

            groups = count_meaning_groups(
                topic["changes"][method][
                    "meaning_groups"
                ],
                hits,
                index,
                lookup,
            )

            change = analyze_changes(
                baseline,
                hits,
                index,
                lookup,
            )

            group_counts.update(groups)

            changes.update(change)

            topic_rows.append({
                "topic_index": index,

                "topic": topic["topic"],

                "method": method,

                "strict_p3": (
                    scores[:3].count(2) / 3
                ),

                "strict_p5": (
                    scores[:5].count(2) / 5
                ),

                "strict_p10": (
                    scores.count(2) / 10
                ),

                "relaxed_p10": (
                    sum(s >= 1 for s in scores)
                    / 10
                ),

                "ndcg10_judged_pool": ndcg,

                **groups,

                **change,
            })

        summary[method] = {
            "p3": analysis.precision_stats(
                scores_at_k[3]
            ),

            "p5": analysis.precision_stats(
                scores_at_k[5]
            ),

            "p10": analysis.precision_stats(
                scores_at_k[10]
            ),

            "ndcg10_judged_pool": float(
                np.mean(ndcg_values)
            ),

            "meaning_groups": dict(group_counts),

            "changes": dict(changes),

            "language": {
                language: analysis.precision_stats(
                    scores
                )

                for language, scores
                in sorted(language_scores.items())
            },
        }

    baseline_count = summary["BGE_RRF"][
        "p10"
    ]["relevance_2"]

    for method in METHODS:

        current_count = summary[method][
            "p10"
        ]["relevance_2"]

        gain = summary[method][
            "changes"
        ]["net_strict_gain"]

        if current_count - baseline_count != gain:
            raise ValueError(
                f"확장 순이득 계산 오류: {method}"
            )

    return summary, topic_rows


# ==========================================
# 08. 확장 규칙별 분석
# ==========================================

def analyze_expansion_paths(
    comparison,
    lookup,
):

    rule_scores = defaultdict(list)

    rows = []

    for topic in comparison["results"]:

        index = topic["topic_index"]

        for method in METHODS[1:]:

            for hit in topic["methods"][method]:

                # 실제로 새로 들어온 후보만 분석한다.
                if hit["origin"] != "EXPANDED":
                    continue

                paths = hit["expansion_paths"]

                if not paths:
                    raise ValueError(
                        "확장 경로 누락"
                    )

                # 최종 점수에 기여한 최대 점수 경로.
                # 동점 경로는 복수 규칙을 보존한다.
                best_score = max(
                    path["expansion_score"]
                    for path in paths
                )

                if not math.isclose(
                    hit["score"],
                    best_score,
                ):
                    raise ValueError(
                        "확장 점수 불일치"
                    )

                best_paths = [
                    path
                    for path in paths
                    if math.isclose(
                        path["expansion_score"],
                        best_score,
                        rel_tol=1e-12,
                        abs_tol=1e-15,
                    )
                ]

                best_rules = sorted({
                    path["rule_id"]
                    for path in best_paths
                })

                # 규칙 동점 후보의 중복 집계를 방지.
                rule_group = "+".join(best_rules)

                record = lookup[
                    (
                        index,
                        hit["concept_id"],
                    )
                ]

                relevance = record["relevance"]

                rule_scores[
                    (method, rule_group)
                ].append(relevance)

                rows.append({
                    "topic_index": index,

                    "topic": topic["topic"],

                    "method": method,

                    "concept_id": hit["concept_id"],

                    "candidate_label": (
                        hit["concept_label"]
                    ),

                    "rank": hit["rank"],

                    "relevance": relevance,

                    "review_note": record["review_note"],

                    "best_rules": rule_group,

                    "best_parent_labels": " | ".join(
                        sorted({
                            path["parent_label"]
                            for path in best_paths
                        })
                    ),

                    "expansion_score": best_score,

                    "path_count": len(paths),
                })

    summary = defaultdict(dict)

    for (method, rule), scores in sorted(
        rule_scores.items()
    ):

        summary[method][rule] = (
            analysis.precision_stats(scores)
        )

    return dict(summary), rows


# ==========================================
# 09. 결과 출력
# ==========================================

def print_summary(methods):

    print("\n=== 최종 검색 성능 ===")

    print(
        f"{'METHOD':20s} "
        f"{'P@3':>8s} "
        f"{'P@5':>8s} "
        f"{'P@10':>8s} "
        f"{'RELAXED':>8s} "
        f"{'nDCG':>8s}"
    )

    for method, row in methods.items():

        print(
            f"{method:20s} "
            f"{row['p3']['strict_precision']:8.4f} "
            f"{row['p5']['strict_precision']:8.4f} "
            f"{row['p10']['strict_precision']:8.4f} "
            f"{row['p10']['relaxed_precision']:8.4f} "
            f"{row['ndcg10_judged_pool']:8.4f}"
        )

    print("\n=== 확장 순이득 ===")

    for method in METHODS[1:]:

        change = methods[method]["changes"]

        print(
            f"{method}: "
            f"신규 2점 {change['added_relevance_2']} / "
            f"제외 2점 {change['displaced_relevance_2']} / "
            f"순이득 {change['net_strict_gain']:+d}"
        )

    print("\n=== 의미 다양성 ===")

    for method, row in methods.items():

        groups = row["meaning_groups"]

        print(
            f"{method}: "
            f"전체 그룹 {groups['total_groups']} / "
            f"직접 관련 그룹 {groups['strict_groups']} / "
            f"간접 포함 그룹 {groups['relaxed_groups']}"
        )


# ==========================================
# 10. 실행
# ==========================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--content-id",
        type=int,
        required=True,
    )

    parser.add_argument(
        "--experiment-dir",
        default=None,
    )

    parser.add_argument(
        "--review-file",
        default=None,
    )

    args = parser.parse_args()

    folder = resolve_experiment(
        args.content_id,
        args.experiment_dir,
    )

    review_path = resolve_review(
        folder,
        args.review_file,
    )

    comparison_path = (
        folder / "comparison.json"
    )

    comparison = analysis.read_json(
        comparison_path
    )

    if comparison["content_id"] != args.content_id:
        raise ValueError("content_id 불일치")

    if comparison["final_k"] != 10:
        raise ValueError("Top-K 불일치")

    if comparison["evaluation_version"] != (
        "topic-relevance-blind-v1"
    ):
        raise ValueError("평가 버전 불일치")

    if analysis.file_sha256(
        folder / "relation_snapshot.csv"
    ) != comparison["relation_snapshot"][
        "relation_sha256"
    ]:
        raise ValueError(
            "사전 스냅샷 변경 발견"
        )

    # 최초 평가 / 전체 검색 / 사전 확장
    # 세 평가 설정의 동일성 확인.
    config_check = verify_evaluation_configs(
        comparison,
        review_path,
    )

    print("평가 설정 동일성: PASS")

    (
        merged,
        cumulative,
        cumulative_keys,
        current_keys,
    ) = merge_reviews(
        folder,
        review_path,
        comparison,
    )

    lookup = build_lookup(
        comparison,
        merged,
        current_keys,
    )

    methods, topic_rows = analyze_methods(
        comparison,
        lookup,
    )

    rule_summary, expansion_rows = (
        analyze_expansion_paths(
            comparison,
            lookup,
        )
    )

    # 이전 실험의 기준선 정밀도가 보존됐는지 확인.
    previous = comparison["methods"]["BGE_RRF"]

    baseline = methods["BGE_RRF"]

    if not math.isclose(
        baseline["p10"]["strict_precision"],
        previous["strict_p10"],
    ):
        raise ValueError(
            "기준선 P@10 불일치"
        )

    if not math.isclose(
        baseline["p10"]["relaxed_precision"],
        previous["relaxed_p10"],
    ):
        raise ValueError(
            "기준선 완화 P@10 불일치"
        )

    summary = {
        "content_id": args.content_id,

        "pilot_run_id": comparison["pilot_run_id"],

        "evaluation_version": (
            comparison["evaluation_version"]
        ),

        "human_verified": False,

        "evaluation_config_independently_verified": (
            config_check["verified"]
        ),

        "total_topics": len(
            comparison["results"]
        ),

        "current_review_count": len(merged),

        "cumulative_review_count": len(cumulative),

        "new_review_count": (
            comparison["pending_reviews"]
        ),

        "relation_snapshot": (
            comparison["relation_snapshot"]
        ),

        "policy": comparison["policy"],

        "methods": methods,

        "expansion_rule_metrics": rule_summary,

        "source_files": {
            "comparison_sha256": (
                analysis.file_sha256(
                    comparison_path
                )
            ),

            "review_key_sha256": (
                analysis.file_sha256(
                    folder / "review_key.json"
                )
            ),

            "new_review_sha256": (
                analysis.file_sha256(review_path)
            ),
        },

        "notes": [
            "단일 작품 GPT 자동 평가",

            "세 평가 실행의 저장된 설정 동일성 확인",

            "nDCG ideal pool은 현재 확장 실험에서 "
            "판정한 후보 집합 기준",

            "의미 그룹은 R1/R2/SAME 연결 요소를 "
            "활용한 근사 지표",

            "규칙별 평가는 최종 Top 10에 들어온 "
            "신규 확장 후보만 대상으로 함",

            "최대 기여 경로에서 동점인 규칙은 "
            "복합 규칙 그룹으로 별도 집계",

            "토픽-개념 평가 결과이며 "
            "작품 추천 품질을 직접 측정하지 않음",
        ],
    }

    execution_id = datetime.now(
        timezone.utc
    ).strftime("%Y%m%dT%H%M%S%fZ")

    output = (
        folder / "analysis" / execution_id
    )

    output.mkdir(
        parents=True,
        exist_ok=False,
    )

    analysis.write_json(
        output / "summary.json",
        summary,
    )

    analysis.write_json(
        output / "evaluation_config_check.json",
        config_check,
    )

    analysis.write_csv(
        output / "reviewed_all.csv",
        merged,
        FIELDS,
    )

    analysis.write_csv(
        output / "cumulative_reviews.csv",
        cumulative,
        FIELDS,
    )

    analysis.write_json(
        output / "cumulative_review_key.json",
        cumulative_keys,
    )

    analysis.write_csv(
        output / "topic_metrics.csv",
        topic_rows,
        list(topic_rows[0]),
    )

    if expansion_rows:

        analysis.write_csv(
            output / "expansion_metrics.csv",
            expansion_rows,
            list(expansion_rows[0]),
        )

    print_summary(methods)

    print("\n=== 규칙별 신규 후보 성능 ===")

    print(json.dumps(
        rule_summary,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n=== 평가 데이터 ===")
    print("현재 평가:", len(merged))
    print("누적 평가:", len(cumulative))

    print("\n저장:", output)

    print("DB 변경 없음")
    print("LLM API 호출 없음")


if __name__ == "__main__":
    main()
