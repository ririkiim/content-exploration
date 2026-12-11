import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import psycopg
import torch
from psycopg.rows import dict_row
from sentence_transformers import SentenceTransformer


ROOT = Path(__file__).resolve().parents[3]

OUTPUT_ROOT = (
    ROOT
    / "data/enrichment/enrichment_v2/embeddings/topics"
)

MODEL_ID = "BAAI/bge-m3"

REVISION = (
    "5617a9f61b028005a4858fdac845db406aefb181"
)

MAX_SEQ_LENGTH = 128
BATCH_SIZE = 32
DIMENSION = 1024


# ==================================================
# 1. 현재 게시된 의미 토픽 조회
# ==================================================

def load_topics():
    with psycopg.connect(
        os.environ["ENRICHMENT_DB_DSN"],
        row_factory=dict_row,
    ) as conn:
        conn.execute(
            "SET TRANSACTION READ ONLY"
        )

        rows = conn.execute("""
            SELECT
                r.release_id,
                r.content_id,
                t.topic_id,
                t.original_name,
                t.normalized_name,
                t.context_text,
                t.anchor_concepts,
                t.source_keywords
            FROM enrichment.content_release r
            JOIN enrichment.topic_candidate t
                ON t.run_id = r.run_id
            WHERE r.is_current = TRUE
              AND t.validation_status = 'PASSED'
              AND t.semantic_review_status
                  NOT IN ('HELD', 'REJECTED')
              AND EXISTS (
                  SELECT 1
                  FROM enrichment.candidate_evidence e
                  WHERE e.topic_id = t.topic_id
                    AND e.source_role = 'direct'
                    AND e.quote_valid = TRUE
                    AND e.exact_quote = TRUE
              )
            ORDER BY t.topic_id
        """).fetchall()

    return rows


# ==================================================
# 2. 임베딩 입력 구성
# ==================================================

def build_inputs(topics):
    names = []
    contexts = []
    anchors = []
    anchor_topic_ids = []

    for topic in topics:
        name = topic["original_name"].strip()
        context = (
            topic["context_text"] or ""
        ).strip()

        if not name:
            raise ValueError(
                f"빈 토픽 이름: {topic['topic_id']}"
            )

        names.append(name)

        contexts.append(
            f"{name}\n{context}"
            if context else name
        )

        for anchor in topic["anchor_concepts"]:
            label = anchor["normalized_name"].strip()

            if not label:
                continue

            anchors.append(label)

            anchor_topic_ids.append(
                topic["topic_id"]
            )

    return (
        names,
        contexts,
        anchors,
        anchor_topic_ids,
    )


# ==================================================
# 3. 임베딩 생성
# ==================================================

def encode(model, texts, label):
    if not texts:
        return np.empty(
            (0, DIMENSION),
            dtype=np.float32,
        )

    # 동일 문자열은 한 번만 임베딩
    unique_texts = list(dict.fromkeys(texts))

    print(f"\n=== {label} 임베딩 ===")
    print("전체 입력:", len(texts))
    print("고유 입력:", len(unique_texts))

    start = time.perf_counter()

    unique_vectors = model.encode(
        unique_texts,
        batch_size=BATCH_SIZE,
        convert_to_numpy=True,
        normalize_embeddings=False,
        show_progress_bar=True,
    )

    unique_vectors = unique_vectors.astype(
        np.float64
    )

    if unique_vectors.shape != (
        len(unique_texts), DIMENSION
    ):
        raise ValueError("임베딩 차원 불일치")

    if not np.isfinite(unique_vectors).all():
        raise ValueError("NaN 또는 Inf 발견")

    norms = np.linalg.norm(
        unique_vectors,
        axis=1,
        keepdims=True,
    )

    if np.any(norms == 0):
        raise ValueError("영벡터 발견")

    unique_vectors = (
        unique_vectors / norms
    ).astype(np.float32)

    index = {
        text: i
        for i, text in enumerate(unique_texts)
    }

    vectors = unique_vectors[
        [index[text] for text in texts]
    ]

    elapsed = time.perf_counter() - start

    print("Shape:", vectors.shape)
    print("소요 시간:", round(elapsed, 3), "초")

    return vectors


