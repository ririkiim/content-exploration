"""토픽 직접 검색과 자유 생성 Anchor 검색 비교.

A: 토픽 이름 → 기존 사전 검색
B: Anchor 이름 → 기존 사전 검색 → 최대 점수 통합

기존 Jina 벡터 재사용.
DB 읽기 전용.
LLM API 호출 없음.
관계 자동 확정 없음.
"""

import argparse
import csv
import hashlib
import json
import os
import random

from pathlib import Path

import numpy as np
import psycopg
import torch

from dotenv import load_dotenv
from sentence_transformers import SentenceTransformer


load_dotenv()


MODEL_ID = (
    "jinaai/"
    "jina-embeddings-v5-text-small-text-matching"
)

BASE_RUN_ID = (
    "jina_v5_small_text_matching_1024_len128_v1"
)

VECTOR_PATH = Path(
    "exploration_v3/01_dictionary/"
    "outputs/step03/jina_embeddings.npz"
)

PILOT_DIR = Path(
    "data/enrichment/enrichment_v2/pilots"
)

OUTPUT_DIR = Path(
    "data/enrichment/enrichment_v2/"
    "experiments/anchor_search"
)

BATCH_SIZE = 16
TOP_K = 10
RANDOM_SEED = 42


# ==================================================
# 01. 기존 파일럿 로드
# ==================================================

def load_pilot(content_id, run_id=None):

    folder = (
        PILOT_DIR
        / str(content_id)
        / "v3"
    )

    results = []

    for path in folder.glob("*/result.json"):

        data = json.loads(
            path.read_text(encoding="utf-8")
        )

        if data.get("status") != "SUCCESS":
            continue

        if run_id and data["run_id"] != run_id:
            continue

        results.append(data)

    if not results:
        raise ValueError(
            "성공한 V3 파일럿 결과가 없습니다."
        )

    if len(results) > 1:
        raise ValueError(
            "성공 결과가 여러 개입니다. "
            "--run-id를 지정하세요."
        )

    return results[0]


# ==================================================
# 02. 현재 사전 정보 확인
# ==================================================

def load_dictionary_metadata(content_id):

    with psycopg.connect(
        os.environ["DATABASE_URL"]
    ) as conn:

        conn.read_only = True

        with conn.cursor() as cur:

            cur.execute("""
                SELECT
                    c.concept_id,
                    c.concept_label,
                    r.search_role

                FROM dictionary_v2.concept c

                LEFT JOIN dictionary_v2.concept_role_v1 r
                    ON r.concept_id = c.concept_id

                WHERE c.concept_status = 'SEED'

                ORDER BY c.concept_id
            """)

            rows = cur.fetchall()

            cur.execute("""
                SELECT DISTINCT concept_id
                FROM dictionary_v2.content_concept_v1
                WHERE content_id = %s
            """, (content_id,))

            work_concept_ids = {
                row[0]
                for row in cur.fetchall()
            }

    metadata = {}

    for cid, label, role in rows:

        value = {
            "label": label,
            "search_role": role,
        }

        if cid in metadata:
            if metadata[cid] != value:
                raise ValueError(
                    f"개념 역할 충돌: {cid}"
                )

        metadata[cid] = value

    return metadata, work_concept_ids


# ==================================================
# 03. 기존 벡터 로드
# ==================================================

def load_vectors(metadata):

    with np.load(
        VECTOR_PATH,
        allow_pickle=False,
    ) as data:

        ids = data["concept_ids"].astype(str)

        labels = data["labels"].astype(str)

        vectors = np.asarray(
            data["embeddings"],
            dtype=np.float64,
        )

    if vectors.shape != (len(ids), 1024):
        raise ValueError(
            f"잘못된 벡터 차원: {vectors.shape}"
        )

    if len(labels) != len(ids):
        raise ValueError(
            "개념 ID와 라벨 개수 불일치"
        )

    if len(set(ids)) != len(ids):
        raise ValueError(
            "벡터 캐시의 중복 concept_id"
        )

    if not np.isfinite(vectors).all():
        raise ValueError(
            "유효하지 않은 벡터 발견"
        )

    norms = np.linalg.norm(
        vectors,
        axis=1,
        keepdims=True,
    )

    if (norms <= 1e-12).any():
        raise ValueError(
            "길이가 0인 기존 벡터 발견"
        )

    vectors = vectors / norms

    cache_ids = set(ids)
    db_ids = set(metadata)

    missing = db_ids - cache_ids
    stale = cache_ids - db_ids

    label_mismatches = [
        cid
        for cid, label in zip(ids, labels)
        if cid in metadata
        and metadata[cid]["label"] != label
    ]

    print("캐시 개념 수:", len(ids))
    print("현재 DB 개념 수:", len(db_ids))
    print("DB에만 존재:", len(missing))
    print("캐시에만 존재:", len(stale))
    print("라벨 불일치:", len(label_mismatches))

    if missing or stale or label_mismatches:

        raise ValueError(
            "기존 벡터 캐시와 현재 사전이 "
            "일치하지 않습니다."
        )

    return ids, labels, vectors


