import csv
import hashlib
import json
import os

from collections import Counter
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path

import numpy as np
import psycopg
import torch

from dotenv import load_dotenv
from sentence_transformers import SentenceTransformer


# =====================================================
# 1. 실행 설정
# =====================================================

ROOT = Path(__file__).resolve().parents[2]

load_dotenv(ROOT / ".env")

DB_URL = os.environ["DATABASE_URL"]

MODEL_ID = (
    "jinaai/"
    "jina-embeddings-v5-text-small-text-matching"
)

MODEL_REVISION = (
    "69890c317b81d4e1f412e66ebe68b6ebf9534d24"
)

DIMENSION = 1024
MAX_LENGTH = 128
BATCH_SIZE = 16

TOP_K = 30
BLOCK_SIZE = 256

SAMPLE_SIZE = 200
SAMPLE_SEED = 20261128
COMPATIBILITY_THRESHOLD = 0.999

ROLE_RULE_VERSION = "book-expansion-role-v1"

RULE_VERSION = "book-jina-expansion-v1"

OLD_VECTOR_PATH = (
    ROOT
    / "exploration_v3"
    / "01_dictionary"
    / "outputs"
    / "step03"
    / "jina_embeddings.npz"
)

RUN_ID = datetime.now(
    timezone.utc
).strftime("%Y%m%dT%H%M%S%fZ")

OUTPUT_DIR = (
    ROOT
    / "build_catalogue"
    / "book_ingestion"
    / "results"
    / "08_8_jina_expansion"
    / RUN_ID
)


# =====================================================
# 2. 공통 함수
# =====================================================

def sha256_file(path):

    h = hashlib.sha256()

    with path.open("rb") as f:

        for block in iter(
            lambda: f.read(1024 * 1024),
            b""
        ):
            h.update(block)

    return h.hexdigest()


def candidate_id(label):

    digest = hashlib.sha256(
        label.encode("utf-8")
    ).hexdigest()

    # 실제 concept_id가 아닌 확장 후보 식별자
    return f"BOOK_CAND_{digest}"


def normalize_vectors(vectors):

    vectors = np.asarray(
        vectors,
        dtype=np.float64
    )

    if vectors.ndim != 2:
        raise ValueError("벡터 차원 오류")

    if vectors.shape[1] != DIMENSION:
        raise ValueError("임베딩 dimension 불일치")

    if not np.isfinite(vectors).all():
        raise ValueError("비정상 임베딩 발견")

    norms = np.linalg.norm(
        vectors,
        axis=1,
        keepdims=True
    )

    if not np.isfinite(norms).all():
        raise ValueError("비정상 벡터 길이")

    if (norms <= 1e-12).any():
        raise ValueError("길이 0인 벡터 발견")

    return vectors / norms


# =====================================================
# 3. 기존 개념 및 신규 후보 읽기
# =====================================================

def load_inputs():

    with psycopg.connect(DB_URL) as conn:

        with conn.cursor() as cur:

            cur.execute("""
                SET TRANSACTION
                    ISOLATION LEVEL REPEATABLE READ
                    READ ONLY
            """)

            cur.execute("""
                SELECT current_database()
            """)

            if cur.fetchone()[0] != "content_exploration":
                raise RuntimeError("대상 DB 오류")

            cur.execute("""
                SELECT
                    c.concept_id,
                    c.concept_label,
                    r.search_role,
                    r.short_term_risk

                FROM dictionary_v2.concept c

                JOIN dictionary_v2.concept_role_v3 r
                    USING (concept_id)

                WHERE c.concept_status = 'SEED'

                ORDER BY c.concept_id COLLATE "C"
            """)

            old_rows = cur.fetchall()

            cur.execute("""
                SELECT COUNT(*)

                FROM dictionary_v2.concept

                WHERE concept_status = 'SEED'
            """)

            old_count = cur.fetchone()[0]

            if len(old_rows) != old_count:
                raise ValueError("기존 개념 역할 누락")

            cur.execute("""
                SELECT
                    keyword_normalized,
                    role_hint,
                    retained_df,
                    retained_links,
                    embedding_priority,
                    long_phrase_risk,
                    lexical_short_term_risk

                FROM
                    dictionary_v2.book_term_expansion_role_v1

                WHERE embedding_eligible IS TRUE

                  AND role_rule_version = %s

                  AND new_concept_accepted IS FALSE

                  AND graph_export_eligible IS FALSE

                ORDER BY
                    keyword_normalized COLLATE "C"
            """, (ROLE_RULE_VERSION,))

            new_rows = cur.fetchall()

    if not old_rows:
        raise RuntimeError("기존 개념 없음")

    if not new_rows:
        raise RuntimeError(
            "신규 임베딩 후보 없음: 08_7 확인"
        )

    return old_rows, new_rows


