import argparse
import json
import math
import hashlib
from pathlib import Path
from collections import defaultdict, Counter

if __package__:
    from .sync_extraction import connect_local
else:
    from sync_extraction import connect_local
if __package__:
    from .rank_b04_evidence import normalized_idf, pair_key
else:
    from rank_b04_evidence import normalized_idf, pair_key

BASE = Path("data/enrichment/enrichment_v2/embeddings/topics")

def read(p):
    return json.loads(p.read_text())

def rows(p):
    with p.open() as f:
        yield from map(json.loads, f)

def sha(p):
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()

def write(p, data):
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2))

def anchors(t):
    return {
        a["normalized_name"].strip()
        for a in t["anchor_concepts"]
        if a.get("normalized_name")
    }

def load_topics(snapshot):
    p = BASE / snapshot
    hold = set(read(p / "b04_toc_hold_v1.json")["hold_topic_ids"])
    return {
        t["topic_id"]: t
        for t in read(p / "topics.json")
        if t["topic_id"] not in hold
    }

def build_idf(topics, concepts):
    population = len({
        t["content_id"] for t in topics.values()
    })
    anchor_df = defaultdict(set)
    concept_df = defaultdict(set)

    for tid, t in topics.items():
        cid = t["content_id"]

        for a in anchors(t):
            anchor_df[a].add(cid)

        for c in concepts.get(tid, set()):
            concept_df[c].add(cid)

    return {
        "population": population,
        "anchors": {
            k: normalized_idf(population, len(v))
            for k, v in sorted(anchor_df.items())
        },
        "concepts": {
            k: normalized_idf(population, len(v))
            for k, v in sorted(concept_df.items())
        }
    }

