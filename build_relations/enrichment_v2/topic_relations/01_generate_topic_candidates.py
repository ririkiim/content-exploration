
import os
import json
import hashlib
import tempfile

from pathlib import Path
from collections import Counter, defaultdict

import numpy as np
import psycopg
from psycopg.rows import dict_row


# ==================================================
# 1. 실험 설정
# ==================================================

ROOT = Path(__file__).resolve().parents[3]

SNAPSHOT_ID = "20261126T112015675981Z"

SNAPSHOT_DIR = (
    ROOT
    / "data/enrichment/enrichment_v2"
    / "embeddings/topics"
    / SNAPSHOT_ID
)

EMBEDDINGS_PATH = SNAPSHOT_DIR / "topic_embeddings.npz"
METADATA_PATH = SNAPSHOT_DIR / "metadata.json"

OUTPUT_DIR = SNAPSHOT_DIR / "b04_topic_candidates_v1"

B03_RUN_ID = 1
B03_POLICY_ID = 2

TOP_K = 10

EXPECTED_TOPICS = 1905
EXPECTED_CONTENTS = 306
EXPECTED_ANCHORS = 6571
EXPECTED_ACCEPTED = 778

CHANNELS = ("name", "name_context")


def sha256_file(path):

    digest = hashlib.sha256()

    with path.open("rb") as f:

        for chunk in iter(
            lambda: f.read(1024 * 1024),
            b"",
        ):
            digest.update(chunk)

    return digest.hexdigest()


# ==================================================
# 2. 기존 임베딩 스냅샷 불러오기
# ==================================================

def load_snapshot():

    with METADATA_PATH.open(encoding="utf-8") as f:
        metadata = json.load(f)

    expected_metadata = {
        "model_id": "BAAI/bge-m3",
        "revision": (
            "5617a9f61b028005a4858fdac845db406aefb181"
        ),
        "embedding_dimension": 1024,
        "normalize_embeddings": True,
        "max_seq_length": 128,
        "topic_count": EXPECTED_TOPICS,
        "content_count": EXPECTED_CONTENTS,
        "anchor_count": EXPECTED_ANCHORS,
    }

    for key, expected in expected_metadata.items():

        if metadata.get(key) != expected:
            raise RuntimeError(
                f"임베딩 설정 불일치: {key}"
            )

    with np.load(
        EMBEDDINGS_PATH,
        allow_pickle=False,
    ) as data:

        print("\n=== NPZ 구성 ===")
        print(data.files)

        topic_ids = data["topic_ids"].astype(
            np.int64
        )

        content_ids = data["content_ids"].astype(
            np.int64
        )

        names = data["names"].astype(str)
        contexts = data["contexts"].astype(str)

        name_vectors = data["name_embeddings"].astype(
            np.float32
        )

        context_vectors = data[
            "context_embeddings"
        ].astype(np.float32)

        anchor_names = data["anchors"].astype(str)

        anchor_topic_ids = data[
            "anchor_topic_ids"
        ].astype(np.int64)

    n = len(topic_ids)

    if n != EXPECTED_TOPICS:
        raise RuntimeError("토픽 수 불일치")

    if len(set(topic_ids.tolist())) != n:
        raise RuntimeError("중복 Topic ID")

    if len(set(content_ids.tolist())) != EXPECTED_CONTENTS:
        raise RuntimeError("작품 수 불일치")

    for array in (
        content_ids,
        names,
        contexts,
    ):
        if len(array) != n:
            raise RuntimeError("토픽 배열 길이 불일치")

    for label, vectors in (
        ("NAME", name_vectors),
        ("NAME_CONTEXT", context_vectors),
    ):

        if vectors.shape != (n, 1024):
            raise RuntimeError(
                f"{label} 벡터 크기 불일치"
            )

        if not np.isfinite(vectors).all():
            raise RuntimeError(
                f"{label} 비정상 벡터 발견"
            )

        norms = np.linalg.norm(vectors, axis=1)

        if not np.allclose(
            norms,
            1.0,
            atol=1e-4,
        ):
            raise RuntimeError(
                f"{label} 정규화 상태 불일치"
            )

    if (
        len(anchor_names) != EXPECTED_ANCHORS
        or len(anchor_topic_ids) != EXPECTED_ANCHORS
    ):
        raise RuntimeError("Anchor 수 불일치")

    if not set(anchor_topic_ids.tolist()).issubset(
        set(topic_ids.tolist())
    ):
        raise RuntimeError("Anchor Topic ID 불일치")

    anchors = defaultdict(set)

    for tid, anchor in zip(
        anchor_topic_ids,
        anchor_names,
    ):

        value = anchor.strip()

        if value:
            anchors[int(tid)].add(value)

    print("\n=== 스냅샷 검증 ===")
    print("Snapshot ID:", SNAPSHOT_ID)
    print("토픽:", n)
    print("작품:", len(set(content_ids.tolist())))
    print("Anchor:", len(anchor_names))
    print("벡터 정규화 검증: PASS")

    return {
        "metadata": metadata,
        "topic_ids": topic_ids,
        "content_ids": content_ids,
        "names": names,
        "contexts": contexts,
        "name_vectors": name_vectors,
        "context_vectors": context_vectors,
        "anchors": anchors,
    }


