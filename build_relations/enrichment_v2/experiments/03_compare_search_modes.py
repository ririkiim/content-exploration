"""토픽 사전 검색 방식 3종 비교.

A  : 토픽 이름
A2 : 토픽 이름 + context
B  : 자유 생성 Anchor

기존 Jina 사전 벡터 재사용.
외부 사전 검색 및 source keyword recall 측정.
DB 변경 없음.
LLM API 호출 없음.
"""

import argparse
import csv
import hashlib
import importlib
import json
import random

from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import numpy as np


# 기존 실험의 검증된 함수 재사용
# 02번 파일에는 main guard가 있으므로
# import만으로 전체 실험이 실행되지 않는다.

base = importlib.import_module(
    "build_relations.enrichment_v2.experiments."
    "02_compare_anchor_search"
)


OUTPUT_DIR = Path(
    "data/enrichment/enrichment_v2/"
    "experiments/search_modes"
)

METHODS = ("A", "A2", "B")
SEED = 42


# ==========================================
# 1. 평가 정책 사전 정의
# ==========================================

EVALUATION_POLICY = {
    "version": "search-modes-eval-v1",

    "relevance": {
        "2": "핵심 의미와 직접 관련되고 탐색 가치가 높음",
        "1": "간접적으로 관련되거나 범위가 넓음",
        "0": "관련 없거나 의미가 잘못 연결됨",
    },

    "strict_precision": "relevance == 2",
    "relaxed_precision": "relevance >= 1",

    "anchor_retention": {
        "min_mean_novel_strict_hits": 1.0,
        "precision_not_below_best_direct": True,
        "novel_against": ["A", "A2"],
        "final_decision_on_multi_work_pilot": True,
    },

    "source_keyword_recall": (
        "LLM 선택 키워드와 임베딩 검색의 "
        "일치 정도를 보는 보조 지표"
    ),

    "similarity_threshold": None,

    "context_preprocessing": "none",

    "notes": [
        "유사도는 관계 확정 점수가 아니다.",
        "A, A2, B의 유사도를 직접 비교하지 않는다.",
        "방식별 임계값은 추후 평가 결과로 보정한다.",
        "한 작품의 결과로 최종 정책을 결정하지 않는다.",
    ],
}


# ==========================================
# 2. 토픽 + context 검색어
# ==========================================

def make_context_query(topic):

    name = topic["original_name"]

    context = (
        topic.get("context_text") or ""
    ).strip()

    if not context:
        return name

    return f"{name}\n{context}"


# ==========================================
# 3. 전체 검색어 수집
# ==========================================

def collect_queries(topics):

    queries = []

    for topic in topics:

        queries.append(
            topic["original_name"]
        )

        queries.append(
            make_context_query(topic)
        )

        queries.extend([
            anchor["original_name"]
            for anchor in topic["anchor_concepts"]
        ])

    return list(dict.fromkeys(queries))


# ==========================================
# 4. 세 방식의 유사도 계산
# ==========================================

def calculate_scores(
    topic,
    vector_lookup,
    dictionary_vectors,
):

    name = topic["original_name"]

    context_query = make_context_query(topic)

    anchors = [
        row["original_name"]
        for row in topic["anchor_concepts"]
    ]

    scores = {

        "A": (
            vector_lookup[name]
            @ dictionary_vectors.T
        ),

        "A2": (
            vector_lookup[context_query]
            @ dictionary_vectors.T
        ),

        "B": None,
    }

    matched_anchors = None

    if anchors:

        anchor_vectors = np.stack([
            vector_lookup[text]
            for text in anchors
        ])

        anchor_scores = (
            anchor_vectors
            @ dictionary_vectors.T
        )

        best_indices = np.argmax(
            anchor_scores,
            axis=0,
        )

        scores["B"] = np.max(
            anchor_scores,
            axis=0,
        )

        matched_anchors = [
            anchors[i]
            for i in best_indices
        ]

    return scores, matched_anchors


# ==========================================
# 5. Source keyword recall
# ==========================================

def evaluate_keyword_recall(
    topic,
    hits,
    eligible_ids,
):

    selected = {
        row["concept_id"]
        for row in topic["source_keywords"]
    }

    searchable = (
        selected & eligible_ids
    )

    returned = {
        row["concept_id"]
        for row in hits
    }

    recovered = (
        searchable & returned
    )

    missing = (
        searchable - returned
    )

    label_lookup = {
        row["concept_id"]: row["label"]
        for row in topic["source_keywords"]
    }

    return {
        "selected_count": len(selected),

        "searchable_count": len(searchable),

        "recovered_count": len(recovered),

        "recall": (
            len(recovered) / len(searchable)
            if searchable else None
        ),

        "recovered_labels": sorted([
            label_lookup[cid]
            for cid in recovered
        ]),

        "missing_labels": sorted([
            label_lookup[cid]
            for cid in missing
        ]),

        "excluded_labels": sorted([
            label_lookup[cid]
            for cid in selected - searchable
        ]),
    }


# ==========================================
# 6. 실제 비교 실험
# ==========================================

