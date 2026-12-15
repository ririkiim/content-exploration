
import hashlib
from pathlib import Path

import numpy as np
import psycopg
from dotenv import load_dotenv
from psycopg.rows import dict_row
from sentence_transformers import SentenceTransformer

from importlib import import_module

load_data = import_module("01_load_data")

DATABASE_URL = load_data.DATABASE_URL
load_keywords = load_data.load_keywords
load_topics = load_data.load_topics
MODEL_NAME = "intfloat/multilingual-e5-base"
CACHE_DIR = Path(__file__).resolve().parent / ".cache" / "e5"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

CONTENT_ID = 79246
TOP_K = 5


def normalize(text):
    return " ".join(text.strip().lower().split())


def load_vocabulary(conn):
    """전체 작품의 원본 키워드 어휘와 연결 작품 수"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                keyword_normalized AS name,
                COUNT(DISTINCT content_id) AS df
            FROM content_keyword
            WHERE keyword_normalized IS NOT NULL
              AND keyword_normalized <> ''
            GROUP BY keyword_normalized
            ORDER BY keyword_normalized
            """
        )
        return cur.fetchall()


def cache_path(text, prefix):
    key = f"{MODEL_NAME}|{prefix}|{text}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return CACHE_DIR / f"{digest}.npy"


def encode_cached(model, texts, prefix):
    """캐시가 없는 텍스트만 임베딩"""
    vectors = [None] * len(texts)
    missing_indices = []
    missing_texts = []

    for i, text in enumerate(texts):
        path = cache_path(text, prefix)

        if path.exists():
            vectors[i] = np.load(path)
        else:
            missing_indices.append(i)
            missing_texts.append(f"{prefix}: {text}")

    if missing_texts:
        print(f"새 임베딩: {len(missing_texts)}개")

        encoded = model.encode(
            missing_texts,
            batch_size=32,
            normalize_embeddings=True,
            show_progress_bar=True,
        )

        for i, vector in zip(missing_indices, encoded):
            vector = np.asarray(vector, dtype=np.float32)
            vectors[i] = vector

            np.save(
                cache_path(texts[i], prefix),
                vector,
            )

    return np.stack(vectors)


def search(query_vectors, vocabulary_vectors, vocabulary, top_k):
    """정규화된 임베딩의 내적으로 코사인 유사도 계산"""
    scores = query_vectors @ vocabulary_vectors.T

    results = []

    for row in scores:
        top_indices = np.argsort(row)[::-1][:top_k]

        results.append([
            {
                "name": vocabulary[i]["name"],
                "score": float(row[i]),
                "df": vocabulary[i]["df"],
            }
            for i in top_indices
        ])

    return results


def main():
    load_dotenv()

    with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn:
        keywords = load_keywords(conn, CONTENT_ID)
        topics = load_topics(conn, CONTENT_ID)
        vocabulary = load_vocabulary(conn)

    # 원본 키워드와 실제 LLM 의미 확장 토픽만 사용
    keyword_inputs = sorted({
        normalize(k["name"])
        for k in keywords
    })

    topic_inputs = sorted({
        normalize(t["name"])
        for t in topics
        if t["prompt_version"] == "semantic-expansion-v5.2"
    })

    print(f"원본 키워드: {len(keyword_inputs)}개")
    print(f"LLM 확장 토픽: {len(topic_inputs)}개")
    print(f"검색 대상 어휘: {len(vocabulary)}개")

    model = SentenceTransformer(MODEL_NAME)

    vocabulary_texts = [v["name"] for v in vocabulary]

    vocabulary_vectors = encode_cached(
        model,
        vocabulary_texts,
        prefix="passage",
    )

    query_texts = keyword_inputs + topic_inputs

    query_vectors = encode_cached(
        model,
        query_texts,
        prefix="query",
    )

    results = search(
        query_vectors,
        vocabulary_vectors,
        vocabulary,
        TOP_K + 1,
    )

    for query, candidates in zip(query_texts, results):
        source = (
            "원본 키워드"
            if query in keyword_inputs
            else "LLM 토픽"
        )

        # 자기 자신과 정확히 일치하는 어휘는 제외
        candidates = [
            c for c in candidates
            if c["name"] != query
        ][:TOP_K]

        print(f"\n[{source}] {query}")

        for candidate in candidates:
            print(
                f"  {candidate['name']:<30} "
                f"score={candidate['score']:.4f} "
                f"df={candidate['df']}"
            )


if __name__ == "__main__":
    main()