# ==================================================
# 4. 파일 검증용 해시
# ==================================================

def sha256_file(path):
    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


# ==================================================
# 5. Main
# ==================================================

def main():
    start = time.perf_counter()

    snapshot_at = datetime.now(timezone.utc)

    topics = load_topics()

    if not topics:
        raise RuntimeError(
            "게시된 토픽이 없습니다."
        )

    content_ids = np.array(
        [t["content_id"] for t in topics],
        dtype=np.int64,
    )

    topic_ids = np.array(
        [t["topic_id"] for t in topics],
        dtype=np.int64,
    )

    release_ids = np.array(
        [t["release_id"] for t in topics],
        dtype=np.int64,
    )

    if len(set(topic_ids.tolist())) != len(topics):
        raise ValueError("중복 topic_id 발견")

    (
        names,
        contexts,
        anchors,
        anchor_topic_ids,
    ) = build_inputs(topics)

    print("=== 입력 스냅샷 ===")
    print("작품 수:", len(set(content_ids.tolist())))
    print("토픽 수:", len(topics))
    print("Anchor 수:", len(anchors))

    device = (
        "mps"
        if torch.backends.mps.is_available()
        else "cpu"
    )

    print("\n=== 모델 로드 ===")
    print("모델:", MODEL_ID)
    print("Revision:", REVISION)
    print("Device:", device)

    model = SentenceTransformer(
        MODEL_ID,
        revision=REVISION,
        device=device,
    )

    model.float()
    model.max_seq_length = MAX_SEQ_LENGTH

    name_vectors = encode(
        model, names, "NAME"
    )

    context_vectors = encode(
        model, contexts, "NAME_CONTEXT"
    )

    anchor_vectors = encode(
        model, anchors, "ANCHOR"
    )

    # 실행별 별도 경로에 저장
    timestamp = snapshot_at.strftime(
        "%Y%m%dT%H%M%S%fZ"
    )

    output_dir = OUTPUT_ROOT / timestamp
    output_dir.mkdir(
        parents=True,
        exist_ok=False,
    )

    input_path = output_dir / "topics.json"

    input_path.write_text(
        json.dumps(
            topics,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    vector_path = (
        output_dir / "topic_embeddings.npz"
    )

    np.savez_compressed(
        vector_path,
        topic_ids=topic_ids,
        content_ids=content_ids,
        release_ids=release_ids,
        names=np.array(names),
        contexts=np.array(contexts),
        anchors=np.array(anchors),
        anchor_topic_ids=np.array(
            anchor_topic_ids,
            dtype=np.int64,
        ),
        name_embeddings=name_vectors,
        context_embeddings=context_vectors,
        anchor_embeddings=anchor_vectors,
    )

    metadata = {
        "model_id": MODEL_ID,
        "revision": REVISION,
        "device": device,
        "embedding_dimension": DIMENSION,
        "embedding_dtype": "float32",
        "normalize_embeddings": True,
        "max_seq_length": MAX_SEQ_LENGTH,
        "batch_size": BATCH_SIZE,
        "topic_name_field": "original_name",
        "anchor_name_field": "normalized_name",
        "context_format": "name\\ncontext",
        "content_count": len(
            set(content_ids.tolist())
        ),
        "topic_count": len(topics),
        "anchor_count": len(anchors),
        "name_shape": list(
            name_vectors.shape
        ),
        "context_shape": list(
            context_vectors.shape
        ),
        "anchor_shape": list(
            anchor_vectors.shape
        ),
        "input_sha256": sha256_file(
            input_path
        ),
        "vector_sha256": sha256_file(
            vector_path
        ),
        "snapshot_at": snapshot_at.isoformat(),
        "elapsed_seconds": round(
            time.perf_counter() - start,
            3,
        ),
    }

    (output_dir / "metadata.json").write_text(
        json.dumps(
            metadata,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    print("\n=== 최종 결과 ===")
    print(
        json.dumps(
            metadata,
            ensure_ascii=False,
            indent=2,
        )
    )

    print("\n저장:", output_dir)
    print("DB 변경 없음")
    print("LLM API 호출 없음")


if __name__ == "__main__":
    main()