import csv
import hashlib
import json
import os
import time

from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
import psycopg


ROOT = Path(__file__).resolve().parents[3]

BASE = (
    ROOT
    / "data/enrichment/enrichment_v2/embeddings"
)

DICTIONARY_DIR = (
    BASE / "bge_m3_dense_1024_len128_v1"
)

TOPIC_ROOT = BASE / "topics"

TOP_K = 10
RRF_K = 60

POLICY_VERSION = "topic-concept-v1-provisional"

REVISION = (
    "5617a9f61b028005a4858fdac845db406aefb181"
)


# ==================================================
# 1. 입력 파일 검증
# ==================================================

def sha256_file(path):
    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


def load_npz(path):
    with np.load(path, allow_pickle=False) as data:
        return {
            key: data[key]
            for key in data.files
        }


def normalize(vectors):
    vectors = vectors.astype(np.float64)

    if not np.isfinite(vectors).all():
        raise ValueError("잘못된 벡터 발견")

    norms = np.linalg.norm(
        vectors,
        axis=1,
        keepdims=True,
    )

    if np.any(norms <= 1e-12):
        raise ValueError("영벡터 발견")

    return vectors / norms


def load_inputs():
    snapshots = sorted(
        p for p in TOPIC_ROOT.iterdir()
        if p.is_dir()
        and (p / "metadata.json").exists()
        and (p / "topics.json").exists()
        and (p / "topic_embeddings.npz").exists()
    )

    if not snapshots:
        raise RuntimeError("토픽 스냅샷 없음")

    snapshot = snapshots[-1]

    d_meta = json.loads(
        (DICTIONARY_DIR / "metadata.json").read_text()
    )

    t_meta = json.loads(
        (snapshot / "metadata.json").read_text()
    )

    d_path = DICTIONARY_DIR / "bge_embeddings.npz"
    t_path = snapshot / "topic_embeddings.npz"
    json_path = snapshot / "topics.json"

    for path, expected in [
        (d_path, d_meta["vector_sha256"]),
        (t_path, t_meta["vector_sha256"]),
        (json_path, t_meta["input_sha256"]),
    ]:
        if sha256_file(path) != expected:
            raise ValueError(
                f"파일 해시 불일치: {path}"
            )

    for key in [
        "model_id",
        "embedding_dimension",
        "max_seq_length",
        "normalize_embeddings",
        "embedding_dtype",
    ]:
        if d_meta[key] != t_meta[key]:
            raise ValueError(
                f"임베딩 설정 불일치: {key}"
            )

    if (
        t_meta["revision"] != REVISION
        or d_meta["compatibility_verified_revision"]
        != REVISION
    ):
        raise ValueError("모델 revision 불일치")

    dictionary = load_npz(d_path)
    topics = load_npz(t_path)

    raw_topics = json.loads(
        json_path.read_text(encoding="utf-8")
    )

    if (
        [t["topic_id"] for t in raw_topics]
        != topics["topic_ids"].tolist()
    ):
        raise ValueError("토픽 ID 순서 불일치")

    if (
        [t["original_name"].strip() for t in raw_topics]
        != topics["names"].tolist()
    ):
        raise ValueError("토픽 이름 불일치")

    if (
        [t["content_id"] for t in raw_topics]
        != topics["content_ids"].tolist()
    ):
        raise ValueError("작품 ID 불일치")

    expected_anchors = []
    expected_anchor_ids = []

    for topic in raw_topics:
        for anchor in topic["anchor_concepts"]:
            name = anchor["normalized_name"].strip()

            if name:
                expected_anchors.append(name)
                expected_anchor_ids.append(
                    topic["topic_id"]
                )

    if expected_anchors != topics["anchors"].tolist():
        raise ValueError("Anchor 불일치")

    if (
        expected_anchor_ids
        != topics["anchor_topic_ids"].tolist()
    ):
        raise ValueError("Anchor ID 불일치")

    return (
        snapshot,
        d_meta,
        t_meta,
        dictionary,
        topics,
        raw_topics,
    )


# ==================================================
# 2. 현재 사전 역할 및 기존 작품 개념 조회
# ==================================================

def load_db(content_ids):
    with psycopg.connect(
        os.environ["ENRICHMENT_DB_DSN"]
    ) as conn:

        conn.execute(
            "SET TRANSACTION ISOLATION LEVEL "
            "REPEATABLE READ READ ONLY"
        )

        rows = conn.execute("""
            SELECT
                c.concept_id,
                c.concept_label,
                r.search_role
            FROM dictionary_v2.concept c
            LEFT JOIN dictionary_v2.concept_role_v2 r
                ON r.concept_id = c.concept_id
            ORDER BY c.concept_id
        """).fetchall()

        own_rows = conn.execute("""
            SELECT DISTINCT
                content_id,
                concept_id
            FROM dictionary_v2.content_concept_v1
            WHERE content_id = ANY(%s)
        """, (content_ids,)).fetchall()

    metadata = {}

    for cid, label, role in rows:
        if cid in metadata:
            raise ValueError("중복 개념 ID")

        if role is None:
            raise ValueError(f"Role 누락: {cid}")

        metadata[cid] = {
            "label": label,
            "role": role,
        }

    own = defaultdict(set)

    for content_id, concept_id in own_rows:
        own[content_id].add(concept_id)

    return metadata, own


