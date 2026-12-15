"""Jina와 BGE-M3 전체 사전 검색 비교.

- 기존 Jina 검색 결과 재사용
- BGE-M3 전체 사전 검색
- 동일한 TOPIC 필터 적용
- 기존 285쌍 평가 재사용
- 미평가 후보만 블라인드 평가표 생성
- DB 변경 및 LLM API 호출 없음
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
import torch

from sentence_transformers import SentenceTransformer


PACKAGE = (
    "build_relations.enrichment_v2.experiments."
)

base = importlib.import_module(
    PACKAGE + "02_compare_anchor_search"
)

builder = importlib.import_module(
    PACKAGE + "09_build_bge_embeddings"
)

BGE_DIR = Path(
    "data/enrichment/enrichment_v2/"
    "embeddings/bge_m3_dense_1024_len128_v1"
)

OLD_DIR = Path(
    "data/enrichment/enrichment_v2/"
    "experiments/search_modes"
)

OUTPUT_DIR = Path(
    "data/enrichment/enrichment_v2/"
    "experiments/full_search"
)

MODEL_ID = "BAAI/bge-m3"

REVISION = (
    "5617a9f61b028005a4858fdac845db406aefb181"
)

TOP_K = 10
RRF_K = 60

METHODS = (
    "JINA_A",
    "JINA_B",
    "JINA_RRF",
    "BGE_A",
    "BGE_B",
    "BGE_RRF",
)


# ==========================================
# 01. 기본 파일 처리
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


def write_csv(path, rows, fields):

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


# ==========================================
# 02. 기존 검색 및 평가 결과 로드
# ==========================================

def load_previous(content_id, review_file=None):

    if review_file:

        review_path = Path(review_file)

    else:

        files = sorted(
            (OLD_DIR / str(content_id)).glob(
                "*/top_10/*/llm_review/*/reviewed.csv"
            )
        )

        if len(files) != 1:

            raise ValueError(
                f"기존 평가 파일 {len(files)}개 발견. "
                "--review-file 지정 필요"
            )

        review_path = files[0]

    experiment_dir = review_path.parents[2]

    comparison = read_json(
        experiment_dir / "comparison.json"
    )

    review_key = read_json(
        experiment_dir / "review_key.json"
    )

    if comparison["content_id"] != content_id:
        raise ValueError("content_id 불일치")

    if comparison["top_k"] != TOP_K:
        raise ValueError("기존 Top-K 설정 불일치")

    if comparison["model_id"] != base.MODEL_ID:
        raise ValueError("기존 모델 불일치")

    with review_path.open(
        encoding="utf-8-sig",
        newline="",
    ) as f:

        rows = list(csv.DictReader(f))

    key_map = {
        row["review_id"]: row
        for row in review_key
    }

    review_ids = [
        row["review_id"]
        for row in rows
    ]

    if len(set(review_ids)) != len(review_ids):
        raise ValueError("기존 평가 ID 중복")

    if len(key_map) != len(review_key):
        raise ValueError("기존 평가 키 중복")

    if set(review_ids) != set(key_map):
        raise ValueError("기존 평가 ID 불일치")

    topic_map = {
        row["topic_index"]: row
        for row in comparison["results"]
    }

    previous_labels = {}

    for topic in comparison["results"]:

        for hits in topic["external_hits"].values():

            for hit in hits:

                key = (
                    topic["topic_index"],
                    hit["concept_id"],
                )

                label = hit["concept_label"]

                if (
                    key in previous_labels
                    and previous_labels[key] != label
                ):

                    raise ValueError(
                        "기존 후보 라벨 충돌"
                    )

                previous_labels[key] = label

    previous_reviews = {}

    for row in rows:

        key = key_map[row["review_id"]]

        score = int(row["relevance"])

        if score not in (0, 1, 2):
            raise ValueError("잘못된 평가 점수")

        pair = (
            key["topic_index"],
            key["concept_id"],
        )

        topic = topic_map[
            key["topic_index"]
        ]

        if row["topic"] != topic["topic"]:
            raise ValueError("기존 토픽 불일치")

        if row["context"] != (
            topic["context"] or ""
        ):
            raise ValueError("기존 context 불일치")

        if row["candidate_label"] != (
            previous_labels[pair]
        ):
            raise ValueError("기존 후보 라벨 불일치")

        if pair in previous_reviews:
            raise ValueError("기존 평가 쌍 중복")

        previous_reviews[pair] = {

            "review_id": row["review_id"],

            "topic": row["topic"],

            "context": row["context"],

            "candidate_label": (
                row["candidate_label"]
            ),

            "relevance": score,

            "review_note": row["review_note"],
        }

    print("기존 평가 파일:", review_path)

    print("기존 평가 수:", len(previous_reviews))

    return comparison, previous_reviews, review_path


# ==========================================
# 03. BGE 벡터 로드 및 무결성 확인
# ==========================================

def load_bge_vectors(jina_ids, jina_labels):

    metadata = read_json(
        BGE_DIR / "metadata.json"
    )

    vector_path = (
        BGE_DIR / "bge_embeddings.npz"
    )

    if metadata["model_id"] != MODEL_ID:
        raise ValueError("BGE 모델 불일치")

    if metadata["max_seq_length"] != 128:
        raise ValueError("최대 토큰 길이 불일치")

    if metadata.get(
        "compatibility_verified_revision"
    ) != REVISION:

        raise ValueError("검증된 revision 불일치")

    if metadata["source_sha256"] != (
        builder.file_sha256(base.VECTOR_PATH)
    ):

        raise ValueError(
            "BGE 생성에 사용한 Jina 원본 변경됨"
        )

    if metadata["vector_sha256"] != (
        builder.file_sha256(vector_path)
    ):

        raise ValueError("BGE 벡터 해시 불일치")

    with np.load(
        vector_path,
        allow_pickle=False,
    ) as data:

        ids = data["concept_ids"].astype(str)

        labels = data["labels"].astype(str)

        vectors = data["embeddings"].astype(
            np.float64
        )

    if not np.array_equal(ids, jina_ids):
        raise ValueError("Jina/BGE 개념 ID 불일치")

    if not np.array_equal(labels, jina_labels):
        raise ValueError("Jina/BGE 라벨 불일치")

    if vectors.shape != (len(ids), 1024):
        raise ValueError("BGE 벡터 shape 오류")

    if not np.isfinite(vectors).all():
        raise ValueError("비정상 벡터 발견")

    norms = np.linalg.norm(
        vectors,
        axis=1,
        keepdims=True,
    )

    if np.any(norms <= 1e-12):
        raise ValueError("영벡터 발견")

    vectors /= norms

    print("\n=== BGE 벡터 검증 ===")

    print("원본 해시: PASS")
    print("벡터 해시: PASS")
    print("개념 ID 일치: PASS")
    print("개념 라벨 일치: PASS")
    print("전체 개념:", len(ids))

    return ids, labels, vectors, metadata


# ==========================================
# 04. BGE 모델 로드
# ==========================================

def load_bge_model():

    device = (
        "mps"
        if torch.backends.mps.is_available()
        else "cpu"
    )

    model = SentenceTransformer(
        MODEL_ID,
        revision=REVISION,
        local_files_only=True,
        device=device,
        model_kwargs={
            "torch_dtype": torch.float32
        },
    )

    model.max_seq_length = 128
    model.eval()

    print("BGE 모델:", MODEL_ID)
    print("Revision:", REVISION)
    print("Device:", device)

    return model


# ==========================================
# 05. A+B RRF 순위 결합
# ==========================================

def combine_rrf(a_hits, b_hits):

    candidates = {}

    for method, hits in (
        ("A", a_hits),
        ("B", b_hits),
    ):

        for hit in hits:

            cid = hit["concept_id"]

            row = candidates.setdefault(
                cid,
                {
                    "concept_id": cid,
                    "concept_label": (
                        hit["concept_label"]
                    ),
                    "rrf_score": 0.0,
                    "source_hits": {},
                },
            )

            row["rrf_score"] += (
                1.0 / (RRF_K + hit["rank"])
            )

            row["source_hits"][method] = hit

    ordered = sorted(
        candidates.values(),
        key=lambda row: (
            -row["rrf_score"],
            row["concept_id"],
        ),
    )[:TOP_K]

    for rank, row in enumerate(
        ordered, start=1
    ):

        row["rank"] = rank

    return ordered


# ==========================================
# 06. Jina/BGE 결과 결합
# ==========================================

def combine_results(
    previous,
    bge_results,
    eligible_ids,
    label_map,
):

    old_topics = {
        row["topic_index"]: row
        for row in previous["results"]
    }

    new_topics = {
        row["topic_index"]: row
        for row in bge_results
    }

    if set(old_topics) != set(new_topics):

        raise ValueError("토픽 목록 불일치")

    results = []

    for index, new in new_topics.items():

        old = old_topics[index]

        for field in (
            "topic", "context", "anchors"
        ):

            if old[field] != new[field]:

                raise ValueError(
                    f"기존 검색 입력 불일치: {field}"
                )

        jina_a = old["external_hits"]["A"]
        jina_b = old["external_hits"]["B"]

        # 기존 Jina 상위 후보가 현재도
        # 검색 가능한 상태인지 확인

        for method_hits in (
            old["external_hits"].values()
        ):

            for hit in method_hits:

                cid = hit["concept_id"]

                if cid not in eligible_ids:

                    raise ValueError(
                        f"기존 검색 대상 변경: {cid}"
                    )

                if label_map[cid] != (
                    hit["concept_label"]
                ):

                    raise ValueError(
                        f"기존 라벨 변경: {cid}"
                    )

        bge_a = new["direct_hits"]
        bge_b = new["anchor_hits"]

        methods = {

            "JINA_A": jina_a,

            "JINA_B": jina_b,

            "JINA_RRF": combine_rrf(
                jina_a, jina_b
            ),

            "BGE_A": bge_a,

            "BGE_B": bge_b,

            "BGE_RRF": combine_rrf(
                bge_a, bge_b
            ),
        }

        results.append({

            "topic_index": index,

            "topic": new["topic"],

            "context": new["context"],

            "anchors": new["anchors"],

            "methods": methods,
        })

    return results


# ==========================================
# 07. 기존 판정 재사용 및 신규 평가 생성
# ==========================================

def build_review(
    results,
    previous_reviews,
    content_id,
    pilot_run_id,
):

    all_reviews = []
    pending = []
    review_keys = []

    for topic in results:

        candidates = {}

        index = topic["topic_index"]

        for method, hits in topic["methods"].items():

            for hit in hits:

                cid = hit["concept_id"]

                row = candidates.setdefault(
                    cid,
                    {
                        "label": hit["concept_label"],
                        "methods": {},
                    },
                )

                row["methods"][method] = hit

        for cid, candidate in candidates.items():

            pair = (index, cid)

            raw_key = (
                f"{content_id}:"
                f"{pilot_run_id}:"
                f"{index}:{cid}"
            )

            review_id = hashlib.sha256(
                raw_key.encode("utf-8")
            ).hexdigest()[:24]

            row = {

                "review_id": review_id,

                "topic": topic["topic"],

                "context": topic["context"] or "",

                "candidate_label": (
                    candidate["label"]
                ),

                "relevance": "",

                "review_note": "",
            }

            existing = previous_reviews.get(pair)

            if existing is not None:

                for field in (
                    "review_id",
                    "topic",
                    "context",
                    "candidate_label",
                ):

                    if existing[field] != row[field]:

                        raise ValueError(
                            f"기존 평가 재사용 오류: {field}"
                        )

                row["relevance"] = (
                    existing["relevance"]
                )

                row["review_note"] = (
                    existing["review_note"]
                )

                evaluation_source = "REUSED_V1"

            else:

                pending.append(dict(row))

                evaluation_source = "PENDING_V1"

            all_reviews.append(row)

            review_keys.append({

                "review_id": review_id,

                "topic_index": index,

                "concept_id": cid,

                "evaluation_source": (
                    evaluation_source
                ),

                "methods": (
                    candidate["methods"]
                ),
            })

    random.Random(42).shuffle(pending)

    if len({
        row["review_id"]
        for row in all_reviews
    }) != len(all_reviews):

        raise ValueError("평가 ID 중복")

    return all_reviews, pending, review_keys


# ==========================================
# 08. 검색 결과 요약
# ==========================================

def summarize(
    results,
    previous_reviews,
    all_reviews,
    pending,
):

    summary = {

        "total_topics": len(results),

        "previous_review_pool": (
            len(previous_reviews)
        ),

        "current_review_pool": (
            len(all_reviews)
        ),

        "reused_reviews": (
            len(all_reviews) - len(pending)
        ),

        "pending_reviews": len(pending),

        "methods": {},

        "model_overlap": {},
    }

    for method in METHODS:

        counts = Counter()

        for topic in results:

            for hit in topic["methods"][method]:

                pair = (
                    topic["topic_index"],
                    hit["concept_id"],
                )

                counts["total_hits"] += 1

                label = hit["concept_label"]

                has_hangul = any(
                    "\uac00" <= c <= "\ud7a3"
                    for c in label
                )

                has_latin = any(
                    "a" <= c.lower() <= "z"
                    for c in label
                )

                if has_hangul and has_latin:

                    counts["mixed_hits"] += 1

                elif has_hangul:

                    counts["hangul_hits"] += 1

                elif has_latin:

                    counts["latin_hits"] += 1

                else:

                    counts["other_hits"] += 1

                existing = previous_reviews.get(
                    pair
                )

                if existing is None:

                    counts["pending_hits"] += 1

                else:

                    counts["reviewed_hits"] += 1

                    counts[
                        f"relevance_{existing['relevance']}"
                    ] += 1

        total = counts["total_hits"]

        complete = (
            counts["pending_hits"] == 0
        )

        summary["methods"][method] = {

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

    for method in ("A", "B", "RRF"):

        overlaps = []
        new_counts = []

        for topic in results:

            jina_ids = {
                row["concept_id"]

                for row in topic["methods"][
                    f"JINA_{method}"
                ]
            }

            bge_ids = {
                row["concept_id"]

                for row in topic["methods"][
                    f"BGE_{method}"
                ]
            }

            overlaps.append(
                len(jina_ids & bge_ids)
            )

            new_counts.append(
                len(bge_ids - jina_ids)
            )

        summary["model_overlap"][method] = {

            "shared_hits": sum(overlaps),

            "bge_only_hits": sum(new_counts),

            "mean_shared_per_topic": float(
                np.mean(overlaps)
            ),
        }

    return summary


# ==========================================
# 09. 실행
# ==========================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--content-id",
        type=int,
        required=True,
    )

    parser.add_argument(
        "--review-file",
        default=None,
    )

    args = parser.parse_args()

    cid = args.content_id

    previous, previous_reviews, review_path = (
        load_previous(
            cid,
            args.review_file,
        )
    )

    pilot_run_id = previous["pilot_run_id"]

    pilot = base.load_pilot(
        cid,
        pilot_run_id,
    )

    dictionary_metadata, work_ids = (
        base.load_dictionary_metadata(cid)
    )

    jina_ids, jina_labels, jina_vectors = (
        base.load_vectors(dictionary_metadata)
    )

    # Jina 벡터는 기존 검색 결과를
    # 재사용하므로 계산에 사용하지 않는다.

    del jina_vectors

    ids, labels, vectors, vector_metadata = (
        load_bge_vectors(
            jina_ids,
            jina_labels,
        )
    )

    eligible_mask = base.build_eligible_mask(
        ids,
        dictionary_metadata,
        work_ids,
    )

    eligible_ids = set(
        ids[eligible_mask]
    )

    label_map = dict(
        zip(ids, labels)
    )

    print("검색 가능 개념:", len(eligible_ids))

    if cid == 42844:

        # 이전 실험에서 확인한 검색 대상 수
        if len(eligible_ids) != 19203:

            raise ValueError(
                "기존 실험의 검색 대상 수와 다름. "
                "동일 조건 확인 필요"
            )

    model = load_bge_model()

    compatibility = (
        base.verify_embedding_compatibility(
            model,
            labels,
            vectors,
        )
    )

    # 기존 02번 검색 함수를 그대로 사용
    bge_results = base.compare_search(

        pilot=pilot,

        model=model,

        ids=ids,

        labels=labels,

        vectors=vectors,

        eligible_mask=eligible_mask,

        top_k=TOP_K,
    )

    results = combine_results(
        previous,
        bge_results,
        eligible_ids,
        label_map,
    )

    all_reviews, pending, review_keys = (
        build_review(
            results,
            previous_reviews,
            cid,
            pilot_run_id,
        )
    )

    summary = summarize(
        results,
        previous_reviews,
        all_reviews,
        pending,
    )

    run_id = datetime.now(
        timezone.utc
    ).strftime("%Y%m%dT%H%M%S%fZ")

    folder = (
        OUTPUT_DIR
        / str(cid)
        / pilot_run_id
        / run_id
    )

    folder.mkdir(
        parents=True,
        exist_ok=False,
    )

    write_json(
        folder / "comparison.json",
        {
            "content_id": cid,

            "pilot_run_id": pilot_run_id,

            "top_k": TOP_K,

            "rrf_k": RRF_K,

            "bge_model_id": MODEL_ID,

            "bge_revision": REVISION,

            "bge_vector_sha256": (
                vector_metadata["vector_sha256"]
            ),

            "jina_vector_sha256": (
                vector_metadata["source_sha256"]
            ),

            "previous_review_file": str(
                review_path
            ),

            "previous_review_sha256": (
                builder.file_sha256(review_path)
            ),

            "evaluation_version": (
                "topic-relevance-blind-v1"
            ),

            "human_verified": False,

            "eligible_count": len(eligible_ids),

            "compatibility": compatibility,

            "historical_eligible_ids_verified": False,

            "results": results,
        },
    )

    write_json(
        folder / "eligible_snapshot.json",
        {
            "eligible_ids": sorted(eligible_ids),
            "work_concept_ids": sorted(work_ids),
        },
    )

    write_json(
        folder / "review_key.json",
        review_keys,
    )

    write_json(
        folder / "summary.json",
        summary,
    )

    fields = [
        "review_id",
        "topic",
        "context",
        "candidate_label",
        "relevance",
        "review_note",
    ]

    write_csv(
        folder / "all_reviews.csv",
        all_reviews,
        fields,
    )

    write_csv(
        folder / "blind_review.csv",
        pending,
        fields,
    )

    for topic in results:

        print("\n" + "=" * 60)
        print(topic["topic"])

        for method in (
            "BGE_A",
            "BGE_B",
            "BGE_RRF",
        ):

            print(f"\n[{method}]")

            for hit in topic["methods"][method]:

                pair = (
                    topic["topic_index"],
                    hit["concept_id"],
                )

                existing = previous_reviews.get(
                    pair
                )

                relevance = (
                    str(existing["relevance"])
                    if existing
                    else "미평가"
                )

                score = hit.get(
                    "similarity",
                    hit.get("rrf_score"),
                )

                print(
                    f"{hit['rank']:2d}. "
                    f"{hit['concept_label']} "
                    f"({score:.4f}) "
                    f"[{relevance}]"
                )

    print("\n=== 전체 사전 검색 비교 ===")

    print(json.dumps(
        summary,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n저장:", folder)

    print("DB 변경 없음")
    print("기존 사전 변경 없음")
    print("LLM API 호출 없음")


if __name__ == "__main__":
    main()