# ==================================================
# 04. 모델 로드 및 임베딩
# ==================================================

def load_model():

    device = (
        "mps"
        if torch.backends.mps.is_available()
        else "cpu"
    )

    print("Device:", device)
    print("Model:", MODEL_ID)

    model = SentenceTransformer(
        MODEL_ID,
        trust_remote_code=True,
        device=device,
    )

    model.max_seq_length = min(
        model.max_seq_length,
        128,
    )

    return model


def encode(model, texts):

    vectors = model.encode(
        texts,
        batch_size=BATCH_SIZE,
        normalize_embeddings=True,
        convert_to_numpy=True,
        show_progress_bar=False,
    )

    vectors = np.asarray(
        vectors,
        dtype=np.float64,
    )

    if vectors.shape != (len(texts), 1024):
        raise ValueError(
            f"신규 벡터 차원 오류: {vectors.shape}"
        )

    if not np.isfinite(vectors).all():
        raise ValueError(
            "유효하지 않은 신규 벡터"
        )

    norms = np.linalg.norm(
        vectors,
        axis=1,
        keepdims=True,
    )

    if (norms <= 1e-12).any():
        raise ValueError(
            "길이가 0인 신규 벡터"
        )

    return vectors / norms


# ==================================================
# 05. 모델과 기존 벡터의 호환성 검사
# ==================================================

def verify_embedding_compatibility(
    model,
    labels,
    vectors,
):

    rng = np.random.default_rng(RANDOM_SEED)

    indices = rng.choice(
        len(labels),
        size=min(16, len(labels)),
        replace=False,
    )

    texts = [
        str(labels[i])
        for i in indices
    ]

    new_vectors = encode(
        model,
        texts,
    )

    scores = np.sum(
        new_vectors * vectors[indices],
        axis=1,
    )

    result = {
        "sample_count": len(indices),
        "min_similarity": float(scores.min()),
        "mean_similarity": float(scores.mean()),
        "max_similarity": float(scores.max()),
    }

    print("\n=== 기존 벡터 호환성 ===")

    for key, value in result.items():
        print(key, ":", value)

    # 동일 라벨을 다시 임베딩한 결과이므로
    # 기존 벡터와 충분히 유사해야 한다.
    # 0.99는 이번 호환성 점검용 기준이지
    # 의미 관계 판정 임계값이 아니다.

    if result["min_similarity"] < 0.99:
        raise ValueError(
            "기존 벡터와 신규 모델의 "
            "호환성을 추가 확인해야 합니다."
        )

    return result


# ==================================================
# 06. 외부 사전 검색 대상 구성
# ==================================================

def build_eligible_mask(
    ids,
    metadata,
    work_concept_ids,
):

    mask = np.asarray([

        metadata[cid]["search_role"] == "TOPIC"

        and cid not in work_concept_ids

        for cid in ids

    ], dtype=bool)

    print("\n외부 검색 대상:", int(mask.sum()))
    print("작품 내부 개념 수:", len(work_concept_ids))

    if not mask.any():
        raise ValueError(
            "검색 가능한 사전 개념이 없습니다."
        )

    return mask


# ==================================================
# 07. Top-K 결과 생성
# ==================================================

def get_top_k(
    scores,
    ids,
    labels,
    eligible_mask,
    top_k,
    matched_anchors=None,
):

    eligible_indices = np.flatnonzero(
        eligible_mask
    )

    order = sorted(
        eligible_indices,
        key=lambda i: (
            -float(scores[i]),
            str(ids[i]),
        ),
    )[:top_k]

    results = []

    for rank, i in enumerate(
        order,
        start=1,
    ):

        row = {
            "rank": rank,
            "concept_id": str(ids[i]),
            "concept_label": str(labels[i]),
            "similarity": float(scores[i]),
        }

        if matched_anchors is not None:

            row["matched_anchor"] = (
                matched_anchors[i]
            )

        results.append(row)

    return results


