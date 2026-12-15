import json
import hashlib
import time
from pathlib import Path

import numpy as np
import torch

from sentence_transformers import SentenceTransformer


ROOT = Path(__file__).resolve().parents[2]

BASE = (
    ROOT
    / "build_relations/serving/results"
    / "relation_review_v1/context_diagnostic_v1"
)

INPUT = BASE / "unique_works.jsonl"

MODEL_ID = "BAAI/bge-m3"

REVISION = (
    "5617a9f61b028005a4858fdac845db406aefb181"
)

MAX_SEQ_LENGTH = 512
BATCH_SIZE = 4
DIMENSION = 1024


def main():

    rows = [
        json.loads(line)
        for line in INPUT.read_text().splitlines()
        if line.strip()
    ]

    rows.sort(key=lambda r: r["content_id"])

    content_ids = np.array(
        [r["content_id"] for r in rows],
        dtype=np.int64,
    )

    texts = [
        " ".join(r["overview"].split())
        for r in rows
    ]

    assert len(rows) == 1325
    assert len(set(content_ids.tolist())) == len(rows)
    assert len(set(texts)) == len(rows)
    assert all(texts)

    device = (
        "mps"
        if torch.backends.mps.is_available()
        else "cpu"
    )

    print("=== 모델 로딩 ===")
    print("Model:", MODEL_ID)
    print("Revision:", REVISION)
    print("Device:", device)
    print("Works:", len(rows))

    model = SentenceTransformer(
        MODEL_ID,
        revision=REVISION,
        device=device,
        trust_remote_code=False,
    )

    model.float()
    model.eval()

    model.max_seq_length = MAX_SEQ_LENGTH

    # 실제 입력 길이 확인

    lengths = []

    for offset in range(0, len(texts), 64):

        batch = texts[offset:offset + 64]

        tokenized = model.tokenizer(
            batch,
            add_special_tokens=True,
            truncation=False,
            padding=False,
            verbose=False,
        )

        lengths.extend(
            len(ids)
            for ids in tokenized["input_ids"]
        )

    truncated = sum(
        n > MAX_SEQ_LENGTH
        for n in lengths
    )

    print("\n=== 입력 토큰 길이 ===")

    print("최소:", min(lengths))
    print("중앙값:", np.median(lengths))
    print("최대:", max(lengths))
    print("512 초과:", truncated)

    print("\n=== 줄거리 임베딩 ===")

    start = time.perf_counter()

    vectors = model.encode(
        texts,
        batch_size=BATCH_SIZE,
        convert_to_numpy=True,
        normalize_embeddings=False,
        show_progress_bar=True,
    )

    if device == "mps":
        torch.mps.synchronize()

    elapsed = time.perf_counter() - start

    vectors = vectors.astype(np.float64)

    assert vectors.shape == (
        len(rows), DIMENSION
    )

    assert np.isfinite(vectors).all()

    norms = np.linalg.norm(
        vectors,
        axis=1,
        keepdims=True,
    )

    assert np.all(norms > 0)

    vectors = (
        vectors / norms
    ).astype(np.float32)

    assert np.allclose(
        np.linalg.norm(vectors, axis=1),
        1.0,
        atol=1e-5,
    )

    # 작품 ID와 벡터를 함께 저장

    output = BASE / "work_embeddings.npz"

    np.savez_compressed(
        output,
        content_ids=content_ids,
        vectors=vectors,
    )

    plan = {
        "model_id": MODEL_ID,
        "revision": REVISION,
        "device": device,
        "dtype": "float32",
        "batch_size": BATCH_SIZE,
        "max_seq_length": MAX_SEQ_LENGTH,
        "dimension": DIMENSION,
        "normalize_embeddings": True,
        "input_field": "overview",
        "work_count": len(rows),
        "truncated_works": truncated,
        "max_input_tokens": max(lengths),
        "torch_version": str(torch.__version__),
        "input_sha256": hashlib.sha256(
            INPUT.read_bytes()
        ).hexdigest(),
        "embedding_seconds": elapsed,
        "output_sha256": hashlib.sha256(
            output.read_bytes()
        ).hexdigest(),
    }

    (BASE / "embedding_plan.json").write_text(
        json.dumps(
            plan,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        ) + "\n"
    )

    print("\n=== 실행 결과 ===")
    print("벡터 Shape:", vectors.shape)
    print("추론 시간:", round(elapsed, 3), "초")
    print("잘린 줄거리:", truncated)
    print("저장:", output)
    print("DB 변경 없음")
    print("=== VALIDATION PASSED ===")


if __name__ == "__main__":
    main()