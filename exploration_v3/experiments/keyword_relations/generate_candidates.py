
import argparse
import re
import unicodedata
from pathlib import Path

import numpy as np
import pandas as pd


# ============================================
# 경로 설정
# ============================================

BASE = Path(__file__).resolve().parent
RESULTS = BASE / "results"


# ============================================
# 키워드 비교용 정규화
# 기존 run_embeddings.py와 동일
# ============================================

def comparison_key(s):
    s = unicodedata.normalize("NFKC", str(s)).casefold()
    return re.sub(r"[\W_]+", "", s)


# ============================================
# 후보 생성
# ============================================

def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--input",
        default=str(RESULTS / "keyword_embeddings.npz"),
    )

    parser.add_argument(
        "--top-k",
        type=int,
        default=10,
    )

    parser.add_argument(
        "--batch-size",
        type=int,
        default=256,
    )

    parser.add_argument(
        "--output",
        default=str(RESULTS / "jina_candidates.csv"),
    )

    args = parser.parse_args()

    # ----------------------------------------
    # 1. 임베딩 파일 불러오기
    # ----------------------------------------

    with np.load(args.input, allow_pickle=False) as data:
        keywords = data["keywords"]
        embeddings = data["embeddings"]

    count = len(keywords)

    if len(embeddings) != count:
        raise ValueError("키워드 수와 임베딩 수가 다릅니다.")

    if args.top_k < 1 or args.batch_size < 1:
        raise ValueError("top-k와 batch-size는 1 이상이어야 합니다.")

    top_k = min(args.top_k, count - 1)

    if top_k < 1:
        raise ValueError("키워드가 최소 2개 필요합니다.")

    if not np.isfinite(embeddings).all():
        raise ValueError("임베딩에 비정상적인 값이 있습니다.")

    print(f"전체 키워드: {count:,}개")
    print(f"임베딩 크기: {embeddings.shape}")
    print(f"Top-K: {top_k}")

    # ----------------------------------------
    # 2. 동일 표현 제외를 위한 정규화
    # ----------------------------------------

    keyword_keys = [
        comparison_key(keyword)
        for keyword in keywords
    ]

    key_to_indices = {}

    for idx, key in enumerate(keyword_keys):
        key_to_indices.setdefault(key, []).append(idx)

    # 자기 자신뿐 아니라 정규화상 같은 표현 제외
    # 예: High School / high-school / high school

    max_excluded = max(
        len(indices)
        for indices in key_to_indices.values()
    )

    if count - max_excluded < top_k:
        raise ValueError(
            "일부 키워드에서 Top-K 후보를 충분히 찾을 수 없습니다."
        )

    # ----------------------------------------
    # 3. 배치별 유사도 계산
    # ----------------------------------------

    rows = []

    for start in range(0, count, args.batch_size):
        end = min(start + args.batch_size, count)

        scores = embeddings[start:end] @ embeddings.T

        # 자기 자신 및 동일 표현 제외
        for local_idx, global_idx in enumerate(
            range(start, end)
        ):
            key = keyword_keys[global_idx]
            excluded_indices = key_to_indices[key]

            scores[local_idx, excluded_indices] = -np.inf

        # Top-K 추출
        indices = np.argpartition(
            -scores,
            kth=top_k - 1,
            axis=1,
        )[:, :top_k]

        for local_idx, global_idx in enumerate(
            range(start, end)
        ):
            candidate_indices = indices[local_idx]

            # 유사도 높은 순서대로 정렬
            candidate_indices = sorted(
                candidate_indices,
                key=lambda idx: (
                    -float(scores[local_idx, idx]),
                    int(idx),
                ),
            )

            for rank, candidate_idx in enumerate(
                candidate_indices,
                start=1,
            ):
                rows.append({
                    "query": str(keywords[global_idx]),
                    "candidate": str(keywords[candidate_idx]),
                    "rank": rank,
                    "similarity": float(
                        scores[local_idx, candidate_idx]
                    ),
                })

        print(
            f"검색 완료: {end:,}/{count:,}",
            flush=True,
        )

    # ----------------------------------------
    # 4. 결과 저장
    # ----------------------------------------

    result = pd.DataFrame(rows)

    if len(result) != count * top_k:
        raise ValueError(
            f"후보 수 불일치: {len(result):,}건"
        )

    if result.duplicated(["query", "candidate"]).any():
        raise ValueError("중복 후보 쌍이 있습니다.")

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)

    result.to_csv(
        output,
        index=False,
        encoding="utf-8-sig",
    )

    print("\n===== 후보 생성 완료 =====")
    print(f"전체 키워드: {count:,}개")
    print(f"질의당 후보: {top_k}개")
    print(f"전체 후보: {len(result):,}건")
    print(f"저장: {output}")


if __name__ == "__main__":
    main()
