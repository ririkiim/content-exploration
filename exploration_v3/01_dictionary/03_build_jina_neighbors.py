
import os
from pathlib import Path

import numpy as np
import psycopg
from sentence_transformers import SentenceTransformer

from dotenv import load_dotenv


MODEL_ID = (
    "jinaai/"
    "jina-embeddings-v5-text-small-text-matching"
)
RUN_ID = "jina_v5_small_text_matching_1024_len128_v1"

BATCH_SIZE = 16
TOP_K = 30
BLOCK_SIZE = 256

OUTPUT_DIR = Path("outputs/step03")
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

ENV_PATH = "/Users/rim/Desktop/workspace/content-exploration/.env"

load_dotenv(ENV_PATH)

DB_URL = os.environ["DATABASE_URL"]

# ==========================================
# 1. 새 개념 사전 읽기
# ==========================================

with psycopg.connect(DB_URL) as conn:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT concept_id, concept_label
            FROM dictionary_v2.concept
            WHERE concept_status = 'SEED'
            ORDER BY concept_id
        """)
        rows = cur.fetchall()

concept_ids = [r[0] for r in rows]
labels = [r[1] for r in rows]

n = len(labels)

assert n == 19443, (
    f"예상 개념 수 19443, 실제 {n}"
)

print("개념 수:", n)


# ==========================================
# 2. Jina 임베딩
# ==========================================

import torch

device = (
    "mps" if torch.backends.mps.is_available()
    else "cpu"
)

print("Device:", device)
print("모델 로딩 중:", MODEL_ID)

model = SentenceTransformer(
    MODEL_ID,
    trust_remote_code=True,
    device=device
)

model.max_seq_length = min(
    model.max_seq_length, 128
)

embeddings = model.encode(
    labels,
    batch_size=BATCH_SIZE,
    normalize_embeddings=True,
    convert_to_numpy=True,
    show_progress_bar=True
)

embeddings = np.asarray(
    embeddings, dtype=np.float32
)


# 벡터 길이 확인 및 재정규화
# float64로 계산해 정규화 오차 최소화

embeddings = embeddings.astype(np.float64)

norms = np.linalg.norm(
    embeddings, axis=1, keepdims=True
)

print(
    "정규화 전 벡터 길이:",
    float(norms.min()),
    float(norms.max())
)

if not np.isfinite(norms).all():
    raise ValueError("유효하지 않은 임베딩 벡터 발견")

if (norms <= 1e-12).any():
    raise ValueError("길이가 0인 임베딩 벡터 발견")

embeddings = embeddings / norms

print(
    "정규화 후 벡터 길이:",
    np.linalg.norm(embeddings, axis=1).min(),
    np.linalg.norm(embeddings, axis=1).max()
)

# 재정규화 후에는 float64 유지
# 이후 행렬곱으로 코사인 유사도 계산


assert embeddings.shape == (n, 1024)
assert np.isfinite(embeddings).all()

# 파일은 새로 계산한 벡터의 백업
np.savez_compressed(
    OUTPUT_DIR / "jina_embeddings.npz",
    concept_ids=np.asarray(concept_ids),
    labels=np.asarray(labels),
    embeddings=embeddings,
)

print("임베딩 완료:", embeddings.shape)


# ==========================================
# 3. 모든 개념의 Top-10 계산
# ==========================================

# 정규화 벡터의 내적 = 코사인 유사도
# 전체 19443 x 19443 행렬을 메모리에
# 한꺼번에 만들지 않고 블록 단위로 계산

neighbors = []

for start in range(0, n, BLOCK_SIZE):
    end = min(start + BLOCK_SIZE, n)

    scores = (
        embeddings[start:end] @ embeddings.T
    )

    # 자기 자신은 이웃에서 제외
    for local_i, global_i in enumerate(
        range(start, end)
    ):
        scores[local_i, global_i] = -np.inf

    top_idx = np.argpartition(
        -scores,
        kth=TOP_K - 1,
        axis=1
    )[:, :TOP_K]

    for local_i, global_i in enumerate(
        range(start, end)
    ):
        candidates = top_idx[local_i]

        # 점수가 높은 순서대로 재정렬
        candidates = sorted(
            candidates,
            key=lambda j: (-scores[local_i, j], j)
        )

        for rank, j in enumerate(
            candidates, start=1
        ):
            short_risk = (
                len(labels[global_i].strip()) == 1
                or len(labels[j].strip()) == 1
            )

            neighbors.append((
                RUN_ID,
                concept_ids[global_i],
                concept_ids[j],
                rank,
                float(scores[local_i, j]),
                short_risk
            ))

    print(f"Top-10 계산: {end}/{n}")

assert len(neighbors) == n * TOP_K


# ==========================================
# 4. DB에 저장
# ==========================================

# 이 RUN_ID의 후보만 교체
# 이전 다른 실험이나 public 데이터는 유지
with psycopg.connect(DB_URL) as conn:
    with conn.cursor() as cur:
        cur.execute("""
            DELETE FROM dictionary_v2.embedding_neighbor
            WHERE model_id = %s
        """, (RUN_ID,))

        with cur.copy("""
            COPY dictionary_v2.embedding_neighbor (
                model_id,
                concept_id,
                neighbor_concept_id,
                neighbor_rank,
                similarity,
                short_term_risk
            )
            FROM STDIN
        """) as copy:
            for row in neighbors:
                copy.write_row(row)

    conn.commit()


# ==========================================
# 5. 기본 검증
# ==========================================

with psycopg.connect(DB_URL) as conn:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT
                COUNT(*) AS total_neighbors,
                COUNT(DISTINCT concept_id)
                    AS covered_concepts,
                COUNT(*) FILTER (
                    WHERE short_term_risk
                ) AS short_risk_rows,
                MIN(similarity) AS min_similarity,
                AVG(similarity) AS avg_similarity,
                MAX(similarity) AS max_similarity
            FROM dictionary_v2.embedding_neighbor
            WHERE model_id = %s
        """, (RUN_ID,))

        print("최종 결과:", cur.fetchone())

print("STEP 03 완료")