# ==================================================
# 3. B03 정책 및 스냅샷 정합성 확인
# ==================================================

def load_b03(snapshot):

    with psycopg.connect(
        os.environ["ENRICHMENT_DB_DSN"],
        row_factory=dict_row,
    ) as conn:

        conn.execute("""
            SET TRANSACTION
                ISOLATION LEVEL REPEATABLE READ,
                READ ONLY
        """)

        run = conn.execute("""
            SELECT
                run_id,
                snapshot_id,
                role_version
            FROM enrichment.concept_link_run
            WHERE run_id = %s
        """, (B03_RUN_ID,)).fetchone()

        if run is None:
            raise RuntimeError("B03 Run 없음")

        if str(run["snapshot_id"]) != SNAPSHOT_ID:
            raise RuntimeError("B03 스냅샷 불일치")

        policy = conn.execute("""
            SELECT
                policy_version,
                policy_stage,
                role_version,
                selected_parameters
            FROM enrichment.concept_link_policy
            WHERE policy_id = %s
        """, (B03_POLICY_ID,)).fetchone()

        if policy is None:
            raise RuntimeError("B03 잠정 정책 없음")

        if policy["policy_stage"] != "PROVISIONAL":
            raise RuntimeError("B03 정책 상태 불일치")

        if policy["role_version"] != run["role_version"]:
            raise RuntimeError("B03 사전 역할 버전 불일치")

        if (
            policy["selected_parameters"].get(
                "evidence_run_id"
            )
            != B03_RUN_ID
        ):
            raise RuntimeError("B03 정책 Run 불일치")

        # 현재 release가 아니라 B03 당시 토픽의
        # extraction run 및 input을 따라가서 확인
        rows = conn.execute("""
            SELECT DISTINCT
                c.topic_id,
                i.content_id

            FROM enrichment.topic_concept_evidence e

            JOIN enrichment.topic_concept_candidate c
              ON c.candidate_id = e.candidate_id

            JOIN enrichment.topic_candidate t
              ON t.topic_id = c.topic_id

            JOIN enrichment.extraction_run r
              ON r.run_id = t.run_id

            JOIN enrichment.extraction_job j
              ON j.job_id = r.job_id

            JOIN enrichment.content_input i
              ON i.input_id = j.input_id

            WHERE e.run_id = %s

        """, (B03_RUN_ID,)).fetchall()

        expected = {
            (
                int(row["topic_id"]),
                int(row["content_id"]),
            )
            for row in rows
        }

        actual = {
            (int(tid), int(cid))
            for tid, cid in zip(
                snapshot["topic_ids"],
                snapshot["content_ids"],
            )
        }

        if expected != actual:

            print("DB에만 존재:", len(expected - actual))
            print("NPZ에만 존재:", len(actual - expected))

            raise RuntimeError(
                "B03-B04 토픽 스냅샷 불일치"
            )

        accepted = conn.execute("""
            SELECT
                c.topic_id,
                c.concept_id

            FROM enrichment.concept_link_decision d

            JOIN enrichment.topic_concept_candidate c
              ON c.candidate_id = d.candidate_id

            WHERE d.policy_id = %s
              AND d.evidence_run_id = %s
              AND d.status = 'ACCEPTED'

        """, (
            B03_POLICY_ID,
            B03_RUN_ID,
        )).fetchall()

        if len(accepted) != EXPECTED_ACCEPTED:
            raise RuntimeError(
                "B03 채택 관계 수 불일치"
            )

        concepts = defaultdict(set)

        for row in accepted:

            concepts[int(row["topic_id"])].add(
                str(row["concept_id"])
            )

        if not set(concepts).issubset(
            set(snapshot["topic_ids"].tolist())
        ):
            raise RuntimeError(
                "채택 관계에 스냅샷 외 토픽 존재"
            )

        content_rows = conn.execute("""
            SELECT
                content_id,
                title,
                content_type,
                release_year

            FROM public.content

            WHERE content_id = ANY(%s)

        """, (
            sorted(set(
                snapshot["content_ids"].tolist()
            )),
        )).fetchall()

        contents = {
            int(row["content_id"]): dict(row)
            for row in content_rows
        }

        if len(contents) != EXPECTED_CONTENTS:
            raise RuntimeError("작품 메타데이터 불일치")

    print("\n=== B03 정책 검증 ===")
    print("B03 Run ID:", B03_RUN_ID)
    print("B03 Policy ID:", B03_POLICY_ID)
    print("사전 역할 버전:", run["role_version"])
    print("채택 관계:", len(accepted))
    print("채택 개념 보유 토픽:", len(concepts))
    print("B03-B04 토픽 집합 일치: PASS")

    return concepts, contents, run["role_version"]


