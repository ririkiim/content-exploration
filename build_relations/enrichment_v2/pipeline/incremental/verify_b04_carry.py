import argparse
import json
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
    from .rank_b04_evidence import pair_key
else:
    from rank_b04_evidence import pair_key

def signature(r):
    return tuple(
        r[f"{field}_{side}"]
        for side in ("a", "b")
        for field in ("content", "topic_name", "context")
    )

def score_signature(r):
    return tuple(r[k] for k in (
        "cross_encoder_ab", "cross_encoder_ba",
        "cross_encoder_score", "directional_difference",
        "input_tokens_ab", "input_tokens_ba"
    ))

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--candidate-dir", required=True)
    args = parser.parse_args()

    base = BASE / args.snapshot / args.candidate_dir
    plan, summary = verify_cache(base)

    settings = (
        "model_id", "model_revision", "device", "dtype",
        "max_length", "batch_size", "score_method",
        "torch_version", "transformers_version",
        "scorer_code_sha256"
    )

    wanted = {
        pair_key(r): signature(r)
        for r in rows(base / "candidates.jsonl")
        if r.get("candidate_origin") == "CARRY_OVER"
    }

    scores = {
        pair_key(r): score_signature(r)
        for r in rows(base / "cross_encoder_v1/scored_candidates.jsonl")
        if pair_key(r) in wanted
    }

    assert wanted.keys() == scores.keys()

    verified = {}
    sources = {}

    for path in sorted(BASE.glob(
        "*/service_topic_candidates_*/cross_encoder_v1/scoring_plan.json"
    ), reverse=True):

        parent = path.parent.parent

        if parent.parent.name >= args.snapshot:
            continue

        old_plan = read(path)

        if any(old_plan.get(k) != plan[k] for k in settings):
            continue

        _, old_summary = verify_cache(parent)

        matches = {
            pair_key(r)
            for r in rows(parent / "candidates.jsonl")
            if pair_key(r) in wanted
            and pair_key(r) not in verified
            and signature(r) == wanted[pair_key(r)]
        }

        source = str(parent.relative_to(BASE))

        for r in rows(parent / "cross_encoder_v1/scored_candidates.jsonl"):
            k = pair_key(r)

            if k in matches and score_signature(r) == scores[k]:
                verified[k] = source

        sources[source] = {
            "plan_sha256": sha(path),
            "score_sha256": old_summary["output_sha256"],
            "candidate_sha256": old_plan["candidate_file_sha256"]
        }

        if len(verified) == len(wanted):
            break

    missing = wanted.keys() - verified.keys()

    print("Carry-over:", len(wanted))
    print("원본 캐시 검증:", len(verified))
    print("검증 실패:", len(missing))
    print("출처별:", dict(Counter(verified.values())))

    assert not missing, sorted(missing)[:10]

    manifest = {
        "snapshot": args.snapshot,
        "candidate_dir": args.candidate_dir,
        "candidate_sha256": sha(base / "candidates.jsonl"),
        "score_sha256": summary["output_sha256"],
        "model_settings": {k: plan[k] for k in settings},
        "sources": sources,
        "pair_provenance": [
            {"topic_a": a, "topic_b": b, "source": source}
            for (a, b), source in sorted(verified.items())
        ]
    }

    write(base / "carry_provenance.json", manifest)
    print("PASS")

if __name__ == "__main__":
    main()
