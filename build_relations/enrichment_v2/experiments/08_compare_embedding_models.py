"""토픽 검색용 임베딩 모델 비교.

- 기존 285개 LLM 판정 결과 재사용
- 동일 후보 집합에서 모델별 순위 및 구분력 비교
- A: 토픽 이름
- B: Anchor별 최대 유사도
- 기존 사전 및 임베딩 파일 변경 없음
- GPT API 호출 없음
"""

import argparse
import gc
import hashlib
import json
import time

from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import torch

from scipy.stats import spearmanr
from sklearn.metrics import roc_auc_score, ndcg_score
from sentence_transformers import SentenceTransformer


BASE_DIR = Path(
    "data/enrichment/enrichment_v2/"
    "experiments/search_modes"
)

OUTPUT_DIR = Path(
    "data/enrichment/enrichment_v2/"
    "experiments/embedding_models"
)

MODELS = {
    "jina_matching": (
        "jinaai/jina-embeddings-v5-text-small-text-matching"
    ),
    "jina_retrieval": (
        "jinaai/jina-embeddings-v5-text-small-retrieval"
    ),
    "bge_m3": "BAAI/bge-m3",
}

MAX_LENGTH = 128
BATCH_SIZE = 16


# ==========================================
# 01. 기존 평가 결과 로드
# ==========================================

def load_data(content_id, review_file=None):

    if review_file:
        path = Path(review_file)
    else:
        files = sorted(
            (BASE_DIR / str(content_id)).glob(
                "*/top_10/*/llm_review/*/reviewed.csv"
            )
        )

        if len(files) != 1:
            raise ValueError(
                f"reviewed.csv {len(files)}개 발견. "
                "--review-file 지정 필요"
            )

        path = files[0]

    experiment_dir = path.parents[2]

    comparison_path = (
        experiment_dir / "comparison.json"
    )

    key_path = experiment_dir / "review_key.json"

    df = pd.read_csv(
        path,
        keep_default_na=False,
    )

    required = {
        "review_id",
        "topic",
        "context",
        "candidate_label",
        "relevance",
    }

    if not required.issubset(df.columns):
        raise ValueError("평가 CSV 컬럼 오류")

    if not df["review_id"].is_unique:
        raise ValueError("중복 review_id")

    df["relevance"] = pd.to_numeric(
        df["relevance"],
        errors="raise",
    )

    if not df["relevance"].isin([0, 1, 2]).all():
        raise ValueError("잘못된 평가 점수")

    comparison = json.loads(
        comparison_path.read_text(
            encoding="utf-8"
        )
    )

    review_key = json.loads(
        key_path.read_text(
            encoding="utf-8"
        )
    )

    key_df = pd.DataFrame(review_key)

    if not key_df["review_id"].is_unique:
        raise ValueError("review_key 중복 ID")

    if set(df["review_id"]) != set(key_df["review_id"]):
        raise ValueError("평가 ID 불일치")

    df = df.merge(
        key_df[
            [
                "review_id",
                "topic_index",
                "concept_id",
            ]
        ],
        on="review_id",
        validate="one_to_one",
    )

    topic_map = {
        row["topic_index"]: row
        for row in comparison["results"]
    }

    for row in df.itertuples():

        original = topic_map[row.topic_index]

        if row.topic != original["topic"]:
            raise ValueError("토픽 이름 불일치")

    print("평가 파일:", path)
    print("평가 후보:", len(df))
    print("토픽 수:", df["topic_index"].nunique())
    print("평가 분포:")
    print(df["relevance"].value_counts().sort_index())

    return df, topic_map, path


# ==========================================
# 02. Anchor 로드
# ==========================================

def get_anchors(topic):

    result = []

    for anchor in topic.get("anchors", []):

        if isinstance(anchor, str):
            text = anchor

        elif isinstance(anchor, dict):
            text = (
                anchor.get("normalized_name")
                or anchor.get("original_name")
                or anchor.get("name")
            )
        else:
            raise ValueError("Anchor 형식 오류")

        if not isinstance(text, str):
            raise ValueError("Anchor 명칭 오류")

        if text.strip():
            result.append(text.strip())

    return list(dict.fromkeys(result))


# ==========================================
# 03. 모델 임베딩
# ==========================================

def encode(
    model,
    texts,
    model_key,
    role,
):

    texts = list(dict.fromkeys(texts))

    if not texts:
        return {}

    kwargs = {
        "batch_size": BATCH_SIZE,
        "normalize_embeddings": True,
        "convert_to_numpy": True,
        "show_progress_bar": True,
    }

    # Retrieval 모델의 비대칭 검색 설정
    if model_key == "jina_retrieval":

        kwargs["prompt_name"] = (
            "query"
            if role == "query"
            else "document"
        )

    vectors = model.encode(
        texts,
        **kwargs,
    )

    vectors = np.asarray(
        vectors,
        dtype=np.float64,
    )

    if not np.isfinite(vectors).all():
        raise ValueError("비정상 임베딩 값")

    norms = np.linalg.norm(
        vectors,
        axis=1,
        keepdims=True,
    )

    if np.any(norms == 0):
        raise ValueError("영벡터 발견")

    vectors = vectors / norms

    return dict(zip(texts, vectors))


