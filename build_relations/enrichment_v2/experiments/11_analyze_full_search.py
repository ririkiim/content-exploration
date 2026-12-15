"""전체 사전 검색 최종 평가 및 누적 판정 데이터 구축.

- 기존 평가 285쌍 + 신규 평가 128쌍
- 현재 실험 353쌍 최종 집계
- 누적 평가 데이터 413쌍 보존
- 모델별, 방식별, 언어별 정밀도
- 신규 발견 후보 및 Anchor 기여도 분석
- DB 변경 및 LLM API 호출 없음
"""

import argparse
import csv
import hashlib
import json

from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import numpy as np


BASE_DIR = Path(
    "data/enrichment/enrichment_v2/"
    "experiments/full_search"
)

METHODS = (
    "JINA_A",
    "JINA_B",
    "JINA_RRF",
    "BGE_A",
    "BGE_B",
    "BGE_RRF",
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
# 01. 파일 처리
# ==========================================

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
        ),
        encoding="utf-8",
    )


def read_csv(path):

    with path.open(
        encoding="utf-8-sig",
        newline="",
    ) as f:

        rows = list(csv.DictReader(f))

    ids = [
        row["review_id"]
        for row in rows
    ]

    if len(ids) != len(set(ids)):

        raise ValueError(
            f"중복 review_id: {path}"
        )

    return rows


def write_csv(path, rows, fields=FIELDS):

    with path.open(
        "w",
        encoding="utf-8-sig",
        newline="",
    ) as f:

        writer = csv.DictWriter(
            f,
            fieldnames=fields,
        )

        writer.writeheader()
        writer.writerows(rows)


def file_sha256(path):

    h = hashlib.sha256()

    with path.open("rb") as f:

        for chunk in iter(
            lambda: f.read(1024 * 1024),
            b"",
        ):

            h.update(chunk)

    return h.hexdigest()


# ==========================================
# 02. 실험 경로 확인
# ==========================================

def resolve_folder(content_id, folder):

    if folder:

        return Path(folder)

    candidates = sorted(
        (BASE_DIR / str(content_id)).glob(
            "*/*/comparison.json"
        )
    )

    if len(candidates) != 1:

        raise ValueError(
            f"검색 실험 {len(candidates)}개 발견. "
            "--experiment-dir 지정 필요"
        )

    return candidates[0].parent


def resolve_review(folder, review_file):

    if review_file:

        return Path(review_file)

    candidates = sorted(
        folder.glob(
            "llm_review/*/reviewed.csv"
        )
    )

    if len(candidates) != 1:

        raise ValueError(
            f"신규 평가 파일 {len(candidates)}개 발견. "
            "--review-file 지정 필요"
        )

    return candidates[0]


# ==========================================
# 03. 평가 데이터 검증
# ==========================================

def validate_review(row):

    relevance = int(row["relevance"])

    if relevance not in (0, 1, 2):

        raise ValueError(
            f"잘못된 relevance: {relevance}"
        )

    if not row["review_note"].strip():

        raise ValueError(
            f"평가 근거 없음: {row['review_id']}"
        )

    return relevance


def verify_identity(a, b):

    for field in (
        "review_id",
        "topic",
        "context",
        "candidate_label",
    ):

        if a[field] != b[field]:

            raise ValueError(
                f"평가 데이터 불일치: {field}, "
                f"{a['review_id']}"
            )


# ==========================================
# 04. 기존 + 신규 평가 통합
# ==========================================

