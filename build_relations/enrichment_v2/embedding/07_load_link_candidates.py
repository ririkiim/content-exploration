import argparse
import hashlib
import json
import math
import os

from collections import Counter
from pathlib import Path

import psycopg

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


ROOT = Path(__file__).resolve().parents[3]

TOPIC_ROOT = (
    ROOT
    / "data/enrichment/enrichment_v2/embeddings/topics"
)

DEFAULT_SNAPSHOT = "20261126T112015675981Z"

PIPELINE_VERSION = "topic-concept-link-v1"

ALLOWED_METHODS = {
    "SEMANTIC",
    "EXACT",
    "NORMALIZED",
    "SOURCE_KEYWORD",
    "WIKIDATA_SEARCH",
}


# ==================================================
# 01. 공통 함수
# ==================================================

def read_json(path):
    return json.loads(
        path.read_text(encoding="utf-8")
    )


def file_hash(path):
    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


def json_hash(data):
    return hashlib.sha256(
        json.dumps(
            data,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()


def pair_key(row):
    return (
        int(row["topic_id"]),
        row["concept_id"],
    )


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def connect():
    return psycopg.connect(
        os.environ["ENRICHMENT_DB_DSN"],
        row_factory=dict_row,
    )


# ==================================================
# 02. 고정 스냅샷 로드
# ==================================================

def load_inputs(snapshot_id):

    snapshot = TOPIC_ROOT / snapshot_id

    paths = {
        "topics": snapshot / "topics.json",

        "metadata": snapshot / "metadata.json",

        "candidates": (
            snapshot
            / "concept_candidates_v2/candidates.json"
        ),

        "wikidata": (
            snapshot
            / "wikidata_support_v1/"
              "anchor_qid_candidates.json"
        ),

        "wikidata_summary": (
            snapshot
            / "wikidata_support_v1/summary.json"
        ),
    }

    manifest = {
        name: {
            "path": str(path.relative_to(ROOT)),
            "sha256": file_hash(path),
        }
        for name, path in paths.items()
    }

    topics = read_json(paths["topics"])
    candidates = read_json(paths["candidates"])
    wiki = read_json(paths["wikidata"])
    wiki_summary = read_json(paths["wikidata_summary"])

    require(
        wiki_summary["snapshot"] == snapshot_id,
        "Wikidata snapshot 불일치",
    )

    require(
        wiki_summary["candidate_count"] == len(candidates),
        "기존 후보 수 불일치",
    )

    require(
        wiki_summary["topic_count"] == len(topics),
        "토픽 수 불일치",
    )

    require(
        wiki_summary["anchor_qid_evidence_rows"] == len(wiki),
        "Wikidata 근거 수 불일치",
    )

    return topics, candidates, wiki, manifest


# ==================================================
# 03. 현재 DB 참조 정보 검증
# ==================================================

def load_database_context(cur, topics):

    topic_ids = [
        int(row["topic_id"])
        for row in topics
    ]

    cur.execute(
        """
        SELECT
            t.topic_id,
            t.original_name,
            t.context_text,
            r.release_id,
            r.content_id,
            r.is_current
        FROM enrichment.topic_candidate t
        JOIN enrichment.content_release r
          ON r.run_id = t.run_id
        WHERE t.topic_id = ANY(%s)
          AND r.is_current = TRUE
        """,
        (topic_ids,),
    )

    db_topics = {
        row["topic_id"]: row
        for row in cur.fetchall()
    }

    require(
        len(db_topics) == len(topic_ids),
        "일부 토픽의 현재 release를 찾을 수 없음",
    )

    for topic in topics:

        actual = db_topics[int(topic["topic_id"])]

        require(
            actual["content_id"] == topic["content_id"]
            and actual["release_id"] == topic["release_id"]
            and actual["original_name"] == topic["original_name"],
            f"토픽 스냅샷 불일치: {topic['topic_id']}",
        )

    cur.execute(
        """
        SELECT
            c.concept_id,
            c.concept_label,
            r.search_role
        FROM dictionary_v2.concept c
        LEFT JOIN dictionary_v2.concept_role_v2 r
          ON r.concept_id = c.concept_id
        """
    )

    concepts = {
        row["concept_id"]: row
        for row in cur.fetchall()
    }

    content_ids = sorted({
        int(row["content_id"])
        for row in topics
    })

    cur.execute(
        """
        SELECT DISTINCT
            content_id,
            concept_id
        FROM dictionary_v2.content_concept_v1
        WHERE content_id = ANY(%s)
        """,
        (content_ids,),
    )

    existing = {
        (row["content_id"], row["concept_id"])
        for row in cur.fetchall()
    }

    return db_topics, concepts, existing


# ==================================================
# 04. 기존 후보 및 QID 후보 통합
# ==================================================

def merge_candidates(
    candidates,
    wiki,
    db_topics,
    concepts,
    existing,
):

    merged = {}
    concept_stats = {}

    for row in candidates:

        key = pair_key(row)

        require(
            key not in merged,
            f"중복 기존 후보: {key}",
        )

        tid, cid = key

        require(tid in db_topics, f"토픽 없음: {tid}")
        require(cid in concepts, f"개념 없음: {cid}")

        concept = concepts[cid]

        require(
            concept["search_role"] == "TOPIC",
            f"TOPIC 역할 아님: {cid}",
        )

        require(
            concept["concept_label"] == row["concept_label"],
            f"개념 라벨 불일치: {cid}",
        )

        topic = db_topics[tid]

        require(
            topic["content_id"] == row["content_id"]
            and topic["release_id"] == row["release_id"],
            f"후보의 콘텐츠/release 불일치: {key}",
        )

        require(
            set(row["methods"]) <= ALLOWED_METHODS,
            f"알 수 없는 발견 방식: {key}",
        )

        stats = (
            int(row["content_df"]),
            float(row["idf"]),
        )

        if cid in concept_stats:

            old = concept_stats[cid]

            require(
                old[0] == stats[0]
                and math.isclose(
                    old[1], stats[1],
                    rel_tol=1e-10,
                ),
                f"개념별 DF/IDF 불일치: {cid}",
            )

        concept_stats[cid] = stats

        require(
            bool(row["already_in_content"])
            == ((row["content_id"], cid) in existing),
            f"원본 개념 연결 상태 변경: {key}",
        )

        merged[key] = {
            **row,
            "methods": set(row["methods"]),
            "wiki_evidence": [],
        }

    new_count = 0
    existing_count = 0

    for row in wiki:

        key = pair_key(row)

        tid, cid = key

        require(tid in db_topics, f"QID 토픽 없음: {tid}")
        require(cid in concepts, f"QID 개념 없음: {cid}")

        require(
            concepts[cid]["search_role"] == "TOPIC",
            f"QID 개념 역할 오류: {cid}",
        )

        require(
            concepts[cid]["concept_label"]
            == row["concept_label"],
            f"QID 개념 라벨 불일치: {cid}",
        )

        require(
            row["mapping_verified"] is False,
            "예상하지 않은 QID 검증 상태",
        )

        topic = db_topics[tid]

        require(
            topic["content_id"] == row["content_id"],
            f"QID 콘텐츠 불일치: {key}",
        )

        if key not in merged:

            require(
                not row["already_candidate"],
                f"기존 후보 표시 불일치: {key}",
            )

            # QID 분석 대상 개념은 기존 후보에 등장한
            # 개념으로 제한되어 있었으므로
            # 기존 분석의 DF/IDF 값을 재사용한다.

            require(
                cid in concept_stats,
                f"기존 DF/IDF 없음: {cid}",
            )

            df, idf = concept_stats[cid]

            merged[key] = {
                "topic_id": tid,
                "concept_id": cid,
                "content_id": row["content_id"],
                "release_id": topic["release_id"],
                "concept_label": row["concept_label"],
                "methods": set(),
                "match_evidence": [],
                "candidate_tier": None,
                "rrf_rank": None,
                "rrf_score": None,
                "name_similarity": None,
                "anchor_similarity": None,
                "content_df": df,
                "idf": idf,
                "already_in_content": (
                    (row["content_id"], cid) in existing
                ),
                "wiki_evidence": [],
            }

            new_count += 1

        else:

            if row["already_candidate"]:
                existing_count += 1

        merged[key]["methods"].add("WIKIDATA_SEARCH")

        merged[key]["wiki_evidence"].append(row)

    return merged, new_count, existing_count


# ==================================================
# 05. 후보 생성 실행 이력 등록
# ==================================================

def register_run(
    cur,
    snapshot_id,
    manifest,
    topics,
    merged,
    concepts,
):

    parameters = {
        "embedding_model": "BAAI/bge-m3",
        "role_version": "v2",

        "rrf_k": 60,
        "rrf_top_k": 10,

        "strong_name_min": 0.45,
        "strong_anchor_min": 0.70,
        "weak_anchor_min": 0.60,

        "idf_corpus_size": 20351,

        "qid_mapping_verified": False,
        "automatic_concept_merge": False,
        "published": False,
    }

    run_key = json_hash({
        "snapshot": snapshot_id,
        "pipeline_version": PIPELINE_VERSION,
        "manifest": manifest,
        "parameters": parameters,
    })

    cur.execute(
        """
        SELECT run_id
        FROM enrichment.concept_link_run
        WHERE run_key = %s
        """,
        (run_key,),
    )

    found = cur.fetchone()

    if found:

        return found["run_id"], False

    cur.execute(
        """
        INSERT INTO enrichment.concept_link_run (
            run_key,
            snapshot_id,
            pipeline_version,
            embedding_model,
            role_version,
            dictionary_concept_count,
            searchable_concept_count,
            topic_count,
            candidate_count,
            input_manifest,
            parameters
        )
        VALUES (
            %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s
        )
        RETURNING run_id
        """,
        (
            run_key,
            snapshot_id,
            PIPELINE_VERSION,
            "BAAI/bge-m3",
            "v2",
            len(concepts),
            sum(
                r["search_role"] == "TOPIC"
                for r in concepts.values()
            ),
            len(topics),
            len(merged),
            Jsonb(manifest),
            Jsonb(parameters),
        ),
    )

    return cur.fetchone()["run_id"], True


# ==================================================
# 06. 후보 DB 적재
# ==================================================

def insert_candidates(cur, run_id, merged):

    cur.executemany(
        """
        INSERT INTO enrichment.topic_concept_candidate (
            topic_id,
            concept_id,
            first_run_id
        )
        VALUES (%s, %s, %s)
        ON CONFLICT (topic_id, concept_id)
        DO NOTHING
        """,
        [
            (tid, cid, run_id)
            for tid, cid in sorted(merged)
        ],
    )

    cur.execute(
        """
        SELECT
            candidate_id,
            topic_id,
            concept_id
        FROM enrichment.topic_concept_candidate
        WHERE topic_id = ANY(%s)
        """,
        (
            sorted({tid for tid, _ in merged}),
        ),
    )

    candidate_ids = {
        (row["topic_id"], row["concept_id"]):
            row["candidate_id"]
        for row in cur.fetchall()
    }

    require(
        set(merged) <= set(candidate_ids),
        "일부 후보 ID 조회 실패",
    )

    return candidate_ids


# ==================================================
# 07. 발견 근거 DB 적재
# ==================================================

def build_evidence_rows(
    run_id,
    merged,
    candidate_ids,
):

    result = []

    for key, row in merged.items():

        for method in sorted(row["methods"]):

            semantic = method == "SEMANTIC"

            if method == "WIKIDATA_SEARCH":

                payload = {
                    "wiki_evidence": row["wiki_evidence"],
                    "mapping_verified": False,
                }

            else:

                payload = {
                    "method": method,
                    "source_match_evidence": [
                        evidence
                        for evidence in row["match_evidence"]
                        if evidence.get("type") in (
                            {"RRF", "SEMANTIC"}
                            if semantic
                            else {method}
                        )
                    ],
                    "original_match_evidence": (
                        row["match_evidence"]
                    ),
                }

            payload["snapshot_reference"] = {
                "content_id": row["content_id"],
                "release_id": row["release_id"],
                "concept_label": row["concept_label"],
            }

            result.append((
                candidate_ids[key],
                run_id,
                method,

                row["candidate_tier"] if semantic else None,
                row["rrf_rank"] if semantic else None,
                row["rrf_score"] if semantic else None,

                row["name_similarity"] if semantic else None,
                row["anchor_similarity"] if semantic else None,

                row["content_df"],
                row["idf"],
                row["already_in_content"],

                Jsonb(payload),
            ))

    return result


def insert_evidence(cur, rows):

    cur.executemany(
        """
        INSERT INTO enrichment.topic_concept_evidence (
            candidate_id,
            run_id,
            method,
            candidate_tier,
            rrf_rank,
            rrf_score,
            name_similarity,
            anchor_similarity,
            concept_df,
            concept_idf,
            is_existing_content_concept,
            evidence_payload
        )
        VALUES (
            %s, %s, %s, %s,
            %s, %s, %s, %s,
            %s, %s, %s, %s
        )
        """,
        rows,
    )


# ==================================================
# 08. 적재 결과 검증
# ==================================================

def verify_run(cur, run_id, merged):

    cur.execute(
        """
        SELECT
            c.topic_id,
            c.concept_id,
            e.method
        FROM enrichment.topic_concept_evidence e
        JOIN enrichment.topic_concept_candidate c
          ON c.candidate_id = e.candidate_id
        WHERE e.run_id = %s
        """,
        (run_id,),
    )

    actual = {
        (
            row["topic_id"],
            row["concept_id"],
            row["method"],
        )
        for row in cur.fetchall()
    }

    expected = {
        (tid, cid, method)
        for (tid, cid), row in merged.items()
        for method in row["methods"]
    }

    require(
        actual == expected,
        "적재 후보 또는 발견 방식 불일치",
    )

    cur.execute(
        """
        SELECT
            method,
            COUNT(*) AS count
        FROM enrichment.topic_concept_evidence
        WHERE run_id = %s
        GROUP BY method
        ORDER BY method
        """,
        (run_id,),
    )

    return cur.fetchall()


# ==================================================
# 09. 메인
# ==================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--snapshot",
        default=DEFAULT_SNAPSHOT,
    )

    parser.add_argument(
        "--run",
        action="store_true",
    )

    args = parser.parse_args()

    topics, candidates, wiki, manifest = load_inputs(
        args.snapshot
    )

    with connect() as conn:

        with conn.cursor() as cur:

            cur.execute(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
            )

            cur.execute(
                "SET LOCAL lock_timeout = '5s'"
            )

            if args.run:

                cur.execute(
                    """
                    SELECT pg_advisory_xact_lock(3210806)
                    """
                )

            db_topics, concepts, existing = (
                load_database_context(cur, topics)
            )

            # 이번 고정 스냅샷의 검색 모집단 확인

            require(
                len(concepts) == 19443,
                "사전 개념 수가 분석 시점과 달라짐",
            )

            require(
                sum(
                    r["search_role"] == "TOPIC"
                    for r in concepts.values()
                ) == 19114,
                "검색 대상 개념 수가 분석 시점과 달라짐",
            )

            merged, new_count, existing_count = (
                merge_candidates(
                    candidates,
                    wiki,
                    db_topics,
                    concepts,
                    existing,
                )
            )

            methods = Counter(
                method
                for row in merged.values()
                for method in row["methods"]
            )

            summary = {
                "snapshot": args.snapshot,
                "topics": len(topics),
                "base_candidates": len(candidates),
                "wiki_new_candidates": new_count,
                "wiki_existing_evidence": existing_count,
                "total_candidates": len(merged),
                "method_counts": dict(methods),
                "total_evidence_rows": sum(methods.values()),
            }

            print("\n=== 적재 대상 ===")

            print(json.dumps(
                summary,
                ensure_ascii=False,
                indent=2,
            ))

            if not args.run:

                conn.rollback()

                print("\n[DRY RUN]")
                print("DB 변경 없음")
                print("API 호출 없음")

                return

            run_id, created = register_run(
                cur,
                args.snapshot,
                manifest,
                topics,
                merged,
                concepts,
            )

            if created:

                candidate_ids = insert_candidates(
                    cur,
                    run_id,
                    merged,
                )

                evidence_rows = build_evidence_rows(
                    run_id,
                    merged,
                    candidate_ids,
                )

                insert_evidence(
                    cur,
                    evidence_rows,
                )

            else:

                print("\n동일 실행 이력 존재")
                print("중복 INSERT 생략")

            verified = verify_run(
                cur,
                run_id,
                merged,
            )

            conn.commit()

            print("\n=== DB 적재 완료 ===")
            print("Run ID:", run_id)

            for row in verified:
                print(row)

            print("DB COMMIT 완료")
            print("서비스 공개 없음")
            print("API 호출 없음")


if __name__ == "__main__":
    main()