# ==================================================
# 3. 검색 대상 준비
# ==================================================

def prepare_dictionary(dictionary, metadata):
    ids = dictionary["concept_ids"].astype(str)
    labels = dictionary["labels"].astype(str)

    if (
        len(ids) != len(metadata)
        or len(set(ids)) != len(ids)
        or set(ids) != set(metadata)
    ):
        raise ValueError("사전 ID 불일치")

    for cid, label in zip(ids, labels):
        if metadata[cid]["label"] != label:
            raise ValueError(
                f"라벨 변경 발견: {cid}"
            )

    mask = np.array([
        metadata[cid]["role"] == "TOPIC"
        for cid in ids
    ])

    ids = ids[mask]
    labels = labels[mask]

    vectors = normalize(
        dictionary["embeddings"][mask]
    )

    return ids, labels, vectors


# ==================================================
# 4. Top K 및 RRF 검색
# ==================================================

def top_k(scores, ids, eligible):
    indexes = np.flatnonzero(eligible)

    ranked = np.lexsort((
        ids[indexes],
        -scores[indexes],
    ))

    return indexes[ranked[:TOP_K]].tolist()


def classify(a, b):
    if a >= 0.45 and b >= 0.70:
        return "STRONG"

    if a >= 0.45 and b >= 0.60:
        return "WEAK"

    return "BELOW_THRESHOLD"


def search(
    dictionary_ids,
    dictionary_labels,
    dictionary_vectors,
    topics,
    raw_topics,
    own,
):
    name_vectors = normalize(
        topics["name_embeddings"]
    )

    anchor_vectors = normalize(
        topics["anchor_embeddings"]
    )

    anchor_indexes = defaultdict(list)

    for i, topic_id in enumerate(
        topics["anchor_topic_ids"]
    ):
        anchor_indexes[int(topic_id)].append(i)

    # 정확히 같은 문자열의 사전 개념
    label_index = defaultdict(list)

    for i, label in enumerate(dictionary_labels):
        label_index[label].append(i)

    rrf_rows = []
    exact_rows = []

    topic_counts = Counter()

    for i, topic in enumerate(raw_topics):
        topic_id = topic["topic_id"]
        content_id = topic["content_id"]

        existing = own[content_id]

        eligible = np.array([
            cid not in existing
            for cid in dictionary_ids
        ])

        # A: 토픽 이름과 전체 사전 비교
        a_scores = np.clip(
            dictionary_vectors @ name_vectors[i],
            -1,
            1,
        )

        # B: Anchor 각각을 전체 사전과 비교
        indexes = anchor_indexes[topic_id]

        if indexes:
            anchor_scores = np.clip(
                anchor_vectors[indexes]
                @ dictionary_vectors.T,
                -1,
                1,
            )

            b_scores = anchor_scores.max(axis=0)
            b_best = anchor_scores.argmax(axis=0)

            b_hits = top_k(
                b_scores,
                dictionary_ids,
                eligible,
            )
        else:
            b_scores = np.full(
                len(dictionary_ids), -1.0
            )
            b_best = None
            b_hits = []

        a_hits = top_k(
            a_scores,
            dictionary_ids,
            eligible,
        )

        rank_a = {
            j: rank
            for rank, j in enumerate(a_hits, 1)
        }

        rank_b = {
            j: rank
            for rank, j in enumerate(b_hits, 1)
        }

        union = set(a_hits) | set(b_hits)

        def rrf_score(j):
            return (
                1 / (RRF_K + rank_a[j])
                if j in rank_a else 0
            ) + (
                1 / (RRF_K + rank_b[j])
                if j in rank_b else 0
            )

        ranked = sorted(
            union,
            key=lambda j: (
                -rrf_score(j),
                str(dictionary_ids[j]),
            ),
        )[:TOP_K]

        # 별도 Exact 신호
        anchor_names = {
            a["normalized_name"].strip()
            for a in topic["anchor_concepts"]
            if a["normalized_name"].strip()
        }

        exact_candidates = set()

        for anchor in sorted(anchor_names):
            for j in label_index.get(anchor, []):
                exact_candidates.add(j)

                exact_rows.append({
                    "topic_id": topic_id,
                    "content_id": content_id,
                    "topic_name": topic["original_name"],
                    "concept_id": str(dictionary_ids[j]),
                    "concept_label": str(
                        dictionary_labels[j]
                    ),
                    "matched_anchor": anchor,
                    "already_in_content": (
                        dictionary_ids[j] in existing
                    ),
                    "name_similarity": float(
                        a_scores[j]
                    ),
                    "anchor_similarity": float(
                        b_scores[j]
                    ),
                    "rrf_top10": j in ranked,
                    "ambiguous_label": (
                        len(label_index[anchor]) > 1
                    ),
                    "status": "CANDIDATE",
                })

        found = Counter()

        for rank, j in enumerate(ranked, 1):
            a = float(a_scores[j])
            b = float(b_scores[j])

            tier = classify(a, b)

            matched_anchor = ""

            if b_best is not None:
                best_index = indexes[b_best[j]]

                matched_anchor = str(
                    topics["anchors"][best_index]
                )

            rrf_rows.append({
                "topic_id": topic_id,
                "content_id": content_id,
                "release_id": topic["release_id"],
                "topic_name": topic["original_name"],
                "context": topic["context_text"],
                "concept_id": str(dictionary_ids[j]),
                "concept_label": str(
                    dictionary_labels[j]
                ),
                "rank_a": rank_a.get(j),
                "rank_b": rank_b.get(j),
                "rrf_rank": rank,
                "rrf_score": rrf_score(j),
                "name_similarity": a,
                "anchor_similarity": b,
                "matched_anchor": matched_anchor,
                "exact_anchor": j in exact_candidates,
                "candidate_tier": tier,
                "status": "CANDIDATE",
            })

            found[tier] += 1

        if found["STRONG"]:
            topic_counts["with_strong"] += 1

        if found["STRONG"] or found["WEAK"]:
            topic_counts["with_strong_or_weak"] += 1
        else:
            topic_counts["without_threshold_hit"] += 1

        if exact_candidates:
            topic_counts["with_exact"] += 1

        if any(
            eligible[j] for j in exact_candidates
        ):
            topic_counts["with_new_exact"] += 1

        if (i + 1) % 100 == 0:
            print(
                f"[진행] {i + 1}/{len(raw_topics)}",
                flush=True,
            )

    return rrf_rows, exact_rows, topic_counts


