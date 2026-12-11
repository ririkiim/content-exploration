import csv
import hashlib
import json
import math
import os
import re
import unicodedata

from collections import Counter, defaultdict
from pathlib import Path

import psycopg


ROOT = Path(__file__).resolve().parents[3]

TOPIC_ROOT = (
    ROOT
    / "data/enrichment/enrichment_v2/embeddings/topics"
)

POLICY_VERSION = "concept-candidate-enrichment-v1"


# ==================================================
# 1. 문자열 정규화
# ==================================================

def normalize_text(text):
    text = unicodedata.normalize(
        "NFKC", text
    ).casefold()

    return re.sub(r"\s+", "", text)


def sha256_file(path):
    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


# ==================================================
# 2. 기존 검색 결과 로드
# ==================================================

def load_inputs():
    snapshots = sorted(
        p for p in TOPIC_ROOT.iterdir()
        if p.is_dir()
        and (p / "concept_search_v1/summary.json").exists()
    )

    if not snapshots:
        raise RuntimeError("B03 검색 결과 없음")

    snapshot = snapshots[-1]

    search_dir = snapshot / "concept_search_v1"

    metadata = json.loads(
        (snapshot / "metadata.json").read_text()
    )

    summary = json.loads(
        (search_dir / "summary.json").read_text()
    )

    topics_path = snapshot / "topics.json"

    if sha256_file(topics_path) != metadata["input_sha256"]:
        raise ValueError("토픽 원본 해시 불일치")

    if (
        summary["topic_vector_sha256"]
        != metadata["vector_sha256"]
    ):
        raise ValueError("검색 스냅샷 불일치")

    topics = json.loads(
        topics_path.read_text(encoding="utf-8")
    )

    with (search_dir / "rrf_candidates.csv").open(
        encoding="utf-8-sig",
        newline="",
    ) as f:
        rrf_rows = list(csv.DictReader(f))

    if len(rrf_rows) != summary["rrf_candidates"]:
        raise ValueError("RRF 후보 개수 불일치")

    return snapshot, topics, rrf_rows


# ==================================================
# 3. 현재 사전 및 등장 빈도 조회
# ==================================================

def load_dictionary():
    with psycopg.connect(
        os.environ["ENRICHMENT_DB_DSN"]
    ) as conn:

        conn.execute(
            "SET TRANSACTION ISOLATION LEVEL "
            "REPEATABLE READ READ ONLY"
        )

        concepts = conn.execute("""
            SELECT
                c.concept_id,
                c.concept_label,
                r.search_role
            FROM dictionary_v2.concept c
            JOIN dictionary_v2.concept_role_v2 r
                ON c.concept_id = r.concept_id
        """).fetchall()

        terms = conn.execute("""
            SELECT
                t.term_id,
                t.normalized_term,
                tc.concept_id,
                tc.mapping_method,
                tc.mapping_status
            FROM dictionary_v2.term t
            JOIN dictionary_v2.term_concept tc
                ON t.term_id = tc.term_id
        """).fetchall()

        content_rows = conn.execute("""
            SELECT DISTINCT
                content_id,
                concept_id
            FROM dictionary_v2.content_concept_v1
        """).fetchall()

    concept_map = {
        cid: {
            "label": label,
            "role": role,
        }
        for cid, label, role in concepts
    }

    exact_index = defaultdict(set)
    normalized_index = defaultdict(set)
    term_map = defaultdict(set)

    for cid, label, role in concepts:
        exact_index[label.strip()].add(cid)

        normalized_index[
            normalize_text(label)
        ].add(cid)

    for tid, label, cid, method, status in terms:

        # 현재 확인된 기존 매핑만 활용
        if (method, status) != (
            "SEED_1TO1", "PROVISIONAL"
        ):
            continue

        term_map[tid].add(cid)

        exact_index[label.strip()].add(cid)

        normalized_index[
            normalize_text(label)
        ].add(cid)

    df = Counter()
    content_ids = set()
    own_concepts = defaultdict(set)

    for content_id, concept_id in content_rows:
        content_ids.add(content_id)
        df[concept_id] += 1
        own_concepts[content_id].add(concept_id)

    return (
        concept_map,
        exact_index,
        normalized_index,
        term_map,
        df,
        len(content_ids),
        own_concepts,
    )