# =====================================================
# 4. 통합 노드 목록
# =====================================================

def build_nodes(old_rows, new_rows):

    nodes = []

    for cid, label, role, short_risk in old_rows:

        nodes.append({

            "node_id": cid,

            "label": label,

            "node_type": "EXISTING",

            "role_hint": role,

            "retained_df": None,

            "retained_links": None,

            "embedding_priority": None,

            "long_phrase_risk": None,

            "lexical_short_term_risk": short_risk,

        })

    for row in new_rows:

        (
            label,
            role,
            df,
            links,
            priority,
            phrase_risk,
            short_risk,
        ) = row

        nodes.append({

            "node_id": candidate_id(label),

            "label": label,

            "node_type": "BOOK_CANDIDATE",

            "role_hint": role,

            "retained_df": int(df),

            "retained_links": int(links),

            "embedding_priority": int(priority),

            "long_phrase_risk": phrase_risk,

            "lexical_short_term_risk": short_risk,

        })

    ids = [n["node_id"] for n in nodes]

    if len(ids) != len(set(ids)):
        raise ValueError("노드 식별자 중복")

    if any(
        not n["label"]
        or not n["label"].strip()
        for n in nodes
    ):
        raise ValueError("빈 개념 라벨")

    old_labels = {
        n["label"]
        for n in nodes
        if n["node_type"] == "EXISTING"
    }

    new_labels = {
        n["label"]
        for n in nodes
        if n["node_type"] == "BOOK_CANDIDATE"
    }

    if len(new_labels) != len(new_rows):
        raise ValueError("신규 후보 라벨 중복")

    overlap = old_labels & new_labels

    if overlap:
        raise ValueError(
            f"기존-신규 라벨 중복: {sorted(overlap)[:20]}"
        )

    return nodes


# =====================================================
# 5. 모델 로드 및 임베딩
# =====================================================

def load_model():

    device = (
        "mps"
        if torch.backends.mps.is_available()
        else "cpu"
    )

    print("Device:", device)
    print("Model:", MODEL_ID)
    print("Revision:", MODEL_REVISION)

    model = SentenceTransformer(

        MODEL_ID,

        revision=MODEL_REVISION,

        local_files_only=True,

        trust_remote_code=True,

        device=device,

    )

    model.max_seq_length = min(
        model.max_seq_length,
        MAX_LENGTH
    )

    if model.max_seq_length != MAX_LENGTH:
        raise ValueError("최대 입력 길이 불일치")

    return model, device


def encode_labels(model, labels):

    vectors = model.encode(

        labels,

        batch_size=BATCH_SIZE,

        normalize_embeddings=True,

        convert_to_numpy=True,

        show_progress_bar=True,

    )

    # 기존 STEP03의 float32 -> float64 처리 재현
    vectors = np.asarray(
        vectors,
        dtype=np.float32
    )

    vectors = normalize_vectors(vectors)

    if vectors.shape != (
        len(labels),
        DIMENSION
    ):
        raise ValueError("임베딩 shape 불일치")

    return vectors


# =====================================================
# 6. 기존 벡터 호환성 검사
# =====================================================