# ==================================================
# 5. 산출물 저장
# ==================================================

def save_csv(path, rows):
    if not rows:
        path.write_text("", encoding="utf-8")
        return

    with path.open(
        "w",
        encoding="utf-8-sig",
        newline="",
    ) as f:
        writer = csv.DictWriter(
            f,
            fieldnames=list(rows[0]),
        )
        writer.writeheader()
        writer.writerows(rows)


def main():
    start = time.perf_counter()

    (
        snapshot,
        d_meta,
        t_meta,
        dictionary,
        topics,
        raw_topics,
    ) = load_inputs()

    content_ids = sorted(set(
        topics["content_ids"].tolist()
    ))

    metadata, own = load_db(content_ids)

    ids, labels, vectors = prepare_dictionary(
        dictionary,
        metadata,
    )

    print("=== 검색 입력 ===")
    print("스냅샷:", snapshot.name)
    print("작품 수:", len(content_ids))
    print("토픽 수:", len(raw_topics))
    print("사전 검색 대상:", len(ids))

    rows, exact, coverage = search(
        ids,
        labels,
        vectors,
        topics,
        raw_topics,
        own,
    )

    counts = Counter(
        r["candidate_tier"]
        for r in rows
    )

    exact_new = [
        r for r in exact
        if not r["already_in_content"]
    ]

    exact_outside_rrf = [
        r for r in exact_new
        if not r["rrf_top10"]
    ]

    summary = {
        "snapshot": snapshot.name,
        "policy_version": POLICY_VERSION,
        "dictionary_vector_sha256": (
            d_meta["vector_sha256"]
        ),
        "topic_vector_sha256": (
            t_meta["vector_sha256"]
        ),
        "role_version": "v2",
        "content_count": len(content_ids),
        "topic_count": len(raw_topics),
        "dictionary_count": len(ids),
        "top_k": TOP_K,
        "rrf_k": RRF_K,
        "exclude_existing_concepts": True,
        "rrf_candidates": len(rows),
        "tier_counts": dict(counts),
        "topic_coverage": dict(coverage),
        "exact_candidates": len(exact),
        "exact_new_candidates": len(exact_new),
        "exact_new_outside_rrf": len(
            exact_outside_rrf
        ),
        "elapsed_seconds": round(
            time.perf_counter() - start, 3
        ),
        "semantic_verified": False,
        "published": False,
    }

    output = snapshot / "concept_search_v1"
    output.mkdir(exist_ok=False)

    save_csv(
        output / "rrf_candidates.csv",
        rows,
    )

    save_csv(
        output / "exact_candidates.csv",
        exact,
    )

    (output / "summary.json").write_text(
        json.dumps(
            summary,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    print("\n=== 최종 결과 ===")
    print(json.dumps(
        summary,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n저장:", output)
    print("DB 변경 없음")
    print("LLM API 호출 없음")
    print("관계 자동 확정 없음")


if __name__ == "__main__":
    main()