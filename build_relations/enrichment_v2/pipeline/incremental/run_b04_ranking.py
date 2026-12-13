import argparse
import json
import tempfile
from pathlib import Path
from collections import Counter

if __package__:
    from .prepare_b04_evidence import BASE, read, rows, sha, write
else:
    from prepare_b04_evidence import BASE, read, rows, sha, write
if __package__:
    from .merge_b04_carry import verify_cache
else:
    from merge_b04_carry import verify_cache
if __package__:
    from .rank_b04_evidence import (
        POLICY, SERVING_POLICY, HUB_POLICY, pair_key,
        configure_hub_demotion,
        rank_edges, apply_serving_policy
    )
else:
    from rank_b04_evidence import (
        POLICY, SERVING_POLICY, HUB_POLICY, pair_key,
        configure_hub_demotion,
        rank_edges, apply_serving_policy
    )

def write_rows(path, data):
    with path.open("w") as f:
        for r in data:
            f.write(json.dumps(
                r, ensure_ascii=False, allow_nan=False
            ) + "\n")

def hub_demotion_inputs(eligible):
    """Concept labels and central topics for the common-anchor demotion.

    Central topics: released topics whose extraction marked them 'central'
    (book topic v2 raw_topic.salience) and topics whose
    active topic_priority row (service_api_v1.topic_priority) is backed by a
    'central' salience. Missing tables mean no central protection.
    """
    if __package__:
        from .sync_extraction import connect_local
    else:
        from sync_extraction import connect_local

    concepts = sorted({
        c for r, _ in eligible for c in r["shared_b03_concepts"]
    })
    central, sources = set(), {}

    with connect_local() as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        labels = dict(conn.execute(
            "SELECT concept_id, concept_label FROM dictionary_v2.concept "
            "WHERE concept_id = ANY(%s)", (concepts,)
        ).fetchall())

        ids = [r[0] for r in conn.execute("""
            SELECT a.topic_id
            FROM enrichment.active_topics a
            JOIN enrichment.topic_candidate t USING (topic_id)
            WHERE t.raw_topic->>'salience' = 'central'
        """)]
        central.update(ids)
        sources["extraction_salience"] = len(ids)

        if conn.execute(
            "SELECT to_regclass('service_api_v1.topic_priority') IS NOT NULL "
            "AND to_regclass('serving_integration_v1.topic_priority_v1') IS NOT NULL"
        ).fetchone()[0]:
            ids = [r[0] for r in conn.execute("""
                SELECT substr(s.topic_key, 7)::bigint
                FROM service_api_v1.topic_priority v
                JOIN serving_integration_v1.topic_priority_v1 s
                  USING (policy_version, topic_key)
                WHERE s.salience = 'central'
            """)]
            central.update(ids)
            sources["topic_priority"] = len(ids)

    return {"labels": labels, "central": central, "sources": sources}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--candidate-dir", required=True)
    args = parser.parse_args()

    base = BASE / args.snapshot / args.candidate_dir
    out = base / "evidence_ranking_v1"

    assert not out.exists(), f"기존 결과 보존: {out}"

    plan, ce = verify_cache(base)
    provenance = read(base / "carry_provenance.json")

    candidate_path = base / "candidates.jsonl"
    score_path = base / "cross_encoder_v1/scored_candidates.jsonl"
    risk_dir = base / "risk_screening_v2"
    risk_path = risk_dir / "topic_pair_risks.jsonl"
    idf_path = base / "evidence_inputs_v1/idf_weights.json"

    risk = read(risk_dir / "summary.json")
    inputs = read(base / "evidence_inputs_v1/manifest.json")

    assert provenance["candidate_sha256"] == sha(candidate_path)
    assert provenance["score_sha256"] == sha(score_path)
    assert risk["source_candidate_sha256"] == sha(candidate_path)
    assert risk["source_score_sha256"] == sha(score_path)
    assert inputs["idf_sha256"] == sha(idf_path)
    assert inputs["snapshot"] == args.snapshot

    for name, digest in risk["output_sha256"].items():
        assert sha(risk_dir / name) == digest

    idf = read(idf_path)

    passed = set()
    risk_keys = set()

    for r in rows(risk_path):
        k = pair_key(r)
        assert k not in risk_keys
        risk_keys.add(k)

        if (
            r["semantic_exploration_eligible"]
            and r["work_pair_decision"] == "NO_RULE_TRIGGER"
            and not r["topic_risk_flags"]
        ):
            passed.add(k)

    scores = {}
    score_keys = set()

    for r in rows(score_path):
        k = pair_key(r)
        assert k not in score_keys
        score_keys.add(k)

        if k in passed and r["cross_encoder_score"] > -3:
            scores[k] = r

    assert risk_keys == score_keys
    assert len(score_keys) == ce["scored_count"]

    eligible = []
    candidate_keys = set()

    for r in rows(candidate_path):
        k = pair_key(r)
        assert k not in candidate_keys
        candidate_keys.add(k)

        assert r["content_a"] != r["content_b"]
        assert not r["relation_accepted"]
        assert not r["service_activated"]

        if k in scores:
            eligible.append((r, scores[k]))

    assert candidate_keys == score_keys
    assert len(eligible) == len(scores)

    hub = hub_demotion_inputs(eligible)
    configure_hub_demotion(idf["population"], hub["labels"], hub["central"])
    features, ranked = rank_edges(eligible, idf)
    serving = apply_serving_policy(ranked, features)

    active = [
        r for r in serving
        if r["proposed_serving_tier"] != "INACTIVE"
    ]

    seen_pairs = set()
    seen_contents = set()
    seen_ranks = set()

    for r in ranked:
        a = r["source_topic_id"]
        b = r["target_topic_id"]
        c = r["target_content_id"]
        rank = r["source_topic_rank"]

        assert tuple(sorted((a, b))) in scores
        assert (a, b) not in seen_pairs
        assert (a, c) not in seen_contents
        assert (a, rank) not in seen_ranks
        assert 1 <= rank <= 5

        seen_pairs.add((a, b))
        seen_contents.add((a, c))
        seen_ranks.add((a, rank))

    for r in active:
        assert r["proposed_serving_tier"] in (
            "PRIMARY", "EXPANSION"
        )
        assert not r["relation_accepted"]
        assert not r["service_activated"]
        assert not r["quality_gate_passed"]

    with tempfile.TemporaryDirectory(dir=base) as tmp:
        stage = Path(tmp) / "result"
        stage.mkdir()

        serving_dir = stage / "serving_policy_v1"
        serving_dir.mkdir()

        write(stage / "idf_weights.json", idf)

        write_rows(
            stage / "pair_features.jsonl",
            (features[k] for k in sorted(features))
        )

        write_rows(stage / "ranked_topic_edges.jsonl", ranked)

        write_rows(
            serving_dir / "serving_candidates.jsonl", active
        )

        tiers = Counter(
            r["proposed_serving_tier"] for r in serving
        )

        summary = {
            "snapshot_id": args.snapshot,
            "candidate_dir": args.candidate_dir,
            "policy_version": POLICY,
            "serving_policy_version": SERVING_POLICY,
            "dictionary_release_id": inputs["dictionary_release_id"],
            "b03_policy": inputs["b03_policy"],
            "df_unit": "DISTINCT_CONTENT",
            "population": idf["population"],
            "candidate_count": len(candidate_keys),
            "eligible_pair_count": len(eligible),
            "pair_tiers": dict(Counter(
                r["tier"] for r in features.values()
            )),
            "ranked_count": len(ranked),
            "serving_tiers": dict(tiers),
            "serving_count": len(active),
            "carry_over_serving_count": sum(
                r["candidate_origin"] == "CARRY_OVER"
                for r in active
            ),
            "connected_contents": len({
                r[k] for r in active
                for k in ("source_content_id", "target_content_id")
            }),
            "input_sha256": {
                "candidates": sha(candidate_path),
                "scores": sha(score_path),
                "risks": sha(risk_path),
                "idf": sha(idf_path),
                "carry_provenance": sha(
                    base / "carry_provenance.json"
                )
            },
            "output_sha256": {
                "features": sha(stage / "pair_features.jsonl"),
                "ranked": sha(stage / "ranked_topic_edges.jsonl"),
                "serving": sha(
                    serving_dir / "serving_candidates.jsonl"
                )
            },
            "hub_demotion_policy": HUB_POLICY,
            "hub_central_topics": len(hub["central"]),
            "hub_central_sources": hub["sources"],
            "quality_gate_passed": False,
            "service_activated": False,
            "db_changed": False
        }

        write(stage / "summary.json", summary)

        write(serving_dir / "manifest.json", {
            **summary,
            "policy_version": SERVING_POLICY,
            "primary_count": tiers["PRIMARY"],
            "expansion_count": tiers["EXPANSION"],
            "inactive_count": tiers["INACTIVE"]
        })

        stage.rename(out)

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("PASS")

if __name__ == "__main__":
    main()