def compare_modes(
    pilot,
    model,
    ids,
    labels,
    vectors,
    metadata,
    work_ids,
    top_k,
):

    topics = [
        row
        for row in pilot["topics"]
        if row["validation_status"] == "PASSED"
    ]

    if not topics:
        raise ValueError("PASSED 토픽 없음")

    # 외부 검색: 작품 내부 개념 제외
    external_mask = base.build_eligible_mask(
        ids,
        metadata,
        work_ids,
    )

    # 재현율 검사: 작품 내부 개념 포함
    all_topic_mask = np.asarray([
        metadata[cid]["search_role"] == "TOPIC"
        for cid in ids
    ], dtype=bool)

    eligible_ids = set(
        ids[all_topic_mask]
    )

    queries = collect_queries(topics)

    query_vectors = base.encode(
        model,
        queries,
    )

    vector_lookup = dict(
        zip(queries, query_vectors)
    )

    print(
        "전체 TOPIC 검색 대상:",
        int(all_topic_mask.sum()),
    )

    print(
        "신규 임베딩 표현:",
        len(queries),
    )

    results = []

    for topic in topics:

        scores, matched_anchors = (
            calculate_scores(
                topic,
                vector_lookup,
                vectors,
            )
        )

        external_hits = {}
        unrestricted_hits = {}
        keyword_recall = {}

        for method in METHODS:

            score = scores[method]

            if score is None:

                external_hits[method] = []
                unrestricted_hits[method] = []
                keyword_recall[method] = None

                continue

            matched = (
                matched_anchors
                if method == "B"
                else None
            )

            external_hits[method] = (
                base.get_top_k(
                    score,
                    ids,
                    labels,
                    external_mask,
                    top_k,
                    matched,
                )
            )

            unrestricted_hits[method] = (
                base.get_top_k(
                    score,
                    ids,
                    labels,
                    all_topic_mask,
                    top_k,
                    matched,
                )
            )

            keyword_recall[method] = (
                evaluate_keyword_recall(
                    topic,
                    unrestricted_hits[method],
                    eligible_ids,
                )
            )

        hit_ids = {

            method: {
                row["concept_id"]
                for row in external_hits[method]
            }

            for method in METHODS
        }

        all_candidates = set.union(
            *hit_ids.values()
        )

        anchor_only = (
            hit_ids["B"]
            - hit_ids["A"]
            - hit_ids["A2"]
        )

        results.append({

            "topic_index": topic["topic_index"],

            "topic": topic["original_name"],

            "context": topic.get("context_text"),

            "context_query": (
                make_context_query(topic)
            ),

            "anchors": [
                row["original_name"]
                for row in topic["anchor_concepts"]
            ],

            "source_keywords": (
                topic["source_keywords"]
            ),

            "external_hits": external_hits,

            "unrestricted_hits": unrestricted_hits,

            "source_keyword_recall": (
                keyword_recall
            ),

            "union_count": len(all_candidates),

            "shared_all_count": len(
                hit_ids["A"]
                & hit_ids["A2"]
                & hit_ids["B"]
            ),

            "anchor_only_count": len(
                anchor_only
            ),
        })

    return results


# ==========================================
# 7. 블라인드 평가표
# ==========================================

def make_blind_review(
    results,
    content_id,
    run_id,
):

    blind_rows = []
    key_rows = []

    for topic in results:

        candidates = {}

        for method in METHODS:

            for hit in topic[
                "external_hits"
            ][method]:

                cid = hit["concept_id"]

                if cid not in candidates:

                    candidates[cid] = {
                        "label": (
                            hit["concept_label"]
                        ),

                        "methods": {},
                    }

                candidates[cid][
                    "methods"
                ][method] = hit

        for cid, candidate in (
            candidates.items()
        ):

            raw_key = (
                f"{content_id}:"
                f"{run_id}:"
                f"{topic['topic_index']}:"
                f"{cid}"
            )

            review_id = hashlib.sha256(
                raw_key.encode("utf-8")
            ).hexdigest()[:24]

            # 평가자에게 검색 방법, 순위,
            # 유사도, Anchor를 보여주지 않는다.

            blind_rows.append({

                "review_id": review_id,

                "topic": topic["topic"],

                "context": (
                    topic["context"] or ""
                ),

                "candidate_label": (
                    candidate["label"]
                ),

                "relevance": "",

                "review_note": "",
            })

            key_rows.append({

                "review_id": review_id,

                "topic_index": (
                    topic["topic_index"]
                ),

                "concept_id": cid,

                "methods": (
                    candidate["methods"]
                ),
            })

    random.Random(SEED).shuffle(
        blind_rows
    )

    assert len(blind_rows) == len(key_rows)

    assert len({
        row["review_id"]
        for row in blind_rows
    }) == len(blind_rows)

    return blind_rows, key_rows


# ==========================================
# 8. 통계
# ==========================================

