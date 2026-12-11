
import os
import json
import argparse
import importlib

from pathlib import Path
from collections import Counter

import psycopg
from psycopg.rows import dict_row
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[3]

load_dotenv(ROOT / ".env")

BASE = (
    ROOT
    / "data/enrichment/enrichment_v2/embeddings/topics"
)

OLD_SNAPSHOT = "20261126T112015675981Z"

candidate = importlib.import_module(
    "build_relations.enrichment_v2."
    "topic_relations.01_generate_topic_candidates"
)


def configure_snapshot(snapshot_id):

    path = BASE / snapshot_id

    metadata = json.loads(
        (path / "metadata.json").read_text(
            encoding="utf-8"
        )
    )

    # 기존 임베딩 파일 무결성 확인

    for filename, hash_key in (
        ("topics.json", "input_sha256"),
        ("topic_embeddings.npz", "vector_sha256"),
    ):

        actual = candidate.sha256_file(
            path / filename
        )

        if actual != metadata[hash_key]:
            raise RuntimeError(
                f"파일 해시 불일치: {filename}"
            )

    candidate.SNAPSHOT_ID = snapshot_id
    candidate.SNAPSHOT_DIR = path

    candidate.EMBEDDINGS_PATH = (
        path / "topic_embeddings.npz"
    )

    candidate.METADATA_PATH = (
        path / "metadata.json"
    )

    candidate.OUTPUT_DIR = (
        path / "service_topic_candidates_v1"
    )

    candidate.EXPECTED_TOPICS = (
        metadata["topic_count"]
    )

    candidate.EXPECTED_CONTENTS = (
        metadata["content_count"]
    )

    candidate.EXPECTED_ANCHORS = (
        metadata["anchor_count"]
    )

    return path


def load_content_metadata(snapshot):

    ids = sorted(set(
        snapshot["content_ids"].tolist()
    ))

    with psycopg.connect(
        os.environ["ENRICHMENT_DB_DSN"],
        row_factory=dict_row,
    ) as conn:

        conn.execute("SET TRANSACTION READ ONLY")

        rows = conn.execute("""
            SELECT
                content_id,
                title,
                content_type,
                release_year
            FROM public.content
            WHERE content_id = ANY(%s)
        """, (ids,)).fetchall()

    contents = {
        int(row["content_id"]): dict(row)
        for row in rows
    }

    assert set(contents) == set(ids)

    return contents


def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--snapshot-id",
        required=True,
    )

    args = parser.parse_args()

    target_dir = (
        BASE / args.snapshot_id
        / "service_topic_candidates_v1"
    )

    if target_dir.exists():
        raise FileExistsError(target_dir)

    # ========================================
    # 1. 기존 B03 근거 불러오기
    # ========================================

    configure_snapshot(OLD_SNAPSHOT)

    old_snapshot = candidate.load_snapshot()

    old_concepts, _, role_version = (
        candidate.load_b03(old_snapshot)
    )

    old_topic_contents = dict(zip(
        old_snapshot["topic_ids"].tolist(),
        old_snapshot["content_ids"].tolist(),
    ))

    del old_snapshot

    # ========================================
    # 2. 신규 전체 스냅샷 불러오기
    # ========================================

    configure_snapshot(args.snapshot_id)

    snapshot = candidate.load_snapshot()

    current_topic_contents = dict(zip(
        snapshot["topic_ids"].tolist(),
        snapshot["content_ids"].tolist(),
    ))

    overlap = (
        set(old_topic_contents)
        & set(current_topic_contents)
    )

    for tid in overlap:

        assert (
            old_topic_contents[tid]
            == current_topic_contents[tid]
        ), tid

    # 현재 스냅샷에 존재하는 기존 B03 근거만 활용

    concepts = {
        tid: values
        for tid, values in old_concepts.items()
        if tid in overlap
    }

    contents = load_content_metadata(snapshot)

    print("\n=== 서비스 스냅샷 ===")

    print(
        "작품 유형:",
        dict(Counter(
            row["content_type"]
            for row in contents.values()
        ))
    )

    print(
        "기존 B03 대상 토픽:",
        len(overlap)
    )

    print(
        "B03 미처리 토픽:",
        len(current_topic_contents) - len(overlap)
    )

    print(
        "보존된 B03 연결:",
        sum(len(v) for v in concepts.values())
    )

    # ========================================
    # 3. 기존 Top-K 검색 함수 재사용
    # ========================================

    matrices, pair_stats = (
        candidate.calculate_similarity(snapshot)
    )

    pairs, directed_counts = (
        candidate.retrieve_candidates(
            snapshot,
            matrices,
        )
    )

    rows = candidate.build_candidate_rows(
        snapshot,
        matrices,
        pairs,
        concepts,
        contents,
    )

    if not rows:
        raise RuntimeError("후보 없음")

    del matrices
    del pairs

    # ========================================
    # 4. B03 근거 범위 명시
    # ========================================

    coverage_counts = Counter()

    for row in rows:

        a = row["topic_a"] in overlap
        b = row["topic_b"] in overlap

        if a and b:
            coverage = "BOTH_COVERED"

        elif a or b:
            coverage = "PARTIAL_COVERAGE"

        else:
            coverage = "NOT_COVERED"

        row["b03_coverage"] = coverage

        row["relation_accepted"] = False

        row["service_activated"] = False

        coverage_counts[coverage] += 1

    # ========================================
    # 5. 결과 저장
    # ========================================

    summary = candidate.summarize(
        rows,
        snapshot,
    )

    summary.update({

        **pair_stats,

        "snapshot_id": args.snapshot_id,

        "purpose": "SERVICE_CANDIDATE_GENERATION",

        "rule_version": "service-topic-candidates-v1",

        "content_count": len(contents),

        "topic_count": len(
            current_topic_contents
        ),

        "content_type_counts": dict(Counter(
            row["content_type"]
            for row in contents.values()
        )),

        "b03_source_snapshot_id": OLD_SNAPSHOT,

        "b03_run_id": candidate.B03_RUN_ID,

        "b03_policy_id": candidate.B03_POLICY_ID,

        "b03_role_version": role_version,

        "b03_covered_topics": len(overlap),

        "b03_coverage_counts": dict(
            coverage_counts
        ),

        "b03_preserved_link_count": sum(
            len(v) for v in concepts.values()
        ),

        "embedding_file_sha256":
            candidate.sha256_file(
                candidate.EMBEDDINGS_PATH
            ),

        "metadata_file_sha256":
            candidate.sha256_file(
                candidate.METADATA_PATH
            ),

        "retrieval_channels": [
            "NAME",
            "NAME_CONTEXT",
        ],

        "top_k_per_channel": candidate.TOP_K,

        "directed_retrieval_counts":
            directed_counts,

        "candidate_strategy":
            "UNION_OF_DIRECTED_TOP_K",

        "same_content_excluded": True,

        "shared_anchor_required": False,

        "shared_b03_concept_required": False,

        "similarity_cutoff": None,

        "risk_screening_completed": False,

        "cross_encoder_completed": False,

        "relation_accepted": False,

        "service_activated": False,

        "db_changed": False,

        "llm_api_called": False,
    })

    print("\n=== 서비스 후보 생성 결과 ===")

    print(json.dumps(
        summary,
        ensure_ascii=False,
        indent=2,
        default=str,
    ))

    candidate.save_results(
        rows,
        summary,
    )

    print("\n서비스 후보 생성 완료")
    print("기존 실험 파일 변경 없음")
    print("DB 변경 없음")
    print("LLM API 호출 없음")


if __name__ == "__main__":
    main()
