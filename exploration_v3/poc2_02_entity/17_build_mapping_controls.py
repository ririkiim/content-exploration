
#!/usr/bin/env python3
"""Build isolated Wikidata mapping control datasets."""

import argparse
import csv
from collections import Counter
from pathlib import Path

DEFAULT_DIR = Path("../staging/entity")

# QIDs verified against Wikidata.
# These are experimental candidates, not approved mappings.
CONTROLS = [
    {
        "term": "동기",
        "qid": "Q644302",
        "label_en": "motivation",
        "description_en": "inner state causing goal-directed behavior",
        "group": "POLYSEMY",
    },
    {
        "term": "심리",
        "qid": "Q9418",
        "label_en": "psychology",
        "description_en": "study of mental functions and behaviours",
        "group": "NEAR_CONCEPT",
    },
]


def read_csv(path):
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        return list(reader), list(reader.fieldnames or [])


def write_csv(path, rows, fields):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(
            f, fieldnames=fields, extrasaction="ignore"
        )
        writer.writeheader()
        writer.writerows(rows)


def extend_fields(fields, extra):
    return list(dict.fromkeys([*fields, *extra]))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--mapping",
        type=Path,
        default=DEFAULT_DIR / "23_mapping_review.csv",
    )
    parser.add_argument(
        "--context",
        type=Path,
        default=DEFAULT_DIR / "27_mapping_context.csv",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_DIR / "controls",
    )
    args = parser.parse_args()

    mapping_rows, mapping_fields = read_csv(args.mapping)
    context_rows, context_fields = read_csv(args.context)

    required_mapping = {"staging_id", "qid", "normalized_term"}
    required_context = {
        "staging_id", "qid", "normalized_term", "content_id"
    }

    if not required_mapping.issubset(mapping_fields):
        raise ValueError("Mapping CSV missing required columns")
    if not required_context.issubset(context_fields):
        raise ValueError("Context CSV missing required columns")

    mapping_by_term = {}
    for row in mapping_rows:
        term = row["normalized_term"].strip()
        mapping_by_term.setdefault(term, []).append(row)

    contexts_by_staging = {}
    for row in context_rows:
        contexts_by_staging.setdefault(
            row["staging_id"], []
        ).append(row)

    output_mappings = []
    output_contexts = []
    manifest = []
    seen_pairs = set()

    for index, control in enumerate(CONTROLS, start=1):
        term = control["term"]
        qid = control["qid"]

        if (term, qid) in seen_pairs:
            raise ValueError(f"Duplicate control: {term}/{qid}")
        seen_pairs.add((term, qid))

        candidates = mapping_by_term.get(term, [])
        if not candidates:
            raise ValueError(f"Term missing in mapping: {term}")

        staging_ids = {
            row["staging_id"] for row in candidates
        }
        if len(staging_ids) != 1:
            raise ValueError(
                f"Ambiguous staging IDs for {term}: {staging_ids}"
            )

        original = candidates[0]
        original_staging_id = original["staging_id"]
        works = contexts_by_staging.get(
            original_staging_id, []
        )

        if not works:
            raise ValueError(
                f"No context found for {term}"
            )

        # Each experimental pair receives a separate staging ID.
        control_id = f"CTRL_{index:03d}"

        mapping = dict(original)
        mapping.update({
            "staging_id": control_id,
            "qid": qid,
            "normalized_term": term,
            "label_ko": "",
            "label_en": control["label_en"],
            "description_ko": "",
            "description_en": control["description_en"],
            "p31_types": "",
            "match_evidence": "",
            "risk_flag": "",
            "candidate_status": "CONTROL_ONLY",
            "mapping_review": "",
            "review_notes": "",
            "control_group": control["group"],
            "original_staging_id": original_staging_id,
        })

        # Avoid carrying candidate-specific relation metadata
        # from the original Wikidata mapping.
        for field in ("relation_count", "relation_keys",
                      "edge_flags"):
            if field in mapping:
                mapping[field] = ""

        output_mappings.append(mapping)

        for work in works:
            context = dict(work)
            context.update({
                "staging_id": control_id,
                "qid": qid,
                "normalized_term": term,
                "control_group": control["group"],
                "original_staging_id": original_staging_id,
            })
            output_contexts.append(context)

        manifest.append({
            "staging_id": control_id,
            "normalized_term": term,
            "qid": qid,
            "label_en": control["label_en"],
            "description_en": control["description_en"],
            "control_group": control["group"],
            "original_staging_id": original_staging_id,
            "sample_count": len(works),
            "unique_content_count": len({
                w["content_id"] for w in works
            }),
        })

    if len({
        (r["staging_id"], r["qid"])
        for r in output_contexts
    }) != len(CONTROLS):
        raise ValueError("Control/context pairing failed")

    out = args.output_dir
    write_csv(
        out / "23_mapping_controls.csv",
        output_mappings,
        extend_fields(
            mapping_fields,
            ["control_group", "original_staging_id"],
        ),
    )
    write_csv(
        out / "27_mapping_context_controls.csv",
        output_contexts,
        extend_fields(
            context_fields,
            ["control_group", "original_staging_id"],
        ),
    )
    write_csv(
        out / "control_manifest.csv",
        manifest,
        list(manifest[0].keys()),
    )

    print(f"Created {len(output_mappings)} control mappings")
    print(f"Created {len(output_contexts)} context rows")
    for row in manifest:
        print(
            f'{row["staging_id"]}: '
            f'{row["normalized_term"]} -> {row["qid"]} '
            f'({row["sample_count"]} works)'
        )
    print(f"Output directory: {out.resolve()}")


if __name__ == "__main__":
    main()