def summarize(results):

    summary = {

        "total_topics": len(results),

        "blind_review_count": sum(
            row["union_count"]
            for row in results
        ),

        "anchor_only_candidates": sum(
            row["anchor_only_count"]
            for row in results
        ),

        "shared_all_candidates": sum(
            row["shared_all_count"]
            for row in results
        ),

        "methods": {},
    }

    for method in METHODS:

        recalls = [
            row["source_keyword_recall"][method]

            for row in results

            if row["source_keyword_recall"][
                method
            ] is not None
        ]

        valid_recalls = [
            row["recall"]
            for row in recalls
            if row["recall"] is not None
        ]

        recovered = sum(
            row["recovered_count"]
            for row in recalls
        )

        searchable = sum(
            row["searchable_count"]
            for row in recalls
        )

        summary["methods"][method] = {

            "external_candidate_count": sum(
                len(row["external_hits"][method])
                for row in results
            ),

            "recall_evaluable_topics": len(
                valid_recalls
            ),

            "source_keyword_macro_recall": (
                float(np.mean(valid_recalls))
                if valid_recalls else None
            ),

            "source_keyword_micro_recall": (
                recovered / searchable
                if searchable else None
            ),

            "recovered_source_keywords": recovered,

            "searchable_source_keywords": searchable,
        }

    return summary


# ==========================================
# 9. 저장
# ==========================================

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


def save_results(
    pilot,
    results,
    summary,
    compatibility,
    top_k,
):

    execution_id = datetime.now(
        timezone.utc
    ).strftime("%Y%m%dT%H%M%S%fZ")

    folder = (

        OUTPUT_DIR

        / str(pilot["content_id"])

        / pilot["run_id"]

        / f"top_{top_k}"

        / execution_id
    )

    # 실행마다 새로운 디렉터리 생성
    # 이전 평가표와 정답키를 덮어쓰지 않음

    folder.mkdir(
        parents=True,
        exist_ok=False,
    )

    blind_rows, key_rows = (
        make_blind_review(
            results,
            pilot["content_id"],
            pilot["run_id"],
        )
    )

    write_json(
        folder / "evaluation_policy.json",
        EVALUATION_POLICY,
    )

    write_json(
        folder / "comparison.json",
        {
            "content_id": pilot["content_id"],

            "pilot_run_id": pilot["run_id"],

            "model_id": base.MODEL_ID,

            "base_run_id": base.BASE_RUN_ID,

            "vector_path": str(base.VECTOR_PATH),

            "top_k": top_k,

            "compatibility": compatibility,

            "summary": summary,

            "results": results,
        },
    )

    write_json(
        folder / "review_key.json",
        key_rows,
    )

    with (
        folder / "blind_review.csv"
    ).open(
        "w",
        encoding="utf-8-sig",
        newline="",
    ) as f:

        writer = csv.DictWriter(
            f,
            fieldnames=[
                "review_id",
                "topic",
                "context",
                "candidate_label",
                "relevance",
                "review_note",
            ],
        )

        writer.writeheader()

        writer.writerows(blind_rows)

    return folder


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
        "--run-id",
        default=None,
    )

    parser.add_argument(
        "--top-k",
        type=int,
        default=10,
    )

    args = parser.parse_args()

    if args.top_k != 10:
        raise ValueError(
            "이번 평가 정책은 Top 10으로 고정"
        )

    print("=== 사전 확정 평가 정책 ===")

    print(json.dumps(
        EVALUATION_POLICY,
        ensure_ascii=False,
        indent=2,
    ))

    pilot = base.load_pilot(
        args.content_id,
        args.run_id,
    )

    metadata, work_ids = (
        base.load_dictionary_metadata(
            args.content_id
        )
    )

    ids, labels, vectors = (
        base.load_vectors(metadata)
    )

    model = base.load_model()

    compatibility = (
        base.verify_embedding_compatibility(
            model,
            labels,
            vectors,
        )
    )

    results = compare_modes(
        pilot,
        model,
        ids,
        labels,
        vectors,
        metadata,
        work_ids,
        args.top_k,
    )

    for topic in results:

        print("\n" + "=" * 60)

        print(topic["topic"])

        for method in METHODS:

            print(f"\n[{method}]")

            for hit in topic[
                "external_hits"
            ][method]:

                print(
                    f"{hit['rank']:2d}. "
                    f"{hit['concept_label']} "
                    f"({hit['similarity']:.4f})"
                )

            recall = topic[
                "source_keyword_recall"
            ][method]

            if recall is not None:

                print(
                    "Source keyword recall:",
                    recall["recall"],
                )

                print(
                    "재발견:",
                    recall["recovered_labels"],
                )

                print(
                    "미발견:",
                    recall["missing_labels"],
                )

        print(
            "\n전체 평가 후보:",
            topic["union_count"],
        )

        print(
            "B에서만 발견:",
            topic["anchor_only_count"],
        )

    summary = summarize(results)

    folder = save_results(
        pilot,
        results,
        summary,
        compatibility,
        args.top_k,
    )

    print("\n=== 최종 통계 ===")

    print(json.dumps(
        summary,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n저장 위치:", folder)

    print("DB 변경 없음")
    print("LLM API 호출 없음")


if __name__ == "__main__":
    main()