def check_old_vectors(model, old_nodes):

    report = {

        "reused": False,

        "sample_seed": SAMPLE_SEED,

        "threshold": COMPATIBILITY_THRESHOLD,

    }

    if not OLD_VECTOR_PATH.is_file():

        report["reason"] = "OLD_FILE_NOT_FOUND"

        return None, report

    report["old_file_sha256"] = sha256_file(
        OLD_VECTOR_PATH
    )

    with np.load(
        OLD_VECTOR_PATH,
        allow_pickle=False
    ) as saved:

        saved_ids = saved["concept_ids"].tolist()

        saved_labels = saved["labels"].tolist()

        saved_vectors = normalize_vectors(
            saved["embeddings"]
        )

    if not (
        len(saved_ids)
        == len(saved_labels)
        == len(saved_vectors)
    ):
        raise ValueError("기존 NPZ 데이터 길이 불일치")

    if len(saved_ids) != len(set(saved_ids)):
        raise ValueError("기존 NPZ concept_id 중복")

    index = {
        cid: i
        for i, cid in enumerate(saved_ids)
    }

    expected_ids = [
        n["node_id"]
        for n in old_nodes
    ]

    expected_labels = [
        n["label"]
        for n in old_nodes
    ]

    if set(saved_ids) != set(expected_ids):

        report["reason"] = "CONCEPT_ID_MISMATCH"

        return None, report

    order = np.asarray(
        [index[cid] for cid in expected_ids],
        dtype=np.int64
    )

    reordered_labels = [
        saved_labels[i]
        for i in order
    ]

    if reordered_labels != expected_labels:

        report["reason"] = "CONCEPT_LABEL_MISMATCH"

        return None, report

    saved_vectors = saved_vectors[order]

    rng = np.random.default_rng(
        SAMPLE_SEED
    )

    sample = np.sort(

        rng.choice(

            len(old_nodes),

            size=min(
                SAMPLE_SIZE,
                len(old_nodes)
            ),

            replace=False,

        )

    )

    print("\n=== 기존 벡터 재현 검사 ===")

    fresh = encode_labels(

        model,

        [
            expected_labels[i]
            for i in sample
        ],

    )

    similarities = np.einsum(

        "ij,ij->i",

        saved_vectors[sample],

        fresh,

    )

    similarities = np.clip(
        similarities,
        -1.0,
        1.0
    )

    report.update({

        "sample_size": len(sample),

        "sample_concept_ids": [
            expected_ids[i]
            for i in sample
        ],

        "min_similarity": float(
            similarities.min()
        ),

        "mean_similarity": float(
            similarities.mean()
        ),

        "max_similarity": float(
            similarities.max()
        ),

        "below_threshold": int(

            (
                similarities
                < COMPATIBILITY_THRESHOLD
            ).sum()

        ),

    })

    report["reused"] = bool(

        (
            similarities
            >= COMPATIBILITY_THRESHOLD
        ).all()

    )

    report["reason"] = (

        "COMPATIBILITY_PASS"

        if report["reused"]

        else "COMPATIBILITY_FAILED"

    )

    print(
        "최소 유사도:",
        report["min_similarity"]
    )

    print(
        "평균 유사도:",
        report["mean_similarity"]
    )

    print(
        "기준 미달:",
        report["below_threshold"]
    )

    print(
        "기존 벡터 재사용:",
        report["reused"]
    )

    return (

        saved_vectors

        if report["reused"]

        else None,

        report

    )


# =====================================================
# 7. 전체 모집단 Top-30 이웃 검색
#
# 기존 -> 기존도 순위 계산에는 포함한다.
# 기존 관계를 교체하는 작업은 수행하지 않는다.
# =====================================================

def search_neighbors(vectors):

    n = len(vectors)

    if n <= TOP_K:
        raise ValueError("검색 모집단 부족")

    indices = np.empty(
        (n, TOP_K),
        dtype=np.int32
    )

    similarities = np.empty(
        (n, TOP_K),
        dtype=np.float64
    )

    for start in range(
        0, n, BLOCK_SIZE
    ):

        end = min(
            start + BLOCK_SIZE,
            n
        )

        scores = (
            vectors[start:end]
            @ vectors.T
        )

        local_rows = np.arange(
            end - start
        )

        global_rows = np.arange(
            start, end
        )

        # 자기 자신 제외
        scores[
            local_rows,
            global_rows
        ] = -np.inf

        top_idx = np.argpartition(

            -scores,

            kth=TOP_K - 1,

            axis=1,

        )[:, :TOP_K]

        for local_i, global_i in enumerate(
            range(start, end)
        ):

            row_scores = scores[local_i]

            selected = top_idx[local_i]

            # 경계 점수 동점도 결정적으로 처리
            cutoff = row_scores[selected].min()

            above = np.flatnonzero(
                row_scores > cutoff
            )

            tied = np.flatnonzero(
                row_scores == cutoff
            )

            needed = TOP_K - len(above)

            selected = np.concatenate(

                [
                    above,
                    tied[:needed]
                ]

            )

            order = np.lexsort(

                (
                    selected,
                    -row_scores[selected]
                )

            )

            selected = selected[order]

            indices[global_i] = selected

            similarities[global_i] = np.clip(

                row_scores[selected],

                -1.0,

                1.0

            )

        print(
            f"Top-{TOP_K}: {end:,}/{n:,}",
            flush=True
        )

    return indices, similarities


# =====================================================
# 8. 검색 결과 검증
# =====================================================