def load_concepts(conn, policy, release):
    assert isinstance(policy, int) and policy > 0

    result = defaultdict(set)

    query = f"""
        SELECT s.topic_id, s.concept_id
        FROM serving_integration_v1.topic_concept_link_p{policy}_snapshot s
        WHERE s.policy_id = %s
          AND NOT EXISTS (
              SELECT 1
              FROM dictionary_quality_v1.concept_access_policy a
              WHERE a.release_id = %s
                AND a.concept_id = s.concept_id
                AND a.action IN ('BLOCK', 'EXPLICIT_ONLY')
          )
    """

    for tid, cid in conn.execute(query, (policy, release)):
        result[tid].add(cid)

    return result

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--parent", required=True)
    parser.add_argument("--parent-candidate-dir", required=True)
    parser.add_argument("--b03-policy", type=int, required=True)
    args = parser.parse_args()

    from build_relations.enrichment_v2.pipeline.incremental.parent_context import resolve_final_dir

    old = resolve_final_dir(
        args.parent,
        candidate_dir=args.parent_candidate_dir,
    )
    new = BASE / args.snapshot / "service_topic_candidates_v1"
    out = new / "evidence_inputs_v1"

    assert not out.exists(), f"기존 결과 보존: {out}"

    parent_manifest = read(
        old / "evidence_ranking_v1"
        / "serving_policy_v1" / "manifest.json"
    )

    parent_embedding = read(
        BASE / args.parent / "metadata.json"
    )

    assert parent_manifest["snapshot_id"] == args.parent
    assert parent_manifest["candidate_dir"] == old.name
    assert parent_embedding["snapshot_id"] == args.parent

    parent_policy = parent_manifest["b03_policy"]
    parent_release = parent_manifest["dictionary_release_id"]

    assert isinstance(parent_policy, int)
    assert parent_policy > 0
    assert parent_release == parent_embedding["dictionary_release_id"]

    print("Parent B03 policy:", parent_policy)
    print("Parent dictionary release:", parent_release)

    old_topics = load_topics(args.parent)
    new_topics = load_topics(args.snapshot)

    with connect_local() as conn:
        conn.execute(
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
        )

        release = conn.execute("""
            SELECT DISTINCT release_id
            FROM dictionary_quality_v1.active_mapping
        """).fetchall()

        assert len(release) == 1
        release = release[0][0]

        old_concepts = load_concepts(
            conn, parent_policy, parent_release
        )
        new_concepts = load_concepts(
            conn, args.b03_policy, release
        )

    # 기존 IDF 산출 방식 재현
    expected = read(old / "evidence_ranking_v1/idf_weights.json")
    reproduced = build_idf(old_topics, old_concepts)

    assert reproduced["population"] == expected["population"]

    for kind in ("anchors", "concepts"):
        a, b = reproduced[kind], expected[kind]

        missing = b.keys() - a.keys()
        extra = a.keys() - b.keys()
        mismatch = sum(
            abs(a[k] - b[k]) > 1e-8
            for k in a.keys() & b.keys()
        )

        print("기존 IDF", kind, {
            "missing": len(missing),
            "extra": len(extra),
            "mismatch": mismatch
        })

        assert not missing and not extra and mismatch == 0

    idf = build_idf(new_topics, new_concepts)

    # 신규 후보 및 CE 입력 확인
    current = set()
    signatures = {}

    for r in rows(new / "candidates.jsonl"):
        k = pair_key(r)
        current.add(k)

        for s in ("a", "b"):
            tid = r[f"topic_{s}"]
            sig = (
                r[f"content_{s}"],
                r[f"topic_name_{s}"],
                r[f"context_{s}"]
            )

            if tid in signatures:
                assert signatures[tid] == sig
            signatures[tid] = sig

        a, b = k

        assert set(r["shared_anchors"]) == (
            anchors(new_topics[a]) & anchors(new_topics[b])
        )

        assert set(r["shared_b03_concepts"]) == (
            new_concepts[a] & new_concepts[b]
            if a in new_concepts and b in new_concepts
            else set()
        )

    # 기존 활성 관계 중 검색에서 누락된 고유 쌍
    missing = {
        tuple(sorted((
            r["source_topic_id"], r["target_topic_id"]
        )))
        for r in rows(
            old / "evidence_ranking_v1/"
                  "serving_policy_v1/serving_candidates.jsonl"
        )
        if r["proposed_serving_tier"] in ("PRIMARY", "EXPANSION")
    } - current

    counts = Counter()
    carry = []

    for r in rows(old / "candidates.jsonl"):
        k = pair_key(r)

        if k not in missing:
            continue

        a, b = k

        if a not in new_topics or b not in new_topics:
            counts["INELIGIBLE_TOPIC"] += 1
            continue

        if a not in signatures or b not in signatures:
            counts["INPUT_NOT_CONFIRMED"] += 1
            continue

        identical = all(
            signatures[r[f"topic_{s}"]] == (
                r[f"content_{s}"],
                r[f"topic_name_{s}"],
                r[f"context_{s}"]
            )
            for s in ("a", "b")
        )

        if not identical:
            counts["CHANGED_INPUT"] += 1
            continue

        shared_anchors = sorted(
            anchors(new_topics[a]) & anchors(new_topics[b])
        )
        shared_concepts = sorted(
            new_concepts.get(a, set())
            & new_concepts.get(b, set())
        )

        carry.append({
            "topic_a": a,
            "topic_b": b,
            "old_candidate": r,
            "shared_anchors": shared_anchors,
            "shared_b03_concepts": shared_concepts,
            "input_identical": True,
            "status": "PENDING_CACHE_AND_RISK_VALIDATION"
        })

        counts["REUSABLE_INPUT"] += 1

    assert sum(counts.values()) == len(missing)

    out.mkdir()

    write(out / "idf_weights.json", idf)

    with (out / "carry_over_plan.jsonl").open("w") as f:
        for r in carry:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    manifest = {
        "snapshot": args.snapshot,
        "parent": args.parent,
        "parent_b03_policy": parent_policy,
        "parent_dictionary_release_id": parent_release,
        "dictionary_release_id": release,
        "b03_policy": args.b03_policy,
        "eligible_topics": len(new_topics),
        "population": idf["population"],
        "anchor_count": len(idf["anchors"]),
        "concept_count": len(idf["concepts"]),
        "current_candidates": len(current),
        "missing_previous_pairs": len(missing),
        "carry_over": dict(counts),
        "candidate_sha256": sha(new / "candidates.jsonl"),
        "idf_sha256": sha(out / "idf_weights.json"),
        "carry_over_sha256": sha(out / "carry_over_plan.jsonl"),
        "db_changed": False
    }

    write(out / "manifest.json", manifest)
    print(json.dumps(manifest, ensure_ascii=False, indent=2))

if __name__ == "__main__":
    main()
