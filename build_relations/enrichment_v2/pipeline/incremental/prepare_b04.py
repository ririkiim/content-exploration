import argparse
from psycopg.conninfo import make_conninfo
from build_relations.enrichment_v2.pipeline.incremental.sync_extraction import connect_local
import importlib
import hashlib
import json
import os
import tempfile
import time

from pathlib import Path
from collections import Counter, defaultdict

import numpy as np
import psycopg

service = importlib.import_module(
    "build_relations.enrichment_v2.topic_relations."
    "09_generate_service_candidates"
)

candidate = service.candidate

SNAPSHOT = "20261203T053434674066Z"
PARENT = "20261127T073335048680Z"
POLICY = "b04-toc-topic-hold-v1"

TOP_K = 10
BLOCK_SIZE = 512

BASE = service.BASE / SNAPSHOT
OUT = BASE / "service_topic_candidates_v1"

HOLD_FILE = BASE / "b04_toc_hold_v1.json"


def digest(obj):
    return hashlib.sha256(
        json.dumps(
            obj,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":")
        ).encode()
    ).hexdigest()


def write_json(path, obj):
    path.write_text(
        json.dumps(
            obj,
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )


class SimilarityRow:
    def __init__(self, parent, i):
        self.parent = parent
        self.i = i

    def __getitem__(self, j):
        return self.parent[self.i, j]


class PairSimilarity:
    """전체 행렬 대신 필요한 쌍의 유사도만 반환."""

    def __init__(self, vectors):
        self.vectors = vectors
        self.shape = (
            len(vectors), len(vectors)
        )

    def __getitem__(self, key):
        if isinstance(key, tuple):
            i, j = key

            return np.dot(
                self.vectors[i],
                self.vectors[j]
            )

        return SimilarityRow(self, key)


def main():
    global SNAPSHOT, PARENT, BASE, OUT, HOLD_FILE

    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--parent", required=True)
    parser.add_argument("--b03-policy", required=True, type=int)
    args = parser.parse_args()

    SNAPSHOT = args.snapshot
    PARENT = args.parent
    BASE = service.BASE / SNAPSHOT
    OUT = BASE / "service_topic_candidates_v1"
    HOLD_FILE = BASE / "b04_toc_hold_v1.json"

    assert SNAPSHOT != PARENT

    with connect_local() as conn:
        os.environ["ENRICHMENT_DB_DSN"] = make_conninfo(
            host="127.0.0.1",
            port=5433,
            dbname=os.environ.get("AF_LOCAL_DB", "content_exploration"),
            user="root",
            password=conn.info.password,
        )

    start = time.perf_counter()

    if OUT.exists():
        raise FileExistsError(OUT)

    print("=== 1. 고정 임베딩 스냅샷 검증 ===")

    service.configure_snapshot(SNAPSHOT)

    snapshot = candidate.load_snapshot()

    topics = json.loads(
        (BASE / "topics.json").read_text()
    )

    meta = json.loads(
        (BASE / "metadata.json").read_text()
    )

    ids = snapshot["topic_ids"]
    cids = snapshot["content_ids"]

    assert len(ids) == len(topics) == meta["topic_count"]
    assert len(set(ids.tolist())) == len(ids)

    assert ids.tolist() == [
        int(t["topic_id"]) for t in topics
    ]

    assert meta["snapshot_id"] == SNAPSHOT

    for filename, key in [
        ("topics.json", "input_sha256"),
        ("topic_embeddings.npz", "vector_sha256")
    ]:
        assert candidate.sha256_file(BASE / filename) == meta[key]

    print("공통 스냅샷 PASS")

    print("\n=== 2. B04 HOLD 정책 생성 ===")

    hold_ids = sorted(
        int(t["topic_id"])
        for t in topics
        if t["content_type"] == "book"
        and "목차" in (t["context_text"] or "")
    )


    hold_set = set(hold_ids)

    eligible = np.array([
        i for i, tid in enumerate(ids)
        if int(tid) not in hold_set
    ], dtype=np.int64)

    assert len(eligible) + len(hold_ids) == len(ids)

    all_books = {
        int(t["content_id"])
        for t in topics
        if t["content_type"] == "book"
    }

    eligible_books = {
        int(t["content_id"])
        for t in topics
        if t["content_type"] == "book"
        and int(t["topic_id"]) not in hold_set
    }

    lost_books = sorted(
        all_books - eligible_books
    )

    hold_manifest = {
        "snapshot_id": SNAPSHOT,
        "policy_version": POLICY,
        "rule": (
            "content_type == book "
            "AND context_text contains 목차"
        ),
        "scope": "B04_ONLY",
        "exclude_query": True,
        "exclude_target": True,
        "hold_count": len(hold_ids),
        "hold_topic_ids": hold_ids,
        "hold_topic_ids_sha256": digest(hold_ids),
        "eligible_topics": len(eligible),
        "books_before": len(all_books),
        "books_after": len(eligible_books),
        "books_without_eligible_topics": len(lost_books),
        "affected_book_ids": lost_books,
        "b03_changed": False,
        "embedding_changed": False,
    }

    if HOLD_FILE.exists():
        assert json.loads(
            HOLD_FILE.read_text()
        ) == hold_manifest
    else:
        write_json(HOLD_FILE, hold_manifest)

    print("HOLD:", len(hold_ids))
    print("처리 대상:", len(eligible))
    print("B04 대상 도서:", len(eligible_books))
    print("대상 토픽이 없어진 도서:", len(lost_books))
    print("HOLD 목록 해시:", digest(hold_ids))

    print("\n=== 3. 최신 B03 정책 근거 ===")

    with connect_local() as conn:
        conn.execute(
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
        )

        releases = conn.execute("""
            SELECT DISTINCT release_id
            FROM dictionary_quality_v1.active_mapping
        """).fetchall()

        assert releases == [(meta["dictionary_release_id"],)]

        policy = conn.execute("""
            SELECT selected_parameters
            FROM enrichment.concept_link_policy
            WHERE policy_id=%s
        """, (args.b03_policy,)).fetchone()

        assert policy is not None
        params = policy[0]

        assert params["snapshot_id"] == SNAPSHOT
        assert params["dictionary_release"] == meta["dictionary_release_id"]

        b03_run = params["incremental_evidence_run_id"]

        current_ids = {
            r[0] for r in conn.execute("""
                SELECT topic_id
                FROM content_policy_v1.relation_topics
            """)
        }

        assert current_ids == set(ids.tolist())

        links = conn.execute("""
            SELECT topic_id,concept_id,policy_id,
                   evidence->>'service_class'
            FROM serving_integration_v1.topic_concept_link
        """).fetchall()

    assert links
    assert {r[2] for r in links} == {args.b03_policy}

    valid_ids = set(ids.tolist())

    assert all(
        int(r[0]) in valid_ids
        for r in links
    )

    classes = Counter(r[3] for r in links)

    assert set(classes) <= {"GENERAL", "EXPLICIT_ONLY"}

    concepts = defaultdict(set)

    for tid, cid, policy_id, service_class in links:

        if service_class != "GENERAL":
            continue

        concepts[int(tid)].add(str(cid))

    contents = service.load_content_metadata(
        snapshot
    )

    print("B03 전체 서비스 근거:", len(links))
    print("B03 일반 근거:", classes["GENERAL"])
    print("일반 근거 보유 토픽:", len(concepts))
    print("B03 정책:", dict(classes))

    print("\n=== 4. 블록 단위 전체 TOP-K 검색 ===")

    channels = {
        "name": snapshot["name_vectors"],
        "name_context": snapshot["context_vectors"],
    }

    pairs = defaultdict(dict)
    directed_counts = Counter()

    eligible_ids = ids[eligible]
    eligible_cids = cids[eligible]

    for channel, vectors in channels.items():

        searchable = vectors[eligible]

        for start_i in range(
            0, len(eligible), BLOCK_SIZE
        ):

            end_i = min(
                start_i + BLOCK_SIZE,
                len(eligible)
            )

            scores = (
                searchable[start_i:end_i]
                @ searchable.T
            )

            scores[
                eligible_cids[start_i:end_i, None]
                == eligible_cids[None, :]
            ] = -np.inf

            for row in range(len(scores)):

                a = int(
                    eligible_ids[start_i + row]
                )

                ranked = np.lexsort((
                    eligible_ids,
                    -scores[row]
                ))

                selected = [
                    int(j)
                    for j in ranked[:TOP_K]
                    if np.isfinite(scores[row, j])
                ]

                for rank, j in enumerate(
                    selected, 1
                ):

                    b = int(eligible_ids[j])

                    key = (min(a, b), max(a, b))

                    direction = (
                        "a_to_b" if a < b
                        else "b_to_a"
                    )

                    pairs[key][
                        f"{channel}_{direction}"
                    ] = rank

                    directed_counts[channel] += 1

            if (
                start_i // BLOCK_SIZE % 10 == 0
                or end_i == len(eligible)
            ):
                print(
                    channel,
                    f"{end_i:,}/{len(eligible):,}",
                    flush=True
                )

            del scores

        del searchable

    print("방향별 검색:", dict(directed_counts))
    print("고유 후보 쌍:", len(pairs))

    print("\n=== 5. 기존 후보 구성 함수 재사용 ===")

    matrices = {
        channel: PairSimilarity(vectors)
        for channel, vectors in channels.items()
    }

    rows = candidate.build_candidate_rows(
        snapshot,
        matrices,
        pairs,
        concepts,
        contents
    )

    assert rows
    assert len(rows) == len(pairs)

    seen = set()
    media_counts = Counter()
    discovery_counts = Counter()
    coverage_counts = Counter()

    for row in rows:

        a = int(row["topic_a"])
        b = int(row["topic_b"])

        assert a < b
        assert a not in hold_set
        assert b not in hold_set
        assert row["content_a"] != row["content_b"]
        assert (a, b) not in seen

        seen.add((a, b))

        # B03의 전체 입력 토픽은 처리 범위에 포함됨.
        # 실제 연결 근거 보유 여부와는 구분한다.
        row["b03_coverage"] = "BOTH_COVERED"
        row["relation_accepted"] = False
        row["service_activated"] = False

        coverage_counts["BOTH_COVERED"] += 1

        media_counts[
            "-".join(sorted([
                row["content_type_a"],
                row["content_type_b"]
            ]))
        ] += 1

        discovery_counts[
            "+".join(sorted(
                row["discovery_methods"]
            ))
        ] += 1

    assert seen == set(pairs)

    print("HOLD 정책 위반: 0")
    print("중복 후보: 0")
    print("동일 콘텐츠 연결: 0")
    print("매체별 후보:", dict(media_counts))
    print("검색 채널별:", dict(discovery_counts))

    print("\n=== 6. CE 캐시 재사용 가능 쌍 확인 ===")

    previous = (
        service.BASE / PARENT
        / "service_topic_candidates_v1"
    )

    plan = json.loads(
        (
            previous /
            "cross_encoder_v1/scoring_plan.json"
        ).read_text()
    )

    old_summary = json.loads(
        (previous / "cross_encoder_v1/summary.json").read_text()
    )

    assert old_summary["cross_encoder_completed"]
    assert old_summary["scored_count"] == plan["candidate_count"]

    assert candidate.sha256_file(
        previous / "cross_encoder_v1/scored_candidates.jsonl"
    ) == old_summary["output_sha256"]

    assert plan["candidate_file_sha256"] == (
        candidate.sha256_file(
            previous / "candidates.jsonl"
        )
    )

    def pair_key(row):
        return (
            int(row["topic_a"]),
            int(row["topic_b"])
        )

    def input_signature(row):
        return (
            row["context_a"],
            row["context_b"],
            row["topic_name_a"],
            row["topic_name_b"],
            int(row["content_a"]),
            int(row["content_b"])
        )

    current_signatures = {
        pair_key(row): input_signature(row)
        for row in rows
    }

    reusable = set()

    with (previous / "candidates.jsonl").open() as f:

        for line in f:

            if not line.strip():
                continue

            row = json.loads(line)
            key = pair_key(row)

            if (
                key in current_signatures
                and current_signatures[key]
                == input_signature(row)
            ):
                reusable.add(key)

    scored = set()

    with (
        previous /
        "cross_encoder_v1/scored_candidates.jsonl"
    ).open() as f:

        for line in f:
            if line.strip():
                key = pair_key(json.loads(line))
                assert key not in scored
                scored.add(key)

    assert len(scored) == plan["candidate_count"]

    reusable &= scored

    print("전체 후보:", len(rows))
    print("CE 재사용 가능 후보:", len(reusable))
    print("CE 신규 계산 대상:", len(rows) - len(reusable))

    print("\n=== 7. 후보 저장 및 manifest 생성 ===")

    same_content_pairs = sum(
        n * (n - 1) // 2
        for n in Counter(
            eligible_cids.tolist()
        ).values()
    )

    total_pairs = (
        len(eligible) * (len(eligible) - 1) // 2
    )

    summary = candidate.summarize(
        rows, snapshot
    )

    summary.update({
        "snapshot_id": SNAPSHOT,
        "parent_snapshot_id": PARENT,
        "purpose": "SERVICE_CANDIDATE_GENERATION",
        "rule_version": "service-topic-candidates-v1",
        "retrieval_mode": "BLOCKWISE_FULL_TOP_K",
        "block_size": BLOCK_SIZE,
        "topic_count": len(ids),
        "eligible_topic_count": len(eligible),
        "content_count": len(contents),
        "candidate_count": len(rows),
        "total_pairs": total_pairs,
        "same_content_pairs": same_content_pairs,
        "cross_content_pairs": (
            total_pairs - same_content_pairs
        ),
        "content_type_counts": dict(Counter(
            row["content_type"]
            for row in contents.values()
        )),
        "hold_policy": POLICY,
        "hold_file_sha256": candidate.sha256_file(
            HOLD_FILE
        ),
        "hold_topic_ids_sha256": digest(hold_ids),
        "hold_count": len(hold_ids),
        "books_without_eligible_topics": len(lost_books),
        "b03_source_snapshot_id": SNAPSHOT,
        "b03_run_id": b03_run,
        "b03_policy_id": args.b03_policy,
        "b03_role_version": meta[
            "dictionary_release_id"
        ],
        "b03_covered_topics": len(ids),
        "b03_coverage_counts": dict(coverage_counts),
        "b03_preserved_link_count": classes["GENERAL"],
        "b03_linked_topics": len(concepts),
        "embedding_file_sha256": meta["vector_sha256"],
        "metadata_file_sha256": candidate.sha256_file(
            BASE / "metadata.json"
        ),
        "retrieval_channels": [
            "NAME", "NAME_CONTEXT"
        ],
        "top_k_per_channel": TOP_K,
        "directed_retrieval_counts": dict(
            directed_counts
        ),
        "candidate_strategy": "UNION_OF_DIRECTED_TOP_K",
        "same_content_excluded": True,
        "shared_anchor_required": False,
        "shared_b03_concept_required": False,
        "similarity_cutoff": None,
        "media_pair_counts": dict(media_counts),
        "discovery_counts": dict(discovery_counts),
        "estimated_ce_cache_hits": len(reusable),
        "estimated_ce_new_pairs": (
            len(rows) - len(reusable)
        ),
        "risk_screening_completed": False,
        "cross_encoder_completed": False,
        "relation_accepted": False,
        "service_activated": False,
        "db_changed": False,
        "llm_api_called": False,
        "elapsed_seconds": round(
            time.perf_counter() - start, 3
        )
    })

    with tempfile.TemporaryDirectory(
        prefix=".b04_candidates_",
        dir=BASE
    ) as temp:

        target = (
            Path(temp) / OUT.name
        )

        candidate.OUTPUT_DIR = target

        candidate.save_results(
            rows, summary
        )

        saved = json.loads(
            (target / "summary.json").read_text()
        )

        assert saved["candidate_count"] == len(rows)

        assert saved["candidate_file_sha256"] == (
            candidate.sha256_file(
                target / "candidates.jsonl"
            )
        )

        if OUT.exists():
            raise FileExistsError(OUT)

        target.rename(OUT)

    print("\n=== 최종 후보 생성 결과 ===")

    for key in [
        "eligible_topic_count",
        "hold_count",
        "books_without_eligible_topics",
        "candidate_count",
        "estimated_ce_cache_hits",
        "estimated_ce_new_pairs",
        "media_pair_counts",
        "discovery_counts",
        "elapsed_seconds",
    ]:
        print(key, summary[key])

    print("저장:", OUT)
    print("DB 변경 없음")
    print("임베딩 모델 재실행 없음")
    print("LLM API 호출 없음")
    print("PASS")


if __name__ == "__main__":
    main()