# ==========================================
# 04. 평가 지표
# ==========================================

def calculate_metrics(df, score_column):

    auc_values = []
    spearman_values = []
    ndcg_values = []
    strict_values = []
    relaxed_values = []

    # 토픽별로 평가 후 평균
    # 서로 다른 토픽의 유사도를 직접 비교하지 않는다.

    for _, group in df.groupby("topic_index"):

        group = group.dropna(
            subset=[score_column]
        )

        if group.empty:
            continue

        labels = group["relevance"].to_numpy()

        scores = group[score_column].to_numpy()

        # 2점 vs 0점 구분 능력
        mask = np.isin(labels, [0, 2])

        binary = labels[mask] == 2

        if len(np.unique(binary)) == 2:

            auc_values.append(
                roc_auc_score(
                    binary,
                    scores[mask],
                )
            )

        # 0/1/2점과 유사도 순위 상관관계
        if (
            len(np.unique(labels)) > 1
            and len(np.unique(scores)) > 1
        ):

            corr = spearmanr(
                labels,
                scores,
            ).statistic

            if np.isfinite(corr):
                spearman_values.append(corr)

        # 좋은 후보가 상위에 배치되는지
        if len(labels) >= 2 and labels.max() > 0:

            ndcg_values.append(
                ndcg_score(
                    [labels],
                    [scores],
                    k=10,
                )
            )

        top = group.sort_values(
            [score_column, "concept_id"],
            ascending=[False, True],
        ).head(10)

        strict_values.append(
            (top["relevance"] == 2).mean()
        )

        relaxed_values.append(
            (top["relevance"] >= 1).mean()
        )

    def mean(values):
        return float(np.mean(values)) if values else None

    return {
        "auc_2_vs_0": mean(auc_values),

        "auc_valid_topics": len(auc_values),

        "spearman": mean(spearman_values),

        "spearman_valid_topics": len(
            spearman_values
        ),

        "ndcg_at_10": mean(ndcg_values),

        "ndcg_valid_topics": len(ndcg_values),

        "pooled_strict_p10": mean(strict_values),

        "pooled_relaxed_p10": mean(relaxed_values),

        "evaluated_topics": len(strict_values),
    }


# ==========================================
# 05. RRF 결합
# ==========================================

def add_rrf(df, k=60):

    df = df.copy()

    df["rrf_ab"] = np.nan

    for _, group in df.groupby("topic_index"):

        scores = pd.Series(
            0.0,
            index=group.index,
        )

        for column in ("score_a", "score_b"):

            ranked = group.dropna(
                subset=[column]
            ).sort_values(
                [column, "concept_id"],
                ascending=[False, True],
            ).head(10)

            for rank, idx in enumerate(
                ranked.index,
                start=1,
            ):

                scores.loc[idx] += (
                    1.0 / (k + rank)
                )

        df.loc[
            scores.index,
            "rrf_ab"
        ] = scores

    return df


# ==========================================
# 06. 모델 하나 실행
# ==========================================