# ==================================================
# 4. 모든 토픽 간 유사도 계산
# ==================================================

def calculate_similarity(snapshot):

    names = snapshot["name_vectors"]
    contexts = snapshot["context_vectors"]

    content_ids = snapshot["content_ids"]

    # 이미 L2 정규화된 벡터이므로
    # 내적 = Cosine Similarity
    matrices = {
        "name": names @ names.T,
        "name_context": contexts @ contexts.T,
    }

    # 자기 자신 및 동일 작품 내부 토픽 제외
    excluded = (
        content_ids[:, None]
        == content_ids[None, :]
    )

    for matrix in matrices.values():
        matrix[excluded] = -np.inf

    n = len(content_ids)

    total_pairs = n * (n - 1) // 2

    same_content_pairs = int(
        np.triu(excluded, k=1).sum()
    )

    cross_content_pairs = (
        total_pairs - same_content_pairs
    )

    print("\n=== 전체 유사도 계산 ===")
    print("전체 고유 토픽 쌍:", f"{total_pairs:,}")
    print("동일 작품 내부 쌍:", f"{same_content_pairs:,}")
    print("서로 다른 작품 쌍:", f"{cross_content_pairs:,}")

    return matrices, {
        "total_pairs": total_pairs,
        "same_content_pairs": same_content_pairs,
        "cross_content_pairs": cross_content_pairs,
    }


# ==================================================
# 5. NAME / NAME_CONTEXT Top-K 검색
# ==================================================