def merge_reviews(
    folder,
    review_path,
    comparison,
):

    all_rows = read_csv(
        folder / "all_reviews.csv"
    )

    blind_rows = read_csv(
        folder / "blind_review.csv"
    )

    new_rows = read_csv(review_path)

    blind_map = {
        row["review_id"]: row
        for row in blind_rows
    }

    new_map = {
        row["review_id"]: row
        for row in new_rows
    }

    if set(blind_map) != set(new_map):

        raise ValueError(
            "신규 평가 결과 ID 불일치"
        )

    pending_ids = {
        row["review_id"]
        for row in all_rows
        if not row["relevance"].strip()
    }

    if pending_ids != set(blind_map):

        raise ValueError(
            "미평가 후보와 blind_review 불일치"
        )

    old_path = Path(
        comparison["previous_review_file"]
    )

    if file_sha256(old_path) != (
        comparison["previous_review_sha256"]
    ):

        raise ValueError(
            "기존 평가 파일 변경됨"
        )

    old_rows = read_csv(old_path)

    old_map = {
        row["review_id"]: row
        for row in old_rows
    }

    merged = []

    reused_count = 0

    for row in all_rows:

        rid = row["review_id"]

        if rid in pending_ids:

            verify_identity(
                row,
                blind_map[rid],
            )

            result = new_map[rid]

            verify_identity(
                row,
                result,
            )

        else:

            result = old_map[rid]

            verify_identity(
                row,
                result,
            )

            if int(row["relevance"]) != int(
                result["relevance"]
            ):

                raise ValueError(
                    "재사용 평가 점수 변경됨"
                )

            reused_count += 1

        validate_review(result)

        merged.append({
            field: result[field]
            for field in FIELDS
        })

    # 현재 검색에 포함되지 않은
    # 과거 평가도 누적 데이터에 보존

    cumulative = {}

    for row in old_rows + new_rows:

        validate_review(row)

        rid = row["review_id"]

        if rid in cumulative:

            raise ValueError(
                f"신규/기존 판정 ID 중복: {rid}"
            )

        cumulative[rid] = {
            field: row[field]
            for field in FIELDS
        }

    print("\n=== 평가 통합 ===")
    print("기존 평가:", len(old_rows))
    print("신규 평가:", len(new_rows))
    print("현재 실험:", len(merged))
    print("현재 재사용:", reused_count)
    print("누적 평가:", len(cumulative))

    return (
        merged,
        list(cumulative.values()),
        old_path,
        reused_count,
    )


# ==========================================
# 05. 누적 평가 정답키
# ==========================================

def build_cumulative_keys(
    old_path,
    current_keys,
    cumulative,
):

    old_keys = read_json(
        old_path.parents[2]
        / "review_key.json"
    )

    if len({
        row["review_id"]
        for row in old_keys
    }) != len(old_keys):

        raise ValueError(
            "기존 정답키 중복"
        )

    keys = {}

    for source in (
        old_keys,
        current_keys,
    ):

        for row in source:

            rid = row["review_id"]

            identity = {
                "review_id": rid,
                "topic_index": (
                    row["topic_index"]
                ),
                "concept_id": (
                    row["concept_id"]
                ),
            }

            if rid in keys:

                if keys[rid] != identity:

                    raise ValueError(
                        "누적 평가 정답키 충돌"
                    )

            keys[rid] = identity

    expected = {
        row["review_id"]
        for row in cumulative
    }

    if expected != set(keys):

        raise ValueError(
            "누적 평가 ID 불일치"
        )

    return list(keys.values())


# ==========================================
# 06. 평가 지표
# ==========================================

def classify_language(label):

    hangul = any(
        "\uac00" <= c <= "\ud7a3"
        for c in label
    )

    latin = any(
        "a" <= c.lower() <= "z"
        for c in label
    )

    if hangul and latin:
        return "MIXED"

    if hangul:
        return "KO"

    if latin:
        return "LATIN"

    return "OTHER"


def precision_stats(scores):

    counts = Counter(scores)

    total = len(scores)

    return {

        "count": total,

        "relevance_2": counts[2],

        "relevance_1": counts[1],

        "relevance_0": counts[0],

        "strict_precision": (
            counts[2] / total
            if total else None
        ),

        "relaxed_precision": (
            (counts[2] + counts[1])
            / total
            if total else None
        ),
    }


def dcg(scores):

    return float(sum(

        score / np.log2(rank + 1)

        for rank, score in enumerate(
            scores,
            start=1,
        )
    ))


