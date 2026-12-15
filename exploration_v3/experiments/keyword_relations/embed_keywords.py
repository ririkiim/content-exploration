
import argparse
from pathlib import Path

import numpy as np
import pandas as pd
import torch
from sentence_transformers import SentenceTransformer


BASE = Path(__file__).resolve().parent
RESULTS = BASE / "results"

MODEL_ID = "jinaai/jina-embeddings-v5-text-small-text-matching"


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument("--input", required=True)
    parser.add_argument("--column", default="keyword")
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument(
        "--output",
        default=str(RESULTS / "keyword_embeddings.npz"),
    )

    args = parser.parse_args()

    df = pd.read_csv(args.input, encoding="utf-8-sig")

    if args.column not in df.columns:
        raise ValueError(
            f"키워드 컬럼이 없습니다: {args.column}"
        )

    keywords = (
        df[args.column]
        .dropna()
        .astype(str)
        .str.strip()
    )

    keywords = (
        keywords[keywords.ne("")]
        .drop_duplicates()
        .tolist()
    )

    print(f"키워드 수: {len(keywords):,}")

    if not keywords:
        raise ValueError("임베딩할 키워드가 없습니다.")

    device = (
        "mps" if torch.backends.mps.is_available()
        else "cpu"
    )

    print(f"장치: {device}")
    print(f"모델: {MODEL_ID}")

    model = SentenceTransformer(
        MODEL_ID,
        device=device,
        trust_remote_code=True,
    )

    model.max_seq_length = min(model.max_seq_length, 128)

    embeddings = model.encode(
        keywords,
        batch_size=args.batch_size,
        normalize_embeddings=True,
        convert_to_numpy=True,
        show_progress_bar=True,
    )

    embeddings = np.asarray(embeddings, dtype=np.float32)

    if not np.isfinite(embeddings).all():
        raise ValueError("임베딩에 비정상 값이 있습니다.")

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)

    np.savez(
        output,
        keywords=np.asarray(keywords, dtype=str),
        embeddings=embeddings,
    )

    print(f"임베딩 shape: {embeddings.shape}")
    print(f"저장 완료: {output}")


if __name__ == "__main__":
    main()