def retrieve_candidates(snapshot, matrices):

    topic_ids = snapshot["topic_ids"]

    # (작은 topic_id, 큰 topic_id) 기준으로
    # A-B와 B-A를 하나의 후보로 관리
    candidates = defaultdict(dict)

    directed_counts = Counter()

    for channel in CHANNELS:

        matrix = matrices[channel]

        print(f"\n[SEARCH] {channel}")

        for i, source_tid in enumerate(topic_ids):

            # 점수 내림차순
            # 동점이면 Topic ID 오름차순
            ranked = np.lexsort((
                topic_ids,
                -matrix[i],
            ))

            selected = [
                int(j)
                for j in ranked[:TOP_K]
                if np.isfinite(matrix[i, j])
            ]

            for rank, j in enumerate(selected, 1):

                a = int(source_tid)
                b = int(topic_ids[j])

                if a == b:
                    raise RuntimeError(
                        "자기 자신 연결 발견"
                    )

                key = (min(a, b), max(a, b))

                direction = (
                    "a_to_b" if a < b
                    else "b_to_a"
                )

                rank_key = (
                    f"{channel}_{direction}"
                )

                candidates[key][rank_key] = rank

                directed_counts[channel] += 1

        print(
            "방향별 검색 결과:",
            f"{directed_counts[channel]:,}",
        )

    print("\n중복 제거 후 고유 후보:", f"{len(candidates):,}")

    return candidates, dict(directed_counts)


# ==================================================
# 6. 후보별 근거 구성
# ==================================================

def build_candidate_rows(
    snapshot,
    matrices,
    candidates,
    concepts,
    contents,
):

    topic_ids = snapshot["topic_ids"]

    index = {
        int(tid): i
        for i, tid in enumerate(topic_ids)
    }

    anchors = snapshot["anchors"]

    rows = []

    for (a, b), found_ranks in sorted(
        candidates.items()
    ):

        ia = index[a]
        ib = index[b]

        content_a = int(
            snapshot["content_ids"][ia]
        )

        content_b = int(
            snapshot["content_ids"][ib]
        )

        if content_a == content_b:
            raise RuntimeError(
                "동일 작품 후보 발견"
            )

        rank_values = {
            f"{channel}_{direction}":
                found_ranks.get(
                    f"{channel}_{direction}"
                )

            for channel in CHANNELS

            for direction in (
                "a_to_b",
                "b_to_a",
            )
        }

        name_found = any(
            rank_values[key] is not None
            for key in (
                "name_a_to_b",
                "name_b_to_a",
            )
        )

        context_found = any(
            rank_values[key] is not None
            for key in (
                "name_context_a_to_b",
                "name_context_b_to_a",
            )
        )

        name_reciprocal = all(
            rank_values[key] is not None
            for key in (
                "name_a_to_b",
                "name_b_to_a",
            )
        )

        context_reciprocal = all(
            rank_values[key] is not None
            for key in (
                "name_context_a_to_b",
                "name_context_b_to_a",
            )
        )

        shared_anchors = sorted(
            anchors.get(a, set())
            & anchors.get(b, set())
        )

        shared_concepts = sorted(
            concepts.get(a, set())
            & concepts.get(b, set())
        )

        discovery_methods = []

        if name_found:
            discovery_methods.append("NAME")

        if context_found:
            discovery_methods.append("NAME_CONTEXT")

        meta_a = contents[content_a]
        meta_b = contents[content_b]

        rows.append({
            "topic_a": a,
            "topic_b": b,

            "content_a": content_a,
            "content_b": content_b,

            "title_a": meta_a["title"],
            "title_b": meta_b["title"],

            "content_type_a": meta_a["content_type"],
            "content_type_b": meta_b["content_type"],

            "release_year_a": meta_a["release_year"],
            "release_year_b": meta_b["release_year"],

            "topic_name_a": str(
                snapshot["names"][ia]
            ),
            "topic_name_b": str(
                snapshot["names"][ib]
            ),

            "context_a": str(
                snapshot["contexts"][ia]
            ),
            "context_b": str(
                snapshot["contexts"][ib]
            ),

            "name_similarity": round(
                float(matrices["name"][ia, ib]),
                8,
            ),

            "name_context_similarity": round(
                float(
                    matrices["name_context"][ia, ib]
                ),
                8,
            ),

            "discovery_methods": discovery_methods,
            "ranks": rank_values,

            "name_reciprocal_top_k": name_reciprocal,

            "name_context_reciprocal_top_k": (
                context_reciprocal
            ),

            "shared_anchors": shared_anchors,
            "shared_anchor_count": len(shared_anchors),

            "shared_b03_concepts": shared_concepts,

            "shared_b03_concept_count": (
                len(shared_concepts)
            ),

            "status": "CANDIDATE",
        })

    return rows