def ndcg_at_10(scores, judged_pool):

    ideal = sorted(
        judged_pool,
        reverse=True,
    )[:10]

    denominator = dcg(ideal)

    if denominator == 0:

        return 0.0

    return dcg(scores[:10]) / denominator


# ==========================================
# 07. 검색 결과와 평가 연결
# ==========================================

def build_score_lookup(
    comparison,
    keys,
    merged,
):

    lookup = {}

    key_map = {
        row["review_id"]: row
        for row in keys
    }

    review_map = {
        row["review_id"]: row
        for row in merged
    }

    if len(key_map) != len(keys):

        raise ValueError("정답키 중복")

    if set(key_map) != set(review_map):

        raise ValueError(
            "평가 파일과 정답키 불일치"
        )

    for rid, key in key_map.items():

        row = review_map[rid]

        raw_key = (
            f"{comparison['content_id']}:"
            f"{comparison['pilot_run_id']}:"
            f"{key['topic_index']}:"
            f"{key['concept_id']}"
        )

        expected_id = hashlib.sha256(
            raw_key.encode("utf-8")
        ).hexdigest()[:24]

        if expected_id != rid:

            raise ValueError(
                "review_id 생성 규칙 불일치"
            )

        pair = (
            key["topic_index"],
            key["concept_id"],
        )

        if pair in lookup:

            raise ValueError(
                "토픽-개념 평가 중복"
            )

        lookup[pair] = {

            "relevance": int(
                row["relevance"]
            ),

            "review_id": rid,

            "candidate_label": (
                row["candidate_label"]
            ),

            "topic": row["topic"],

            "context": row["context"],

            "evaluation_source": (
                key["evaluation_source"]
            ),

            "methods": key["methods"],
        }

    seen_pairs = set()

    for topic in comparison["results"]:

        index = topic["topic_index"]

        for method in METHODS:

            hits = topic["methods"][method]

            if len(hits) != 10:

                raise ValueError(
                    "Top 10 개수 불일치"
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
                        "검색 순위 불일치"
                    )

                pair = (
                    index,
                    hit["concept_id"],
                )

                record = lookup[pair]

                if record["methods"].get(
                    method
                ) != hit:

                    raise ValueError(
                        "검색 결과와 정답키 불일치"
                    )

                if (
                    record["candidate_label"]
                    != hit["concept_label"]

                    or record["topic"]
                    != topic["topic"]

                    or record["context"]
                    != (topic["context"] or "")
                ):

                    raise ValueError(
                        "검색 결과와 평가 입력 불일치"
                    )

                seen_pairs.add(pair)

    if seen_pairs != set(lookup):

        raise ValueError(
            "검색 결과와 평가 후보 집합 불일치"
        )

    return lookup


# ==========================================
# 08. 모델별 검색 성능 분석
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

        language_scores = {}

        ndcg_values = []

        pool_new_scores = []

        for topic in comparison["results"]:

            index = topic["topic_index"]

            hits = topic["methods"][method]

            scores = []

            for hit in hits:

                pair = (
                    index,
                    hit["concept_id"],
                )

                record = lookup[pair]

                relevance = record["relevance"]

                scores.append(relevance)

                language = classify_language(
                    hit["concept_label"]
                )

                language_scores.setdefault(
                    language, []
                ).append(relevance)

                if record["evaluation_source"] == (
                    "PENDING_V1"
                ):

                    pool_new_scores.append(
                        relevance
                    )

            for k in scores_at_k:

                scores_at_k[k].extend(
                    scores[:k]
                )

            judged_pool = [

                row["relevance"]

                for (topic_id, _), row
                in lookup.items()

                if topic_id == index
            ]

            ndcg = ndcg_at_10(
                scores,
                judged_pool,
            )

            ndcg_values.append(ndcg)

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

                "relevance_2": scores.count(2),

                "relevance_1": scores.count(1),

                "relevance_0": scores.count(0),

                "ndcg10_judged_pool": ndcg,
            })

        summary[method] = {

            "p3": precision_stats(
                scores_at_k[3]
            ),

            "p5": precision_stats(
                scores_at_k[5]
            ),

            "p10": precision_stats(
                scores_at_k[10]
            ),

            "ndcg10_judged_pool": float(
                np.mean(ndcg_values)
            ),

            "language": {

                language: precision_stats(scores)

                for language, scores
                in language_scores.items()
            },

            "pool_new": precision_stats(
                pool_new_scores
            ),
        }

    return summary, topic_rows