def validate_neighbors(
    indices,
    similarities,
    n
):

    expected = (n, TOP_K)

    if indices.shape != expected:
        raise ValueError("이웃 인덱스 shape 오류")

    if similarities.shape != expected:
        raise ValueError("유사도 shape 오류")

    if not np.isfinite(similarities).all():
        raise ValueError("비정상 유사도 발견")

    if (indices < 0).any():
        raise ValueError("음수 이웃 인덱스")

    if (indices >= n).any():
        raise ValueError("검색 범위 초과")

    if (
        indices
        == np.arange(n)[:, None]
    ).any():
        raise ValueError("자기 연결 발견")

    if (

        np.diff(
            np.sort(indices, axis=1),
            axis=1
        ) == 0

    ).any():

        raise ValueError("중복 이웃 발견")

    if (
        np.diff(similarities, axis=1) > 1e-12
    ).any():

        raise ValueError("유사도 정렬 오류")

    print("이웃 검색 검증: PASS")


# =====================================================
# 9. 신규 관련 이웃 CSV
#
# 전체 Top-30 결과는 NPZ에 보존.
# CSV에는 신규 후보가 포함된 방향성 관계만 저장.
# =====================================================

def export_neighbors(
    nodes,
    indices,
    similarities,
    old_count
):

    path = (
        OUTPUT_DIR
        / "expansion_neighbors.csv"
    )

    counts = Counter()

    columns = [

        "run_id",

        "source_node_id",

        "target_node_id",

        "source_label",

        "target_label",

        "source_node_type",

        "target_node_type",

        "source_role_hint",

        "target_role_hint",

        "neighbor_rank",

        "similarity",

        "pair_scope",

        "jina_short_term_risk",

        "lexical_short_term_risk",

    ]

    with path.open(
        "w",
        encoding="utf-8",
        newline=""
    ) as f:

        writer = csv.DictWriter(
            f,
            fieldnames=columns
        )

        writer.writeheader()

        for i, source in enumerate(nodes):

            for pos in range(TOP_K):

                j = int(indices[i, pos])

                target = nodes[j]

                if (
                    i < old_count
                    and j < old_count
                ):

                    counts["OLD_TO_OLD"] += 1

                    continue

                if i < old_count:

                    scope = "OLD_TO_NEW"

                elif j < old_count:

                    scope = "NEW_TO_OLD"

                else:

                    scope = "NEW_TO_NEW"

                counts[scope] += 1

                writer.writerow({

                    "run_id": RUN_ID,

                    "source_node_id":
                        source["node_id"],

                    "target_node_id":
                        target["node_id"],

                    "source_label":
                        source["label"],

                    "target_label":
                        target["label"],

                    "source_node_type":
                        source["node_type"],

                    "target_node_type":
                        target["node_type"],

                    "source_role_hint":
                        source["role_hint"],

                    "target_role_hint":
                        target["role_hint"],

                    "neighbor_rank": pos + 1,

                    "similarity": float(
                        similarities[i, pos]
                    ),

                    "pair_scope": scope,

                    "jina_short_term_risk": int(

                        len(
                            source["label"].strip()
                        ) == 1

                        or len(
                            target["label"].strip()
                        ) == 1

                    ),

                    "lexical_short_term_risk": int(

                        bool(
                            source[
                                "lexical_short_term_risk"
                            ]
                        )

                        or bool(
                            target[
                                "lexical_short_term_risk"
                            ]
                        )

                    ),

                })

    return dict(counts)


# =====================================================
# 10. 대표 개념 검색 결과 출력
#
# 확인용으로만 사용.
# 후보 선정 및 점수에 영향을 주지 않는다.
# =====================================================

def print_examples(
    nodes,
    indices,
    similarities
):

    examples = {

        "전체주의",

        "스토아",

        "스토아철학",

        "과학혁명",

        "인지혁명",

        "농업혁명",

        "양자컴퓨터",

        "자유무역",

        "공진화",

    }

    print("\n=== 대표 신규 개념 검색 결과 ===")

    for i, node in enumerate(nodes):

        if node["node_type"] != "BOOK_CANDIDATE":
            continue

        if node["label"] not in examples:
            continue

        print(
            f"\n[{node['label']}] "
            f"role={node['role_hint']}"
        )

        for pos in range(10):

            j = int(indices[i, pos])

            print(

                f"{pos + 1:2d} | "

                f"{nodes[j]['label']} | "

                f"{nodes[j]['node_type']} | "

                f"{similarities[i, pos]:.6f}"

            )


# =====================================================
# 11. 전체 실행
# =====================================================

