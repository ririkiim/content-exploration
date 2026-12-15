
import hashlib
import random
import re
import unicodedata
from pathlib import Path

import pandas as pd

BASE = Path(__file__).resolve().parent
RESULTS = BASE / "results"
SEED = 42

FILES = {
    "e5": "e5_top10.csv",
    "bge": "bge_top10.csv",
    "jina": "jina_top10.csv",
    "koe5": "koe5_top10.csv",
    "qwen": "qwen_top10.csv",
    "qwen_custom": "qwen_custom_top10.csv",
}


def comparison_key(value):
    value = unicodedata.normalize("NFKC", str(value)).casefold()
    return re.sub(r"[\W_]+", "", value)


def main():
    frames = []

    for model_name, filename in FILES.items():
        path = RESULTS / filename

        if not path.exists():
            raise FileNotFoundError(path)

        df = pd.read_csv(path, encoding="utf-8-sig")

        required = {"query", "candidate", "rank", "similarity"}
        if not required.issubset(df.columns):
            raise ValueError(f"{filename}: missing columns")

        if len(df) != 1000 or df["query"].nunique() != 100:
            raise ValueError(f"{filename}: unexpected rows/queries")

        if df.duplicated(["query", "candidate"]).any():
            raise ValueError(f"{filename}: duplicate candidates")

        df = df[["query", "candidate", "rank", "similarity"]].copy()
        df["model"] = model_name
        frames.append(df)

        print(f"{model_name}: {len(df)} rows")

    all_results = pd.concat(frames, ignore_index=True)

    # 확인: 6개 실행 결과의 질의 집합이 동일한가?
    expected = set(frames[0]["query"])
    for name, df in zip(FILES, frames):
        if set(df["query"]) != expected:
            raise ValueError(f"{name}: query set mismatch")

    # 표기 정규화 키 생성
    all_results["query_key"] = all_results["query"].map(comparison_key)
    all_results["candidate_key"] = all_results["candidate"].map(
        comparison_key
    )

    # 자기 자신과 정규화 키가 동일한 후보 제거
    all_results = all_results[
        all_results["query_key"] != all_results["candidate_key"]
    ].copy()

    # 모델별 검색 결과 보존
    all_results.to_csv(
        RESULTS / "pooled_candidates.csv",
        index=False,
        encoding="utf-8-sig",
    )

    # query + candidate 기준 중복 제거
    judge = all_results[
        ["query", "candidate"]
    ].drop_duplicates().copy()

    # 모델의 순위와 무관한 재현 가능한 무작위 순서
    rng = random.Random(SEED)
    rows = judge.to_dict("records")
    rng.shuffle(rows)

    judge = pd.DataFrame(rows)

    # 판정 결과를 원래 후보와 연결할 식별자
    judge["pair_id"] = [
        hashlib.sha256(
            (r["query"] + "\x1f" + r["candidate"]).encode("utf-8")
        ).hexdigest()[:16]
        for _, r in judge.iterrows()
    ]

    judge = judge[["pair_id", "query", "candidate"]]

    judge.to_csv(
        RESULTS / "judge_input.csv",
        index=False,
        encoding="utf-8-sig",
    )

    print("\n=== Pooling summary ===")
    print(f"Total model results: {len(all_results):,}")
    print(f"Unique pairs: {len(judge):,}")
    print(f"Unique queries: {judge['query'].nunique()}")
    print(
        "Average candidates/query: "
        f"{len(judge) / judge['query'].nunique():.2f}"
    )

    print("\nSaved:")
    print("  results/pooled_candidates.csv")
    print("  results/judge_input.csv")


if __name__ == "__main__":
    main()