# ==================================================
# 08. 토픽별 비교
# ==================================================

def compare_search(
    pilot,
    model,
    ids,
    labels,
    vectors,
    eligible_mask,
    top_k,
):

    topics = [
        row
        for row in pilot["topics"]
        if row["validation_status"] == "PASSED"
    ]

    if not topics:
        raise ValueError(
            "검증을 통과한 토픽이 없습니다."
        )

    # 중복 텍스트가 존재하더라도 한 번만 임베딩
    query_texts = list(dict.fromkeys([

        text

        for topic in topics

        for text in (
            [topic["original_name"]]

            + [
                anchor["original_name"]
                for anchor in topic["anchor_concepts"]
            ]
        )

    ]))

    query_vectors = encode(
        model,
        query_texts,
    )

    vector_lookup = dict(
        zip(query_texts, query_vectors)
    )

    print("신규 검색 표현 수:", len(query_texts))

    results = []

    for topic in topics:

        name = topic["original_name"]

        anchors = [
            anchor["original_name"]
            for anchor in topic["anchor_concepts"]
        ]

        # ------------------------------------------
        # A. 토픽 직접 검색
        # ------------------------------------------

        direct_scores = (
            vector_lookup[name] @ vectors.T
        )

        direct_hits = get_top_k(
            direct_scores,
            ids,
            labels,
            eligible_mask,
            top_k,
        )

        # ------------------------------------------
        # B. Anchor 검색 후 개념별 MAX 통합
        # ------------------------------------------

        anchor_hits = []

        if anchors:

            anchor_vectors = np.stack([
                vector_lookup[text]
                for text in anchors
            ])

            anchor_scores = (
                anchor_vectors @ vectors.T
            )

            best_anchor_indices = np.argmax(
                anchor_scores,
                axis=0,
            )

            max_scores = np.max(
                anchor_scores,
                axis=0,
            )

            matched_anchors = [
                anchors[i]
                for i in best_anchor_indices
            ]

            anchor_hits = get_top_k(
                max_scores,
                ids,
                labels,
                eligible_mask,
                top_k,
                matched_anchors,
            )

        direct_ids = {
            row["concept_id"]
            for row in direct_hits
        }

        anchor_ids = {
            row["concept_id"]
            for row in anchor_hits
        }

        shared = direct_ids & anchor_ids

        union = direct_ids | anchor_ids

        result = {
            "topic_index": topic["topic_index"],

            "topic": name,

            "context": topic.get("context_text"),

            "anchors": anchors,

            "direct_hits": direct_hits,

            "anchor_hits": anchor_hits,

            "overlap_count": len(shared),

            "direct_only_count": len(
                direct_ids - anchor_ids
            ),

            "anchor_only_count": len(
                anchor_ids - direct_ids
            ),

            "jaccard": (
                len(shared) / len(union)
                if union else 0
            ),
        }

        results.append(result)

    return results


# ==================================================
# 09. 블라인드 평가 데이터 생성
# ==================================================

def make_blind_review(results, content_id):

    blind_rows = []
    answer_rows = []

    for topic in results:

        candidates = {}

        for method, hits in (
            ("direct", topic["direct_hits"]),
            ("anchor", topic["anchor_hits"]),
        ):

            for hit in hits:

                cid = hit["concept_id"]

                if cid not in candidates:

                    candidates[cid] = {
                        "concept_label": (
                            hit["concept_label"]
                        ),
                        "direct": None,
                        "anchor": None,
                    }

                candidates[cid][method] = hit

        for cid, candidate in candidates.items():

            key = (
                f"{content_id}:"
                f"{topic['topic_index']}:"
                f"{cid}"
            )

            review_id = hashlib.sha256(
                key.encode("utf-8")
            ).hexdigest()[:24]

            # 평가자는 검색 방법과 점수를 보지 않는다.
            blind_rows.append({

                "review_id": review_id,

                "topic": topic["topic"],

                "context": topic["context"] or "",

                "candidate_label": (
                    candidate["concept_label"]
                ),

                "relevance": "",

                "review_note": "",
            })

            # 별도 정답키에 검색 방법을 보존한다.
            answer_rows.append({

                "review_id": review_id,

                "topic_index": topic["topic_index"],

                "concept_id": cid,

                "direct": candidate["direct"],

                "anchor": candidate["anchor"],
            })

    random.Random(
        RANDOM_SEED
    ).shuffle(blind_rows)

    return blind_rows, answer_rows