# ==========================================
# 09. 모델 및 Anchor 신규 발견 효과
# ==========================================

def collect_exclusive(
    comparison,
    lookup,
    target_method,
    reference_method,
):

    scores = []

    for topic in comparison["results"]:

        index = topic["topic_index"]

        target = {

            row["concept_id"]

            for row in topic["methods"][
                target_method
            ]
        }

        reference = {

            row["concept_id"]

            for row in topic["methods"][
                reference_method
            ]
        }

        for cid in target - reference:

            scores.append(
                lookup[
                    (index, cid)
                ]["relevance"]
            )

    return precision_stats(scores)


def analyze_novelty(
    comparison,
    lookup,
):

    output = {}

    for method in ("A", "B", "RRF"):

        output[method] = {

            "bge_only": collect_exclusive(
                comparison,
                lookup,
                f"BGE_{method}",
                f"JINA_{method}",
            ),

            "jina_only": collect_exclusive(
                comparison,
                lookup,
                f"JINA_{method}",
                f"BGE_{method}",
            ),
        }

    output["anchor"] = {

        "bge_b_only_vs_a": collect_exclusive(
            comparison,
            lookup,
            "BGE_B",
            "BGE_A",
        ),

        "bge_rrf_added_vs_a": collect_exclusive(
            comparison,
            lookup,
            "BGE_RRF",
            "BGE_A",
        ),

        "bge_a_displaced_by_rrf": collect_exclusive(
            comparison,
            lookup,
            "BGE_A",
            "BGE_RRF",
        ),
    }

    output["anchor"]["net_strict_gain"] = (

        output["anchor"][
            "bge_rrf_added_vs_a"
        ]["relevance_2"]

        - output["anchor"][
            "bge_a_displaced_by_rrf"
        ]["relevance_2"]
    )

    return output


# ==========================================
# 10. 후보별 분석 파일
# ==========================================

def build_candidate_rows(lookup):

    rows = []

    for (index, cid), record in lookup.items():

        for method, hit in (
            record["methods"].items()
        ):

            source_hits = hit.get(
                "source_hits", {}
            )

            row = {

                "topic_index": index,

                "topic": record["topic"],

                "concept_id": cid,

                "candidate_label": (
                    record["candidate_label"]
                ),

                "method": method,

                "rank": hit["rank"],

                "similarity": hit.get(
                    "similarity"
                ),

                "rrf_score": hit.get(
                    "rrf_score"
                ),

                "direct_similarity": (
                    source_hits.get(
                        "A", {}
                    ).get("similarity")
                ),

                "anchor_similarity": (
                    source_hits.get(
                        "B", {}
                    ).get("similarity")
                ),

                "language": classify_language(
                    record["candidate_label"]
                ),

                "relevance": (
                    record["relevance"]
                ),

                "evaluation_source": (
                    record["evaluation_source"]
                ),
            }

            rows.append(row)

    return rows


