import os
import argparse
import re

from build_relations.enrichment_v2.pipeline.incremental.sync_extraction import connect_local
import sys
import json
import hashlib
import importlib.util
from pathlib import Path
from collections import Counter, defaultdict
from datetime import datetime, timezone

import psycopg
from psycopg.rows import dict_row

BASE = (
    Path(__file__).resolve().parents[2]
    / "embedding" / "incremental"
)

parser = argparse.ArgumentParser()
parser.add_argument("--embedding-dir", type=Path, required=True)
parser.add_argument("--parent-policy", type=int, required=True)
args = parser.parse_args()

embedding_meta = json.loads(
    (args.embedding_dir / "metadata.json").read_text()
)

PARENT_POLICY = args.parent_policy

spec = importlib.util.spec_from_file_location(
    "b03_legacy",
    BASE.parent / "13_extend_provisional_links.py"
)
legacy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(legacy)

def digest(data):
    return hashlib.sha256(
        json.dumps(
            data, ensure_ascii=False,
            sort_keys=True, default=str
        ).encode()
    ).hexdigest()

def write_jsonl(path, rows):
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(
                row, ensure_ascii=False, default=str
            ) + "\n")

with connect_local() as conn:
    conn.row_factory = dict_row
    conn.execute(
        "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY"
    )
    conn.execute(
        "SET LOCAL max_parallel_workers_per_gather=0"
    )
    conn.execute("SET LOCAL statement_timeout='180s'")

    def query(sql, params=None):
        return conn.execute(sql, params).fetchall()

    releases = query("""
        SELECT DISTINCT release_id
        FROM dictionary_quality_v1.active_mapping
    """)

    assert len(releases) == 1
    RELEASE = releases[0]["release_id"]

    assert RELEASE == embedding_meta["dictionary_release_id"]

    definition = query("""
        SELECT pg_get_viewdef(
            'serving_v1.topic_concept'::regclass,true
        ) AS definition
    """)[0]["definition"]

    policies = set(map(int, re.findall(
        r"\bd\.policy_id\s*=\s*(\d+)",
        definition
    )))

    assert policies == {PARENT_POLICY}, (
        "Service parent policy mismatch", policies
    )

    topics = query("""
        SELECT *
        FROM content_policy_v1.relation_topics
        ORDER BY topic_id
    """)

    assert len(topics) == embedding_meta["topic_count"]
    assert digest(topics) == embedding_meta["canonical_topic_sha256"]

    identity_rows = query("""
        SELECT concept_id, canonical_concept_id
        FROM dictionary_quality_v1.identity_mapping
        WHERE release_id = %s
    """, (RELEASE,))

    identity = {
        r["concept_id"]: r["canonical_concept_id"]
        for r in identity_rows
    }

    assert identity, "개념 통합 정책 누락"

    def canonical(cid):
        seen = set()
        while cid in identity and identity[cid] != cid:
            assert cid not in seen, "개념 통합 순환"
            seen.add(cid)
            cid = identity[cid]
        return cid

    nodes = query("""
        SELECT
            native_id AS concept_id,
            display_label AS concept_label,
            properties->>'search_role' AS search_role,
            properties->>'access_action' AS access_action
        FROM serving_v2.node
        WHERE node_type = 'CONCEPT'
        ORDER BY native_id
    """)

    access_rows = query("""
        SELECT concept_id, action, release_id
        FROM dictionary_quality_v1.active_access_policy
    """)

    role_rows = query("""
        SELECT concept_id, new_role, release_id
        FROM dictionary_quality_v1.active_role_override
    """)

    access = defaultdict(set)
    for r in access_rows:
        access[canonical(r["concept_id"])].add(r["action"])

    concept_map = {}
    for r in nodes:
        cid = r["concept_id"]
        assert canonical(cid) == cid, "별칭 노드 잔존"
        if r["access_action"]:
            access[cid].add(r["access_action"])

        concept_map[cid] = {
            "label": r["concept_label"],
            "role": r["search_role"]
        }

    assert concept_map, "서비스 개념 사전 누락"

    for r in role_rows:
        cid = canonical(r["concept_id"])
        if cid in concept_map:
            assert (
                concept_map[cid]["role"] == r["new_role"]
            ), "최신 역할 정책 불일치"

    exact_index = defaultdict(set)
    normalized_index = defaultdict(set)
    term_map = defaultdict(set)

    def add_label(label, cid):
        if not label or not label.strip():
            return
        if cid not in concept_map:
            return
        exact_index[label.strip()].add(cid)
        normalized_index[
            legacy.normalize_text(label)
        ].add(cid)

    for cid, data in concept_map.items():
        add_label(data["label"], cid)

    original_concepts = query("""
        SELECT concept_id, concept_label
        FROM dictionary_v2.concept
        ORDER BY concept_id
    """)

    for r in original_concepts:
        add_label(
            r["concept_label"],
            canonical(r["concept_id"])
        )

    terms = query("""
        SELECT
            t.term_id,
            t.normalized_term,
            tc.concept_id
        FROM dictionary_v2.term t
        JOIN dictionary_v2.term_concept tc
            ON tc.term_id = t.term_id
        WHERE tc.mapping_method = 'SEED_1TO1'
          AND tc.mapping_status = 'PROVISIONAL'
        ORDER BY t.term_id, tc.concept_id
    """)

    for r in terms:
        cid = canonical(r["concept_id"])
        if cid not in concept_map:
            continue
        term_map[r["term_id"]].add(cid)
        add_label(r["normalized_term"], cid)

    memberships = query("""
        SELECT DISTINCT content_id, concept_id
        FROM serving_v1.content_concept
        ORDER BY content_id, concept_id
    """)

    own = defaultdict(set)
    df = Counter()

    for r in memberships:
        cid = canonical(r["concept_id"])
        if cid not in concept_map:
            continue
        own[r["content_id"]].add(cid)

    for ids in own.values():
        df.update(ids)

    assert own, "콘텐츠 개념 연결 누락"

    old = query("""
        SELECT
            c.topic_id,
            c.concept_id,
            d.status,
            d.decision_id, d.evidence_run_id
        FROM enrichment.concept_link_decision d
        JOIN enrichment.topic_concept_candidate c
            ON c.candidate_id = d.candidate_id
        WHERE d.policy_id = %s
        ORDER BY d.decision_id
    """, (PARENT_POLICY,))

    conn.rollback()