# ==================================================
# 10. 결과 저장
# ==================================================

def save_results(
    pilot,
    results,
    compatibility,
    top_k,
    eligible_count,
):

    content_id = pilot["content_id"]

    folder = (
        OUTPUT_DIR
        / str(content_id)
        / pilot["run_id"]
        / f"top_{top_k}"
    )

    folder.mkdir(
        parents=True,
        exist_ok=True,
    )

    summary = {
        "topics": len(results),

        "direct_candidates": sum(
            len(t["direct_hits"])
            for t in results
        ),

        "anchor_candidates": sum(
            len(t["anchor_hits"])
            for t in results
        ),

        "shared_candidates": sum(
            t["overlap_count"]
            for t in results
        ),

        "direct_only_candidates": sum(
            t["direct_only_count"]
            for t in results
        ),

        "anchor_only_candidates": sum(
            t["anchor_only_count"]
            for t in results
        ),

        "mean_jaccard": float(np.mean([
            t["jaccard"]
            for t in results
        ])),
    }

    payload = {
        "content_id": content_id,

        "pilot_run_id": pilot["run_id"],

        "model_id": MODEL_ID,

        "base_run_id": BASE_RUN_ID,

        "vector_path": str(VECTOR_PATH),

        "top_k": top_k,

        "eligible_concept_count": eligible_count,

        "compatibility": compatibility,

        "summary": summary,

        "results": results,
    }

    (folder / "comparison.json").write_text(
        json.dumps(
            payload,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    blind_rows, answer_rows = (
        make_blind_review(
            results,
            content_id,
        )
    )

    review_path = folder / "blind_review.csv"

    # 기존 평가 결과를 덮어쓰지 않는다.
    if not review_path.exists():

        with review_path.open(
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

    else:

        print(
            "기존 blind_review.csv 보존:",
            review_path,
        )

    (folder / "review_key.json").write_text(
        json.dumps(
            answer_rows,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    return summary, folder


# ==================================================
# 11. CLI
# ==================================================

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
        default=TOP_K,
    )

    args = parser.parse_args()

    if args.top_k < 1:
        raise ValueError(
            "--top-k는 1 이상이어야 합니다."
        )

    pilot = load_pilot(
        args.content_id,
        args.run_id,
    )

    metadata, work_ids = (
        load_dictionary_metadata(
            args.content_id
        )
    )

    ids, labels, vectors = (
        load_vectors(metadata)
    )

    model = load_model()

    compatibility = (
        verify_embedding_compatibility(
            model,
            labels,
            vectors,
        )
    )

    eligible_mask = build_eligible_mask(
        ids,
        metadata,
        work_ids,
    )

    results = compare_search(
        pilot,
        model,
        ids,
        labels,
        vectors,
        eligible_mask,
        args.top_k,
    )

    for topic in results:

        print(
            "\n" + "=" * 55
        )

        print(topic["topic"])

        print("\n[A. 토픽 직접 검색]")

        for row in topic["direct_hits"]:

            print(
                f"{row['rank']:2d}. "
                f"{row['concept_label']} "
                f"({row['similarity']:.4f})"
            )

        print("\n[B. Anchor 검색]")

        for row in topic["anchor_hits"]:

            print(
                f"{row['rank']:2d}. "
                f"{row['concept_label']} "
                f"({row['similarity']:.4f}) "
                f"<- {row['matched_anchor']}"
            )

        print(
            "\n공통 후보:",
            topic["overlap_count"],
        )

        print(
            "Anchor 신규 후보:",
            topic["anchor_only_count"],
        )

    summary, folder = save_results(
        pilot,
        results,
        compatibility,
        args.top_k,
        int(eligible_mask.sum()),
    )

    print("\n=== 최종 비교 결과 ===")

    for key, value in summary.items():
        print(key, ":", value)

    print("\n저장 위치:", folder)

    print("DB 변경 없음")
    print("LLM API 호출 없음")


if __name__ == "__main__":
    main()