# ==================================================
# 4. 후보 통합
# ==================================================

def merge_candidates(
    topics,
    rrf_rows,
    concept_map,
    exact_index,
    normalized_index,
    term_map,
    df,
    total_contents,
    own_concepts,
):
    candidates = {}
    conflicts = []

    topic_map = {
        t["topic_id"]: t
        for t in topics
    }

    def add(topic, cid, method, evidence):

        if cid not in concept_map:
            return None

        if concept_map[cid]["role"] != "TOPIC":
            return None

        key = (topic["topic_id"], cid)

        if key not in candidates:
            candidates[key] = {
                "topic_id": topic["topic_id"],
                "content_id": topic["content_id"],
                "release_id": topic["release_id"],
                "topic_name": topic["original_name"],
                "context": topic["context_text"],
                "concept_id": cid,
                "concept_label": concept_map[cid]["label"],
                "methods": set(),
                "match_evidence": [],
                "rrf_rank": None,
                "rrf_score": None,
                "name_similarity": None,
                "anchor_similarity": None,
                "candidate_tier": None,
                "already_in_content": (
                    cid in own_concepts[topic["content_id"]]
                ),
                "content_df": df[cid],
                "idf": (
                    math.log(
                        (total_contents + 1)
                        / (df[cid] + 1)
                    ) + 1
                ),
                "status": "CANDIDATE",
            }

        row = candidates[key]

        row["methods"].add(method)

        if evidence not in row["match_evidence"]:
            row["match_evidence"].append(evidence)

        return row

    # ----------------------------------------------
    # A. 기존 RRF 검색 결과 보존
    # ----------------------------------------------

    for r in rrf_rows:

        topic = topic_map[int(r["topic_id"])]

        if topic["content_id"] != int(r["content_id"]):
            raise ValueError("작품 ID 불일치")

        cid = r["concept_id"]

        if cid not in concept_map:
            raise ValueError(f"사전 개념 누락: {cid}")

        if concept_map[cid]["label"] != r["concept_label"]:
            raise ValueError(f"사전 라벨 변경: {cid}")

        row = add(
            topic,
            cid,
            "SEMANTIC",
            {
                "type": "RRF",
                "matched_anchor": r["matched_anchor"],
            },
        )

        if row is None:
            raise ValueError(
                f"기존 검색 대상 역할 변경: {cid}"
            )

        row.update({
            "rrf_rank": int(r["rrf_rank"]),
            "rrf_score": float(r["rrf_score"]),
            "name_similarity": float(
                r["name_similarity"]
            ),
            "anchor_similarity": float(
                r["anchor_similarity"]
            ),
            "candidate_tier": r["candidate_tier"],
        })

    # ----------------------------------------------
    # B. SOURCE_KEYWORD
    # ----------------------------------------------

    for topic in topics:

        for keyword in topic["source_keywords"]:

            tid = keyword.get("term_id")

            snapshot_ids = set(
                keyword.get(
                    "concept_ids_at_extraction", []
                )
            )

            current_ids = term_map.get(tid, set())

            if (
                not current_ids
                or current_ids != snapshot_ids
                or len(current_ids) != 1
            ):
                conflicts.append({
                    "topic_id": topic["topic_id"],
                    "type": "SOURCE_MAPPING_CONFLICT",
                    "label": keyword.get("label"),
                    "snapshot_ids": sorted(snapshot_ids),
                    "current_ids": sorted(current_ids),
                })

                continue

            cid = next(iter(current_ids))

            if cid not in own_concepts[topic["content_id"]]:
                conflicts.append({
                    "topic_id": topic["topic_id"],
                    "type": "SOURCE_NOT_IN_CONTENT",
                    "concept_id": cid,
                })

                continue

            add(
                topic,
                cid,
                "SOURCE_KEYWORD",
                {
                    "type": "SOURCE_KEYWORD",
                    "term_id": tid,
                    "label": keyword.get("label"),
                    "sources": keyword.get("sources"),
                },
            )

    # ----------------------------------------------
    # C. EXACT / NORMALIZED
    # ----------------------------------------------

    for topic in topics:

        for anchor in topic["anchor_concepts"]:

            label = anchor["normalized_name"].strip()

            if not label:
                continue

            exact_ids = exact_index.get(label, set())

            normalized_ids = normalized_index.get(
                normalize_text(label), set()
            )

            if exact_ids:
                matched = exact_ids
                method = "EXACT"

            else:
                matched = normalized_ids
                method = "NORMALIZED"

            if len(matched) > 1:
                conflicts.append({
                    "topic_id": topic["topic_id"],
                    "type": "AMBIGUOUS_" + method,
                    "anchor": label,
                    "concept_ids": sorted(matched),
                })

                continue

            for cid in matched:

                add(
                    topic,
                    cid,
                    method,
                    {
                        "type": method,
                        "anchor": label,
                        "concept_label": (
                            concept_map[cid]["label"]
                        ),
                    },
                )

    return list(candidates.values()), conflicts