old_accepted = {
    (r["topic_id"], canonical(r["concept_id"]))
    for r in old if r["status"] == "ACCEPTED"
}

old_held = {
    (r["topic_id"], canonical(r["concept_id"]))
    for r in old if r["status"] != "ACCEPTED"
}

old_accepted_raw = sum(
    r["status"] == "ACCEPTED" for r in old
)

parent_runs = sorted({
    r["evidence_run_id"] for r in old
})

assert old_accepted_raw > 0

history_conflicts = old_accepted & old_held

# 원본 스냅샷은 그대로 보존하고,
# 후보 계산용 입력에서만 대표 개념 ID로 변환한다.
work_topics = json.loads(json.dumps(topics, default=str))

for t in work_topics:
    for k in t["source_keywords"]:
        k["concept_ids_at_extraction"] = sorted({
            canonical(cid)
            for cid in k.get("concept_ids_at_extraction", [])
        })

dictionary = (
    concept_map,
    exact_index,
    normalized_index,
    term_map,
    df,
    len(own),
    own
)

merged, conflicts = legacy.generate_candidates(
    work_topics, dictionary
)

media = {
    t["topic_id"]: t["content_type"]
    for t in topics
}

counts = Counter()
by_media = defaultdict(Counter)
new_rows = []
processing = defaultdict(Counter)

for row in merged.values():
    tid = row["topic_id"]
    cid = row["concept_id"]
    key = (tid, cid)

    if key in history_conflicts:
        status = "EXISTING_CONFLICT"
    elif key in old_accepted and (
        "BLOCK" in access[cid]
        or concept_map[cid]["role"] != "TOPIC"
    ):
        status = "EXISTING_RESTRICTED"
    elif key in old_accepted:
        status = "EXISTING_ACCEPTED"
    elif key in old_held:
        status = "EXISTING_HELD"
    elif "BLOCK" in access[cid]:
        status = "BLOCKED"
    elif row["decision_status"] == "HELD":
        status = "HELD"
    elif "EXPLICIT_ONLY" in access[cid]:
        status = "EXPLICIT_ONLY"
    else:
        status = "NEW_ACCEPTED"

    row["incremental_status"] = status
    counts[status] += 1
    by_media[media[tid]][status] += 1
    processing[tid][status] += 1

    if status not in (
        "EXISTING_ACCEPTED",
        "EXISTING_HELD",
        "EXISTING_CONFLICT",
        "EXISTING_RESTRICTED"
    ):
        new_rows.append(row)

old_by_topic = defaultdict(set)
for tid, cid in old_accepted:
    old_by_topic[tid].add(cid)

history = []
for t in topics:
    tid = t["topic_id"]
    result = dict(processing[tid])
    history.append({
        "topic_id": tid,
        "content_id": t["content_id"],
        "release_id": t["release_id"],
        "content_type": t["content_type"],
        "input_hash": digest(t),
        "candidate_counts": result,
        "existing_accepted": len(old_by_topic[tid]),
        "status": (
            "PROCESSED"
            if result or old_by_topic[tid]
            else "NO_CANDIDATE"
        )
    })

snapshot = embedding_meta["snapshot_id"]

out = BASE / "results" / snapshot
out.mkdir(parents=True, exist_ok=False)

write_jsonl(out / "topics.jsonl", topics)
write_jsonl(out / "candidates.jsonl", new_rows)
write_jsonl(out / "conflicts.jsonl", conflicts)
write_jsonl(out / "processing.jsonl", history)

manifest = {
    "snapshot_id": snapshot,
    "dictionary_release": RELEASE,
    "parent_policy_id": PARENT_POLICY,
    "parent_evidence_run_ids": parent_runs,
    "history_conflict_count": len(history_conflicts),
    "topics": len(topics),
    "contents": len({
        t["content_id"] for t in topics
    }),
    "dictionary_concepts": len(concept_map),
    "old_accepted_raw": old_accepted_raw,
    "old_accepted_canonical": len(old_accepted),
    "candidate_counts": dict(counts),
    "by_media": {
        k: dict(v) for k, v in by_media.items()
    },
    "processing_counts": dict(Counter(
        r["status"] for r in history
    )),
    "conflicts": dict(Counter(
        r["type"] for r in conflicts
    )),
    "topic_hash": digest(topics),
    "dictionary_hash": digest({
        "nodes": nodes,
        "identity": identity_rows,
        "roles": role_rows,
        "access": access_rows,
        "labels": original_concepts,
        "terms": terms,
        "memberships": memberships
    }),
    "llm_called": False,
    "embedding_called": False,
    "db_changed": False
}

(out / "manifest.json").write_text(
    json.dumps(
        manifest, ensure_ascii=False, indent=2
    )
)

(BASE / "latest_incremental_snapshot.txt").write_text(snapshot)

print(json.dumps(
    manifest, ensure_ascii=False, indent=2
))
print("저장:", out)