# ==================================================
# 7. 후보 통계 및 정합성 검증
# ==================================================

def summarize(rows, snapshot):

    topic_pairs = {
        (row["topic_a"], row["topic_b"])
        for row in rows
    }

    if len(topic_pairs) != len(rows):
        raise RuntimeError("중복 토픽 쌍 발견")

    if any(
        row["topic_a"] >= row["topic_b"]
        for row in rows
    ):
        raise RuntimeError("토픽 쌍 순서 불일치")

    if any(
        row["content_a"] == row["content_b"]
        for row in rows
    ):
        raise RuntimeError("동일 작품 연결 발견")

    content_pairs = {
        (
            min(row["content_a"], row["content_b"]),
            max(row["content_a"], row["content_b"]),
        )
        for row in rows
    }

    discovered_topics = {
        tid
        for row in rows
        for tid in (
            row["topic_a"],
            row["topic_b"],
        )
    }

    method_counts = Counter(
        "+".join(row["discovery_methods"])
        for row in rows
    )

    anchor_counts = Counter(
        "SHARED_ANCHOR"
        if row["shared_anchor_count"] > 0
        else "NO_SHARED_ANCHOR"
        for row in rows
    )

    concept_counts = Counter(
        "SHARED_B03_CONCEPT"
        if row["shared_b03_concept_count"] > 0
        else "NO_SHARED_B03_CONCEPT"
        for row in rows
    )

    reciprocal_counts = {
        "name": sum(
            row["name_reciprocal_top_k"]
            for row in rows
        ),

        "name_context": sum(
            row["name_context_reciprocal_top_k"]
            for row in rows
        ),
    }

    similarity_statistics = {}

    for key in (
        "name_similarity",
        "name_context_similarity",
    ):

        values = np.array([
            row[key]
            for row in rows
        ])

        if not np.isfinite(values).all():
            raise RuntimeError(
                f"비정상 유사도 발견: {key}"
            )

        similarity_statistics[key] = {
            "min": float(values.min()),
            "mean": float(values.mean()),
            "median": float(np.median(values)),
            "p90": float(np.quantile(values, 0.9)),
            "p95": float(np.quantile(values, 0.95)),
            "max": float(values.max()),
        }

    return {
        "candidate_count": len(rows),
        "unique_content_pairs": len(content_pairs),

        "topics_with_candidates": len(
            discovered_topics
        ),

        "topics_without_candidates": (
            len(snapshot["topic_ids"])
            - len(discovered_topics)
        ),

        "discovery_method_counts": dict(
            method_counts
        ),

        "anchor_support_counts": dict(
            anchor_counts
        ),

        "b03_concept_support_counts": dict(
            concept_counts
        ),

        "reciprocal_counts": reciprocal_counts,

        "similarity_statistics": (
            similarity_statistics
        ),

        "same_content_candidates": 0,
        "duplicate_topic_pairs": 0,
        "accepted_candidates": 0,

        "quality_evaluation_completed": False,
    }


# ==================================================
# 8. 진단용 상위 사례 출력
# ==================================================

def print_examples(rows):

    for field in (
        "name_similarity",
        "name_context_similarity",
    ):

        print("\n" + "=" * 65)
        print(f"상위 후보 — {field}")
        print("=" * 65)

        ranked = sorted(
            rows,
            key=lambda row: (
                -row[field],
                row["topic_a"],
                row["topic_b"],
            ),
        )

        for i, row in enumerate(ranked[:10], 1):

            print(f"\n[{i}] {row[field]:.4f}")

            print(
                f"A: {row['title_a']} "
                f"| {row['topic_name_a']}"
            )

            print(
                f"B: {row['title_b']} "
                f"| {row['topic_name_b']}"
            )

            print(
                "NAME:",
                round(row["name_similarity"], 4),
                "| NAME_CONTEXT:",
                round(
                    row["name_context_similarity"],
                    4,
                ),
            )

            print(
                "공통 Anchor:",
                row["shared_anchors"],
            )

            print(
                "공통 B03 개념 수:",
                row["shared_b03_concept_count"],
            )