# ==========================================
# 11. 실행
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

    folder = resolve_folder(
        args.content_id,
        args.experiment_dir,
    )

    review_path = resolve_review(
        folder,
        args.review_file,
    )

    comparison = read_json(
        folder / "comparison.json"
    )

    if comparison["content_id"] != (
        args.content_id
    ):

        raise ValueError(
            "content_id 불일치"
        )

    if comparison["evaluation_version"] != (
        "topic-relevance-blind-v1"
    ):

        raise ValueError(
            "평가 프롬프트 버전 불일치"
        )

    keys = read_json(
        folder / "review_key.json"
    )

    (
        merged,
        cumulative,
        old_path,
        reused_count,
    ) = merge_reviews(
        folder,
        review_path,
        comparison,
    )

    cumulative_keys = build_cumulative_keys(
        old_path,
        keys,
        cumulative,
    )

    lookup = build_score_lookup(
        comparison,
        keys,
        merged,
    )

    methods, topic_rows = analyze_methods(
        comparison,
        lookup,
    )

    novelty = analyze_novelty(
        comparison,
        lookup,
    )

    candidate_rows = build_candidate_rows(
        lookup
    )

    summary = {

        "content_id": args.content_id,

        "pilot_run_id": (
            comparison["pilot_run_id"]
        ),

        "evaluation_version": (
            "topic-relevance-blind-v1"
        ),

        "human_verified": False,

        "evaluation_config_independently_verified": (
            False
        ),

        "historical_eligible_ids_verified": (
            comparison.get(
                "historical_eligible_ids_verified",
                False,
            )
        ),

        "total_topics": len(
            comparison["results"]
        ),

        "current_review_count": len(merged),

        "cumulative_review_count": (
            len(cumulative)
        ),

        "reused_review_count": reused_count,

        "new_review_count": (
            len(merged) - reused_count
        ),

        "methods": methods,

        "novelty": novelty,

        "source_files": {

            "comparison_sha256": file_sha256(
                folder / "comparison.json"
            ),

            "review_key_sha256": file_sha256(
                folder / "review_key.json"
            ),

            "old_review_sha256": (
                file_sha256(old_path)
            ),

            "new_review_sha256": (
                file_sha256(review_path)
            ),
        },

        "notes": [

            "단일 작품 GPT 자동 평가",

            "nDCG의 ideal ranking은 "
            "현재 판정된 후보 집합을 기준으로 함",

            "언어 분류는 문자 기반 근사치",

            "RRF 유사도는 순위 결합 점수이며 "
            "의미적 관련성 확률이 아님",

            "원본 평가 실행 설정 동일성은 "
            "별도 확인 필요",
        ],
    }

    execution_id = datetime.now(
        timezone.utc
    ).strftime("%Y%m%dT%H%M%S%fZ")

    output = (
        folder
        / "analysis"
        / execution_id
    )

    output.mkdir(
        parents=True,
        exist_ok=False,
    )

    write_json(
        output / "summary.json",
        summary,
    )

    write_csv(
        output / "reviewed_all.csv",
        merged,
    )

    write_csv(
        output / "cumulative_reviews.csv",
        cumulative,
    )

    write_json(
        output / "cumulative_review_key.json",
        cumulative_keys,
    )

    write_csv(
        output / "topic_metrics.csv",
        topic_rows,
        list(topic_rows[0]),
    )

    write_csv(
        output / "candidate_metrics.csv",
        candidate_rows,
        list(candidate_rows[0]),
    )

    print("\n=== 최종 검색 성능 ===")

    print(
        f"{'METHOD':15s} "
        f"{'P@3':>8s} "
        f"{'P@5':>8s} "
        f"{'P@10':>8s} "
        f"{'RELAXED':>8s} "
        f"{'nDCG':>8s}"
    )

    for method, row in methods.items():

        print(
            f"{method:15s} "

            f"{row['p3']['strict_precision']:8.4f} "

            f"{row['p5']['strict_precision']:8.4f} "

            f"{row['p10']['strict_precision']:8.4f} "

            f"{row['p10']['relaxed_precision']:8.4f} "

            f"{row['ndcg10_judged_pool']:8.4f}"
        )

    print("\n=== 신규 발견 효과 ===")

    print(json.dumps(
        novelty,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n저장:", output)

    print("DB 변경 없음")
    print("LLM API 호출 없음")


if __name__ == "__main__":
    main()