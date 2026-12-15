"""BGE-M3 기반 토픽 검색 전용 사전 벡터 생성.

- 기존 Jina 사전의 concept_id 및 label 재사용
- 기존 Jina 벡터 변경 없음
- BGE-M3 dense embedding 별도 생성
- 모델 및 입력 데이터 버전 기록
- DB 변경 및 LLM API 호출 없음
"""

import argparse
import hashlib
import json
import time

from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import torch

from sentence_transformers import SentenceTransformer


MODEL_ID = "BAAI/bge-m3"

MODEL_RUN_ID = "bge_m3_dense_1024_len128_v1"

MAX_LENGTH = 128

DEFAULT_BATCH_SIZE = 32

SOURCE_PATH = Path(
    "exploration_v3/01_dictionary/"
    "outputs/step03/jina_embeddings.npz"
)

OUTPUT_DIR = Path(
    "data/enrichment/enrichment_v2/"
    "embeddings/bge_m3_dense_1024_len128_v1"
)


# ==========================================
# 01. 해시 및 파일 저장
# ==========================================

def file_sha256(path):

    h = hashlib.sha256()

    with path.open("rb") as f:

        for chunk in iter(
            lambda: f.read(1024 * 1024),
            b"",
        ):

            h.update(chunk)

    return h.hexdigest()


def write_json(path, data):

    temp = path.with_suffix(".json.tmp")

    temp.write_text(
        json.dumps(
            data,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        ),
        encoding="utf-8",
    )

    temp.replace(path)


# ==========================================
# 02. 기존 사전 라벨 로드
# ==========================================

def load_dictionary(path):

    if not path.exists():
        raise FileNotFoundError(path)

    with np.load(
        path,
        allow_pickle=False,
    ) as data:

        concept_ids = data["concept_ids"].astype(str)

        labels = data["labels"].astype(str)

    if concept_ids.ndim != 1 or labels.ndim != 1:

        raise ValueError("사전 배열 형식 오류")

    if len(concept_ids) != len(labels):

        raise ValueError("ID와 라벨 개수 불일치")

    if len(set(concept_ids)) != len(concept_ids):

        raise ValueError("concept_id 중복")

    if not len(labels):

        raise ValueError("빈 사전")

    if any(not x.strip() for x in labels):

        raise ValueError("빈 라벨 존재")

    return concept_ids, labels


# ==========================================
# 03. 실행 환경 선택
# ==========================================

def select_device(device):

    if device != "auto":
        return device

    if torch.backends.mps.is_available():
        return "mps"

    if torch.cuda.is_available():
        return "cuda"

    return "cpu"


# ==========================================
# 04. BGE 임베딩 생성
# ==========================================

def build_embeddings(
    labels,
    device,
    batch_size,
    revision=None,
):

    print("\n=== BGE-M3 모델 로딩 ===")

    started = time.perf_counter()

    model = SentenceTransformer(
        MODEL_ID,
        revision=revision,
        device=device,
        model_kwargs={
            "torch_dtype": torch.float32,
        },
    )

    model.max_seq_length = MAX_LENGTH

    model.eval()

    load_seconds = (
        time.perf_counter() - started
    )

    # 실제 로드된 모델 revision 확인
    transformer = model[0]

    resolved_revision = getattr(
        transformer.auto_model.config,
        "_commit_hash",
        None,
    )

    print("모델:", MODEL_ID)

    print("Revision:", resolved_revision)

    print("Device:", device)

    print("Batch size:", batch_size)

    print("Max length:", MAX_LENGTH)

    print(
        "모델 로딩:",
        round(load_seconds, 3),
        "초",
    )

    # 동일한 라벨은 한 번만 임베딩한다.
    unique_labels, inverse = np.unique(
        labels,
        return_inverse=True,
    )

    print("\n=== 사전 임베딩 생성 ===")

    print("전체 개념:", len(labels))

    print("고유 라벨:", len(unique_labels))

    started = time.perf_counter()

    with torch.inference_mode():

        vectors = model.encode(

            unique_labels.tolist(),

            batch_size=batch_size,

            normalize_embeddings=True,

            convert_to_numpy=True,

            show_progress_bar=True,
        )

    if device == "mps":
        torch.mps.synchronize()

    elif device == "cuda":
        torch.cuda.synchronize()

    elapsed = time.perf_counter() - started

    vectors = np.asarray(
        vectors,
        dtype=np.float32,
    )

    if vectors.shape != (
        len(unique_labels),
        1024,
    ):

        raise ValueError(
            f"임베딩 shape 오류: {vectors.shape}"
        )

    if not np.isfinite(vectors).all():

        raise ValueError(
            "NaN 또는 Inf 임베딩 발견"
        )

    norms = np.linalg.norm(
        vectors.astype(np.float64),
        axis=1,
        keepdims=True,
    )

    if np.any(norms == 0):

        raise ValueError("영벡터 발견")

    vectors = (
        vectors / norms
    ).astype(np.float32)

    # 기존 concept_id 순서 복원
    embeddings = vectors[inverse]

    final_norms = np.linalg.norm(
        embeddings.astype(np.float64),
        axis=1,
    )

    stats = {

        "model_id": MODEL_ID,

        "model_run_id": MODEL_RUN_ID,

        "requested_revision": revision,

        "resolved_revision": (
            resolved_revision
        ),

        "device": device,

        "embedding_dimension": 1024,

        "embedding_dtype": "float32",

        "embedding_type": "dense",

        "normalize_embeddings": True,

        "max_seq_length": MAX_LENGTH,

        "batch_size": batch_size,

        "unique_labels": len(unique_labels),

        "load_seconds": round(
            load_seconds, 3
        ),

        "embedding_seconds": round(
            elapsed, 3
        ),

        "labels_per_second": round(
            len(unique_labels) / elapsed,
            3,
        ),

        "norm_min": float(
            final_norms.min()
        ),

        "norm_mean": float(
            final_norms.mean()
        ),

        "norm_max": float(
            final_norms.max()
        ),
    }

    return embeddings, stats