# ==================================================
# 9. 실험 결과 저장
# ==================================================

def save_results(rows, summary):

    if OUTPUT_DIR.exists():

        raise FileExistsError(
            f"기존 실험 결과 보존: {OUTPUT_DIR}"
        )

    # 전체 결과 작성 후 디렉터리 이름을 변경
    # 기존 결과 및 임베딩 파일은 변경하지 않음
    temp_dir = Path(tempfile.mkdtemp(
        prefix=".b04_temp_",
        dir=SNAPSHOT_DIR,
    ))

    candidate_path = temp_dir / "candidates.jsonl"

    with candidate_path.open(
        "w",
        encoding="utf-8",
    ) as f:

        for row in rows:

            f.write(
                json.dumps(
                    row,
                    ensure_ascii=False,
                    default=str,
                )
                + "\n"
            )

    summary["candidate_file_sha256"] = (
        sha256_file(candidate_path)
    )

    with (temp_dir / "summary.json").open(
        "w",
        encoding="utf-8",
    ) as f:

        json.dump(
            summary,
            f,
            ensure_ascii=False,
            indent=2,
            default=str,
        )

    temp_dir.rename(OUTPUT_DIR)

    print("\n=== 저장 완료 ===")
    print(OUTPUT_DIR / "candidates.jsonl")
    print(OUTPUT_DIR / "summary.json")


# ==================================================
# 10. Main
# ==================================================

def main():

    if OUTPUT_DIR.exists():

        raise FileExistsError(
            f"이미 결과 존재: {OUTPUT_DIR}"
        )

    snapshot = load_snapshot()

    concepts, contents, role_version = (
        load_b03(snapshot)
    )

    matrices, pair_stats = (
        calculate_similarity(snapshot)
    )

    candidates, directed_counts = (
        retrieve_candidates(
            snapshot,
            matrices,
        )
    )

    rows = build_candidate_rows(
        snapshot,
        matrices,
        candidates,
        concepts,
        contents,
    )

    if not rows:
        raise RuntimeError("생성된 후보 없음")

    summary = summarize(rows, snapshot)

    summary.update({
        **pair_stats,

        "snapshot_id": SNAPSHOT_ID,
        "b03_run_id": B03_RUN_ID,
        "b03_policy_id": B03_POLICY_ID,
        "role_version": role_version,

        "model_id": "BAAI/bge-m3",
        "embedding_max_seq_length": 128,

        "embedding_file_sha256": sha256_file(
            EMBEDDINGS_PATH
        ),

        "metadata_file_sha256": sha256_file(
            METADATA_PATH
        ),

        "top_k_per_channel": TOP_K,
        "directed_retrieval_counts": directed_counts,

        "retrieval_channels": [
            "NAME",
            "NAME_CONTEXT",
        ],

        "candidate_strategy": (
            "UNION_OF_DIRECTED_TOP_K"
        ),

        "same_content_excluded": True,

        "shared_anchor_required": False,
        "shared_b03_concept_required": False,

        "similarity_cutoff": None,

        "cross_content_version_deduplication": (
            "NOT_APPLIED"
        ),

        "policy_finalized": False,
        "db_changed": False,
        "llm_api_called": False,
    })

    print("\n=== B04 후보 생성 결과 ===")

    print(json.dumps(
        summary,
        ensure_ascii=False,
        indent=2,
        default=str,
    ))

    print_examples(rows)

    save_results(rows, summary)

    print("\n후보 생성 완료")
    print("DB 변경 없음")
    print("기존 임베딩 변경 없음")
    print("LLM API 호출 없음")


if __name__ == "__main__":
    main()