def main():

    old_rows, new_rows = load_inputs()

    nodes = build_nodes(
        old_rows,
        new_rows
    )

    old_count = len(old_rows)

    new_count = len(new_rows)

    total_count = len(nodes)

    print("기존 개념:", old_count)

    print("신규 후보:", new_count)

    print("전체 모집단:", total_count)

    model, device = load_model()

    old_vectors, compatibility = (

        check_old_vectors(

            model,

            nodes[:old_count]

        )

    )

    if old_vectors is None:

        print("\n=== 기존 개념 전체 재임베딩 ===")

        old_vectors = encode_labels(

            model,

            [
                n["label"]
                for n in nodes[:old_count]
            ]

        )

    print("\n=== 신규 도서 개념 임베딩 ===")

    new_vectors = encode_labels(

        model,

        [
            n["label"]
            for n in nodes[old_count:]
        ]

    )

    vectors = np.concatenate(

        [
            old_vectors,
            new_vectors
        ],

        axis=0,

    )

    if vectors.shape != (
        total_count,
        DIMENSION
    ):
        raise ValueError("통합 임베딩 shape 오류")

    # 모델 메모리 해제 후 CPU 이웃 검색 수행
    del model

    if device == "mps":
        torch.mps.empty_cache()

    OUTPUT_DIR.mkdir(
        parents=True,
        exist_ok=False
    )

    nodes_path = OUTPUT_DIR / "nodes.jsonl"

    with nodes_path.open(
        "w",
        encoding="utf-8"
    ) as f:

        for node in nodes:

            f.write(

                json.dumps(
                    node,
                    ensure_ascii=False
                )

                + "\n"

            )

    # 검색 전에 벡터를 먼저 저장
    np.savez_compressed(

        OUTPUT_DIR / "combined_embeddings.npz",

        node_ids=np.asarray(
            [n["node_id"] for n in nodes],
            dtype=str
        ),

        labels=np.asarray(
            [n["label"] for n in nodes],
            dtype=str
        ),

        node_types=np.asarray(
            [n["node_type"] for n in nodes],
            dtype=str
        ),

        embeddings=vectors,

    )

    print(
        "통합 임베딩 저장:",
        vectors.shape
    )

    with (
        OUTPUT_DIR / "compatibility.json"
    ).open(
        "w",
        encoding="utf-8"
    ) as f:

        json.dump(
            compatibility,
            f,
            ensure_ascii=False,
            indent=2
        )

    print("\n=== 통합 Top-30 검색 ===")

    indices, similarities = search_neighbors(
        vectors
    )

    validate_neighbors(

        indices,

        similarities,

        total_count

    )

    np.savez_compressed(

        OUTPUT_DIR / "combined_neighbors.npz",

        node_ids=np.asarray(
            [n["node_id"] for n in nodes],
            dtype=str
        ),

        neighbor_indices=indices,

        similarities=similarities,

    )

    counts = export_neighbors(

        nodes,

        indices,

        similarities,

        old_count

    )

    if sum(counts.values()) != (
        total_count * TOP_K
    ):

        raise ValueError(
            "방향성 이웃 수 검증 실패"
        )

    print_examples(

        nodes,

        indices,

        similarities

    )

    report = {

        "run_id": RUN_ID,

        "status": "COMPLETE",

        "rule_version": RULE_VERSION,

        "role_rule_version": ROLE_RULE_VERSION,

        "model_id": MODEL_ID,

        "model_revision": MODEL_REVISION,

        "dimension": DIMENSION,

        "max_seq_length": MAX_LENGTH,

        "batch_size": BATCH_SIZE,

        "top_k": TOP_K,

        "block_size": BLOCK_SIZE,

        "device": device,

        "normalization": "float32_then_float64_l2",

        "similarity": "cosine",

        "sentence_transformers_version":
            version("sentence-transformers"),

        "torch_version": str(torch.__version__),

        "numpy_version": str(np.__version__),

        "old_concepts": old_count,

        "new_candidates": new_count,

        "total_nodes": total_count,

        "total_directed_neighbors":
            total_count * TOP_K,

        "pair_scope_counts": counts,

        "compatibility": compatibility,

        "input_sha256": sha256_file(
            nodes_path
        ),

        "artifacts": {

            name: sha256_file(
                OUTPUT_DIR / name
            )

            for name in [

                "nodes.jsonl",

                "combined_embeddings.npz",

                "combined_neighbors.npz",

                "expansion_neighbors.csv",

                "compatibility.json",

            ]

        },

        "relation_accepted": False,

        "database_modified": False,

    }

    # 모든 결과가 정상 생성된 후에만 완료 manifest 저장
    with (
        OUTPUT_DIR / "manifest.json"
    ).open(
        "w",
        encoding="utf-8"
    ) as f:

        json.dump(

            report,

            f,

            ensure_ascii=False,

            indent=2

        )

    print("\n=== STEP 08_8 완료 ===")

    for key, value in report.items():

        if key == "compatibility":
            continue

        print(f"{key}: {value}")

    print("출력 경로:", OUTPUT_DIR)


if __name__ == "__main__":

    main()