# ==========================================
# 05. 실행
# ==========================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--source",
        type=Path,
        default=SOURCE_PATH,
    )

    parser.add_argument(
        "--output-dir",
        type=Path,
        default=OUTPUT_DIR,
    )

    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
    )

    parser.add_argument(
        "--device",
        choices=[
            "auto", "mps", "cpu", "cuda"
        ],
        default="auto",
    )

    parser.add_argument(
        "--revision",
        default=None,
    )

    parser.add_argument(
        "--run",
        action="store_true",
    )

    args = parser.parse_args()

    if args.batch_size < 1:

        raise ValueError(
            "batch-size는 1 이상이어야 함"
        )

    device = select_device(
        args.device
    )

    concept_ids, labels = load_dictionary(
        args.source
    )

    source_hash = file_sha256(
        args.source
    )

    vector_path = (
        args.output_dir
        / "bge_embeddings.npz"
    )

    metadata_path = (
        args.output_dir
        / "metadata.json"
    )

    print("=== BGE-M3 사전 벡터 구축 ===")

    print("원본:", args.source)

    print("원본 SHA256:", source_hash)

    print("전체 개념:", len(concept_ids))

    print("고유 라벨:", len(set(labels)))

    print("저장 위치:", vector_path)

    # 기존 생성 결과 덮어쓰기 방지
    if vector_path.exists() or metadata_path.exists():

        if not (
            vector_path.exists()
            and metadata_path.exists()
        ):

            raise ValueError(
                "기존 결과 파일이 불완전함. "
                "새 output-dir을 지정하세요."
            )

        metadata = json.loads(
            metadata_path.read_text(
                encoding="utf-8"
            )
        )

        if (

            metadata["source_sha256"]
            != source_hash

            or metadata["model_run_id"]
            != MODEL_RUN_ID

            or metadata["model_id"]
            != MODEL_ID

            or metadata["max_seq_length"]
            != MAX_LENGTH

            or metadata["requested_revision"]
            != args.revision

        ):

            raise ValueError(
                "기존 결과와 입력 또는 설정이 다름. "
                "새 output-dir을 지정하세요."
            )

        if (
            metadata["vector_sha256"]
            != file_sha256(vector_path)
        ):

            raise ValueError(
                "기존 벡터 해시 불일치"
            )

        print("\n[SKIP] 기존 BGE 벡터 재사용")

        print(
            json.dumps(
                metadata,
                ensure_ascii=False,
                indent=2,
            )
        )

        return

    if not args.run:

        print("\n[DRY RUN]")

        print("모델 로딩 없음")

        print("벡터 생성 없음")

        print("DB 변경 없음")

        return

    embeddings, stats = build_embeddings(

        labels=labels,

        device=device,

        batch_size=args.batch_size,

        revision=args.revision,
    )

    # 생성 중 원본 사전이 변경되었는지 확인
    if file_sha256(args.source) != source_hash:

        raise ValueError(
            "실행 중 원본 사전이 변경됨"
        )

    args.output_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    if vector_path.exists() or metadata_path.exists():

        raise ValueError(
            "다른 실행 결과가 존재함"
        )

    temp_path = (
        args.output_dir
        / "bge_embeddings.tmp.npz"
    )

    np.savez_compressed(

        temp_path,

        concept_ids=concept_ids,

        labels=labels,

        embeddings=embeddings,
    )

    temp_path.replace(vector_path)

    metadata = {

        **stats,

        "created_at": datetime.now(
            timezone.utc
        ).isoformat(),

        "source_path": str(args.source),

        "source_sha256": source_hash,

        "vector_path": str(vector_path),

        "vector_sha256": file_sha256(
            vector_path
        ),

        "total_concepts": len(concept_ids),

        "embedding_shape": list(
            embeddings.shape
        ),

        "file_size_bytes": (
            vector_path.stat().st_size
        ),
    }

    write_json(
        metadata_path,
        metadata,
    )

    print("\n=== BGE-M3 임베딩 구축 완료 ===")

    print(
        json.dumps(
            metadata,
            ensure_ascii=False,
            indent=2,
        )
    )

    print("\n기존 Jina 벡터 변경 없음")

    print("DB 변경 없음")

    print("LLM API 호출 없음")


if __name__ == "__main__":
    main()