def evaluate_model(
    model_key,
    df,
    topic_map,
    device,
    output_dir,
):

    model_id = MODELS[model_key]

    print("\n" + "=" * 60)
    print("모델:", model_id)
    print("Device:", device)

    load_started = time.perf_counter()

    model = SentenceTransformer(
        model_id,
        device=device,
        model_kwargs={
            "torch_dtype": torch.float32,
        },
    )

    model.max_seq_length = MAX_LENGTH
    model.eval()

    load_seconds = (
        time.perf_counter() - load_started
    )

    # A 검색어와 B Anchor를 함께 모은다.
    queries = []

    anchors_by_topic = {}

    for index, topic in topic_map.items():

        queries.append(topic["topic"])

        anchors = get_anchors(topic)

        anchors_by_topic[index] = anchors

        queries.extend(anchors)

    candidates = (
        df["candidate_label"]
        .drop_duplicates()
        .tolist()
    )

    started = time.perf_counter()

    query_vectors = encode(
        model,
        queries,
        model_key,
        "query",
    )

    candidate_vectors = encode(
        model,
        candidates,
        model_key,
        "document",
    )

    if device == "mps":
        torch.mps.synchronize()

    embedding_seconds = (
        time.perf_counter() - started
    )

    evaluated = df.copy()

    score_a = []
    score_b = []
    matched_anchors = []

    for row in evaluated.itertuples():

        candidate_vector = (
            candidate_vectors[
                row.candidate_label
            ]
        )

        # A: 토픽 이름
        score_a.append(
            float(
                query_vectors[row.topic]
                @ candidate_vector
            )
        )

        # B: Anchor 중 최대 유사도
        anchors = anchors_by_topic[
            row.topic_index
        ]

        if anchors:

            similarities = [

                float(
                    query_vectors[anchor]
                    @ candidate_vector
                )

                for anchor in anchors
            ]

            best = int(
                np.argmax(similarities)
            )

            score_b.append(
                similarities[best]
            )

            matched_anchors.append(
                anchors[best]
            )

        else:

            score_b.append(np.nan)

            matched_anchors.append(None)

    evaluated["score_a"] = score_a
    evaluated["score_b"] = score_b

    evaluated["matched_anchor"] = (
        matched_anchors
    )

    evaluated = add_rrf(evaluated)

    metrics = {}

    for name, column in (
        ("A", "score_a"),
        ("B", "score_b"),
        ("RRF_AB", "rrf_ab"),
    ):

        metrics[name] = calculate_metrics(
            evaluated,
            column,
        )

    summary = {
        "model": model_key,

        "model_id": model_id,

        "device": device,

        "embedding_dimension": int(
            next(iter(query_vectors.values())).size
        ),

        "max_seq_length": MAX_LENGTH,

        "batch_size": BATCH_SIZE,

        "load_seconds": round(load_seconds, 3),

        "embedding_seconds": round(
            embedding_seconds,
            3,
        ),

        "unique_queries": len(query_vectors),

        "unique_candidates": len(
            candidate_vectors
        ),

        "evaluated_pairs": len(evaluated),

        "metrics": metrics,
    }

    evaluated.to_csv(
        output_dir / f"{model_key}_scores.csv",
        index=False,
        encoding="utf-8-sig",
    )

    print(json.dumps(
        summary,
        ensure_ascii=False,
        indent=2,
    ))

    # 다음 모델을 위한 메모리 해제
    del model
    del query_vectors
    del candidate_vectors

    gc.collect()

    if device == "mps":
        torch.mps.empty_cache()

    elif device == "cuda":
        torch.cuda.empty_cache()

    return summary


# ==========================================
# 07. 실행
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

    parser.add_argument(
        "--models",
        nargs="+",
        choices=list(MODELS),
        default=list(MODELS),
    )

    parser.add_argument(
        "--device",
        choices=["auto", "mps", "cpu", "cuda"],
        default="auto",
    )

    args = parser.parse_args()

    if args.device == "auto":

        if torch.backends.mps.is_available():
            device = "mps"

        elif torch.cuda.is_available():
            device = "cuda"

        else:
            device = "cpu"

    else:
        device = args.device

    df, topic_map, review_path = load_data(
        args.content_id,
        args.review_file,
    )

    run_id = datetime.now(
        timezone.utc
    ).strftime("%Y%m%dT%H%M%S%fZ")

    output_dir = (
        OUTPUT_DIR
        / str(args.content_id)
        / run_id
    )

    output_dir.mkdir(
        parents=True,
        exist_ok=False,
    )

    summary = {
        "content_id": args.content_id,

        "review_file": str(review_path),

        "review_file_sha256": hashlib.sha256(
            review_path.read_bytes()
        ).hexdigest(),

        "evaluation_scope": (
            "existing_judged_candidate_pool"
        ),

        "human_verified": False,

        "rrf_k": 60,

        "rrf_depth_per_method": 10,

        "results": [],

        "errors": [],
    }

    summary_path = output_dir / "summary.json"

    for model_key in args.models:

        try:

            result = evaluate_model(
                model_key,
                df,
                topic_map,
                device,
                output_dir,
            )

            summary["results"].append(result)

        except Exception as error:

            print(
                f"[FAILED] {model_key}: "
                f"{type(error).__name__}: {error}"
            )

            summary["errors"].append({
                "model": model_key,
                "error": str(error),
            })

        finally:

            gc.collect()

            if device == "mps":
                torch.mps.empty_cache()

            summary_path.write_text(
                json.dumps(
                    summary,
                    ensure_ascii=False,
                    indent=2,
                    allow_nan=False,
                ),
                encoding="utf-8",
            )

    print("\n=== 최종 모델 비교 ===")

    rows = []

    for result in summary["results"]:

        for method, metrics in (
            result["metrics"].items()
        ):

            rows.append({

                "model": result["model"],

                "method": method,

                "AUC": metrics["auc_2_vs_0"],

                "Spearman": metrics["spearman"],

                "nDCG@10": metrics["ndcg_at_10"],

                "Strict P@10": (
                    metrics["pooled_strict_p10"]
                ),

                "Relaxed P@10": (
                    metrics["pooled_relaxed_p10"]
                ),

                "embedding_sec": (
                    result["embedding_seconds"]
                ),
            })

    if rows:

        table = pd.DataFrame(rows)

        print(
            table.round(4).to_string(
                index=False
            )
        )

        table.to_csv(
            output_dir / "model_comparison.csv",
            index=False,
        )

    print("\n저장 위치:", output_dir)
    print("DB 변경 없음")
    print("기존 사전 벡터 변경 없음")
    print("GPT API 호출 없음")

    if summary["errors"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()