# ==================================================
# 5. 결과 저장 및 통계
# ==================================================

def main():

    snapshot, topics, rrf_rows = load_inputs()

    print("=== 입력 ===")
    print("스냅샷:", snapshot.name)
    print("토픽 수:", len(topics))
    print("RRF 후보:", len(rrf_rows))

    dictionary = load_dictionary()

    total_contents = dictionary[5]

    if total_contents == 0:
        raise ValueError("IDF 대상 작품 없음")

    rows, conflicts = merge_candidates(
        topics,
        rrf_rows,
        *dictionary,
    )

    method_counts = Counter()
    combination_counts = Counter()
    nonsemantic_topics = set()
    new_nonsemantic_topics = set()

    nonsemantic_only = 0
    new_nonsemantic_only = 0

    for row in rows:

        methods = sorted(row["methods"])

        method_counts.update(methods)

        combination_counts[
            "+".join(methods)
        ] += 1

        if set(methods) - {"SEMANTIC"}:
            nonsemantic_topics.add(row["topic_id"])

            if not row["already_in_content"]:
                new_nonsemantic_topics.add(
                    row["topic_id"]
                )

        if "SEMANTIC" not in methods:
            nonsemantic_only += 1

            if not row["already_in_content"]:
                new_nonsemantic_only += 1

        row["methods"] = methods

    summary = {
        "snapshot": snapshot.name,
        "policy_version": POLICY_VERSION,
        "topic_count": len(topics),
        "idf_corpus_contents": total_contents,
        "idf_formula": "ln((N+1)/(df+1))+1",
        "idf_scope": "existing_dictionary_coverage",
        "rrf_candidates": len(rrf_rows),
        "merged_candidates": len(rows),
        "method_counts": dict(method_counts),
        "method_combinations": dict(
            combination_counts
        ),
        "nonsemantic_only_candidates": (
            nonsemantic_only
        ),
        "new_nonsemantic_only_candidates": (
            new_nonsemantic_only
        ),
        "topics_with_nonsemantic_match": len(
            nonsemantic_topics
        ),
        "topics_with_new_nonsemantic_match": len(
            new_nonsemantic_topics
        ),
        "conflict_count": len(conflicts),
        "conflict_types": dict(Counter(
            c["type"] for c in conflicts
        )),
        "zero_df_candidates": sum(
            r["content_df"] == 0
            for r in rows
        ),
        "semantic_verified": False,
        "published": False,
    }

    output = snapshot / "concept_candidates_v2"
    output.mkdir(exist_ok=False)

    rows.sort(
        key=lambda r: (
            r["topic_id"],
            r["concept_id"],
        )
    )

    (output / "candidates.json").write_text(
        json.dumps(
            rows,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    (output / "conflicts.json").write_text(
        json.dumps(
            conflicts,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    if rows:

        with (output / "candidates.csv").open(
            "w",
            encoding="utf-8-sig",
            newline="",
        ) as f:

            writer = csv.DictWriter(
                f,
                fieldnames=list(rows[0]),
            )

            writer.writeheader()

            for row in rows:

                csv_row = dict(row)

                csv_row["methods"] = "|".join(
                    row["methods"]
                )

                csv_row["match_evidence"] = (
                    json.dumps(
                        row["match_evidence"],
                        ensure_ascii=False,
                    )
                )

                writer.writerow(csv_row)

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
    print("LLM 호출 없음")
    print("관계 자동 확정 없음")


if __name__ == "__main__":
    main()