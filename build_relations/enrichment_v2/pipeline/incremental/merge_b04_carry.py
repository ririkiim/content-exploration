import argparse
import json
import shutil
import tempfile
from pathlib import Path
from collections import Counter

if __package__:
    from .prepare_b04_evidence import BASE, read, rows, sha, write
else:
    from prepare_b04_evidence import BASE, read, rows, sha, write
if __package__:
    from .rank_b04_evidence import pair_key
else:
    from rank_b04_evidence import pair_key

def verify_cache(base):
    ce = base / "cross_encoder_v1"
    plan = read(ce / "scoring_plan.json")
    summary = read(ce / "summary.json")

    assert summary["cross_encoder_completed"]
    assert sha(ce / "scoring_plan.json") == summary["plan_sha256"]
    assert sha(ce / "scored_candidates.jsonl") == summary["output_sha256"]
    assert sha(base / "candidates.jsonl") == plan["candidate_file_sha256"]

    return plan, summary

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--parent", required=True)
    parser.add_argument("--parent-candidate-dir", required=True)
    args = parser.parse_args()

    from build_relations.enrichment_v2.pipeline.incremental.parent_context import resolve_final_dir

    old = resolve_final_dir(
        args.parent,
        candidate_dir=args.parent_candidate_dir,
    )
    new = BASE / args.snapshot / "service_topic_candidates_v1"
    out = new.parent / "service_topic_candidates_v2"
    inputs = new / "evidence_inputs_v1"

    assert not out.exists()

    old_original = old.parent / "service_topic_candidates_v1"
    old_plan, _ = verify_cache(old_original)

    # Validate the actual parent serving artifact.
    old_final_plan, old_summary = verify_cache(old)

    provenance = read(old / "carry_provenance.json")

    assert provenance["candidate_sha256"] == (
        old_final_plan["candidate_file_sha256"]
    )

    assert provenance["score_sha256"] == (
        old_summary["output_sha256"]
    )

    print("Parent original CE cache: PASS")
    print("Parent final CE cache: PASS")
    print("Parent carry provenance: PASS")

    new_plan, new_summary = verify_cache(new)

    for k in (
        "model_id", "model_revision", "device", "dtype",
        "max_length", "batch_size", "score_method",
        "torch_version", "transformers_version",
        "scorer_code_sha256"
    ):
        assert old_plan[k] == old_final_plan[k], k
        assert old_final_plan[k] == new_plan[k], k

    manifest = read(inputs / "manifest.json")

    assert sha(new / "candidates.jsonl") == manifest["candidate_sha256"]
    assert sha(inputs / "idf_weights.json") == manifest["idf_sha256"]
    assert sha(inputs / "carry_over_plan.jsonl") == manifest["carry_over_sha256"]

    carry_plan = list(rows(inputs / "carry_over_plan.jsonl"))
    wanted = {pair_key(r) for r in carry_plan}

    old_scores = {
        pair_key(r): r
        for r in rows(old / "cross_encoder_v1/scored_candidates.jsonl")
        if pair_key(r) in wanted
    }

    assert old_scores.keys() == wanted

    current = list(rows(new / "candidates.jsonl"))
    current_keys = {pair_key(r) for r in current}
    assert not current_keys & wanted

    carry_topics = {t for k in wanted for t in k}
    metadata = {}

    for r in current:
        for s in ("a", "b"):
            tid = r[f"topic_{s}"]

            if tid not in carry_topics:
                continue

            metadata[tid] = {
                k[:-2]: v
                for k, v in r.items()
                if k.endswith(f"_{s}")
            }

    carry = []
    carry_scores = []

    for p in carry_plan:
        r = dict(p["old_candidate"])
        k = pair_key(r)

        for s in ("a", "b"):
            m = metadata[r[f"topic_{s}"]]

            for field in ("topic_name", "context", "content"):
                assert r[f"{field}_{s}"] == m[field]

            for field in (
                "title", "release_year", "content_type"
            ):
                r[f"{field}_{s}"] = m[field]

        r["shared_anchors"] = p["shared_anchors"]
        r["shared_b03_concepts"] = p["shared_b03_concepts"]
        r["shared_anchor_count"] = len(r["shared_anchors"])
        r["shared_b03_concept_count"] = len(r["shared_b03_concepts"])

        r["previous_discovery_methods"] = r["discovery_methods"]
        r["previous_ranks"] = r["ranks"]
        r["discovery_methods"] = ["CARRY_OVER"]
        r["ranks"] = dict.fromkeys(r["ranks"])
        r["name_reciprocal_top_k"] = False
        r["name_context_reciprocal_top_k"] = False

        r["candidate_origin"] = "CARRY_OVER"
        r["b03_coverage"] = "BOTH_COVERED"
        r["relation_accepted"] = False
        r["service_activated"] = False

        score = dict(old_scores[k])
        assert score["cross_encoder_score"] > -3

        for field in (
            "shared_anchor_count",
            "shared_b03_concept_count",
            "name_similarity",
            "name_context_similarity",
            "b03_coverage"
        ):
            score[field] = r[field]

        score["risk_screening_status"] = "NOT_SCREENED"
        score["relation_accepted"] = False
        score["service_activated"] = False

        carry.append(r)
        carry_scores.append(score)

    combined = sorted(current + carry, key=pair_key)

    scores = sorted(
        list(rows(new / "cross_encoder_v1/scored_candidates.jsonl"))
        + carry_scores,
        key=pair_key
    )

    assert len(combined) == len(scores)
    assert len(combined) == len(current_keys | wanted)
    assert all(
        pair_key(a) == pair_key(b)
        for a, b in zip(combined, scores)
    )

    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        stage = Path(tmp) / "result"
        stage.mkdir()
        ce = stage / "cross_encoder_v1"
        ce.mkdir()

        for path, data in (
            (stage / "candidates.jsonl", combined),
            (ce / "scored_candidates.jsonl", scores)
        ):
            with path.open("w") as f:
                for r in data:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")

        summary = read(new / "summary.json")
        summary.update({
            "candidate_strategy": "CURRENT_TOP_K_PLUS_CARRY_OVER",
            "candidate_count": len(combined),
            "current_candidate_count": len(current),
            "carry_over_count": len(carry),
            "unique_content_pairs": len({
                tuple(sorted((r["content_a"], r["content_b"])))
                for r in combined
            }),
            "candidate_file_sha256": sha(stage / "candidates.jsonl"),
            "candidate_origin_counts": dict(Counter(
                r.get("candidate_origin", "CURRENT")
                for r in combined
            ))
        })

        write(stage / "summary.json", summary)

        plan = {
            **new_plan,
            "scoring_mode": "VERIFIED_CACHE_MERGE",
            "candidate_count": len(combined),
            "candidate_file_sha256": summary["candidate_file_sha256"],
            "carry_over_count": len(carry),
            "carry_source_score_sha256": old_summary["output_sha256"],
            "current_source_score_sha256": new_summary["output_sha256"]
        }

        write(ce / "scoring_plan.json", plan)

        write(ce / "summary.json", {
            "candidate_count": len(combined),
            "scored_count": len(scores),
            "directional_score_count": 2 * len(scores),
            "cross_encoder_completed": True,
            "score_band_counts": dict(Counter(
                r["score_band"] for r in scores
            )),
            "plan_sha256": sha(ce / "scoring_plan.json"),
            "output_sha256": sha(ce / "scored_candidates.jsonl"),
            "risk_screening_completed": False,
            "model_inference_performed": False,
            "service_activated": False,
            "db_changed": False
        })

        shutil.copytree(inputs, stage / "evidence_inputs_v1")
        stage.rename(out)

    print("CE 캐시 호환성 PASS")
    print("통합 후보:", len(combined))
    print("고유 콘텐츠 쌍:", summary["unique_content_pairs"])
    print("Carry-over:", len(carry))
    print("CE 신규 계산: 0")
    print("저장:", out)
    print("DB 변경 없음")

if __name__ == "__main__":
    main()
