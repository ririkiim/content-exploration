

import argparse
import gc
import re
import time
import unicodedata
from pathlib import Path

import numpy as np
import pandas as pd
import torch
from sentence_transformers import SentenceTransformer

BASE = Path(__file__).resolve().parent
OUT = BASE / "results"
OUT.mkdir(exist_ok=True)

MODELS = {
    "e5": "intfloat/multilingual-e5-base",
    "bge": "BAAI/bge-m3",
    "qwen": "Qwen/Qwen3-Embedding-0.6B",
    "koe5": "nlpai-lab/KoE5",
    "jina": "jinaai/jina-embeddings-v5-text-small-text-matching",
}


def comparison_key(s):
    s = unicodedata.normalize("NFKC", str(s)).casefold()
    return re.sub(r"[\W_]+", "", s)


def encode(model, texts, model_name, is_query, batch_size):
    options = {}

    if model_name in ("e5", "koe5"):
        # 짧은 표현 간 의미 비교: 대칭형 E5 입력
        texts = ["query: " + t for t in texts]

    elif model_name == "qwen" and is_query:
        task = (
            "Find keywords with the same, similar, or closely related "
            "meaning across Korean and English for exploring connections "
            "between movies, TV dramas, and books."
        )
        options["prompt"] = f"Instruct: {task}\nQuery: "

    vectors = model.encode(
        texts,
        batch_size=batch_size,
        normalize_embeddings=True,
        convert_to_numpy=True,
        show_progress_bar=True,
        **options,
    )

    return vectors.astype(np.float32)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", choices=MODELS, required=True)
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument("--top-k", type=int, default=10)
    args = parser.parse_args()

    keywords = pd.read_csv(
        BASE / "all_keywords.csv", encoding="utf-8-sig"
    )["keyword"].dropna().astype(str).tolist()

    queries_df = pd.read_csv(
        BASE / "benchmark_queries.csv", encoding="utf-8-sig"
    )
    queries = queries_df["keyword"].dropna().astype(str).tolist()

    assert len(keywords) == 19442, len(keywords)
    assert len(queries) == 100, len(queries)
    assert len(set(keywords)) == len(keywords)

    device = "mps" if torch.backends.mps.is_available() else "cpu"
    model_id = MODELS[args.model]

    print(f"Model: {model_id}")
    print(f"Device: {device}")
    print(f"Keywords: {len(keywords)}, Queries: {len(queries)}")

    started = time.perf_counter()

    model = SentenceTransformer(
        model_id,
        device=device,
        trust_remote_code=(args.model == "jina"),
    )

    # 짧은 키워드이므로 긴 문맥 입력은 필요하지 않음
    model.max_seq_length = min(model.max_seq_length, 128)

    catalog_vectors = encode(
        model, keywords, args.model, False, args.batch_size
    )
    query_vectors = encode(
        model, queries, args.model, True, args.batch_size
    )

    # 각 모델 내부에서 정규화된 코사인 유사도 계산
    scores = query_vectors @ catalog_vectors.T

    keyword_keys = [comparison_key(x) for x in keywords]
    rows = []

    for i, query in enumerate(queries):
        query_key = comparison_key(query)

        # 자기 자신과 공백·구두점 등 단순 표기 변형 제외
        for j, key in enumerate(keyword_keys):
            if key == query_key:
                scores[i, j] = -np.inf

        # Top-K 순위 추출
        indices = np.argsort(-scores[i])[:args.top_k]

        for rank, j in enumerate(indices, 1):
            rows.append({
                "model": args.model,
                "query": query,
                "rank": rank,
                "candidate": keywords[j],
                "similarity": float(scores[i, j]),
            })

    output = OUT / f"{args.model}_top10.csv"
    pd.DataFrame(rows).to_csv(
        output, index=False, encoding="utf-8-sig"
    )

    elapsed = time.perf_counter() - started

    print(f"Saved: {output}")
    print(f"Pairs: {len(rows)}")
    print(f"Elapsed: {elapsed:.1f}s")

    del model, catalog_vectors, query_vectors, scores
    gc.collect()

    if device == "mps":
        torch.mps.empty_cache()


if __name__ == "__main__":
    main()
