import json
import re
from pathlib import Path

from psycopg import sql

ROOT = Path(__file__).resolve().parents[4]
BASE = ROOT / "data/enrichment/enrichment_v2/embeddings/topics"
SCHEMA = "serving_integration_v1"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def read(path):
    return json.loads(path.read_text())


def resolve_final_dir(snapshot, expected=None, candidate_dir=None):
    require(
        re.fullmatch(r"\d{8}T\d+Z", snapshot),
        "Invalid snapshot ID",
    )

    if expected is not None:
        candidate_dir = expected["candidate_dir"]

    require(candidate_dir is not None, "Parent candidate directory required")

    matches = []

    for path in (BASE / snapshot).glob(
        "service_topic_candidates_v*/"
        "evidence_ranking_v1/serving_policy_v1/manifest.json"
    ):
        manifest = read(path)
        directory = path.parents[2]

        if candidate_dir and directory.name != candidate_dir:
            continue

        if manifest.get("snapshot_id") != snapshot:
            continue

        if manifest.get("candidate_dir") != directory.name:
            continue

        if expected is not None:
            keys = (
                "snapshot_id", "candidate_dir",
                "b03_policy", "policy_version",
                "input_sha256", "output_sha256", "quality_gate_passed",
            )

            if not all(
                k in expected and k in manifest
                and expected[k] == manifest[k]
                for k in keys
            ):
                continue

        matches.append(directory)

    require(len(matches) == 1, f"Ambiguous or missing parent: {snapshot}")
    return matches[0]


def active_parent():
    from build_relations.enrichment_v2.pipeline.incremental.sync_extraction import (
        connect_local,
    )

    with connect_local() as conn, conn.transaction():
        conn.execute(
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
        )

        rows = conn.execute("""
            SELECT DISTINCT
                v.relname AS view_name,
                t.relname AS dep_name
            FROM pg_rewrite r
            JOIN pg_class v ON v.oid = r.ev_class
            JOIN pg_namespace vs ON vs.oid = v.relnamespace
            JOIN pg_depend d
              ON d.classid = 'pg_rewrite'::regclass
             AND d.objid = r.oid
             AND d.refclassid = 'pg_class'::regclass
            JOIN pg_class t ON t.oid = d.refobjid
            JOIN pg_namespace ns ON ns.oid = t.relnamespace
            WHERE vs.nspname = 'serving_integration_v1'
              AND ns.nspname = 'serving_integration_v1'
              AND v.relname IN (
                  'topic_concept_link',
                  'topic_relation_candidate'
              )
              AND t.oid <> v.oid
        """).fetchall()

        deps = [
            (r["view_name"], r["dep_name"])
            if isinstance(r, dict) else tuple(r)
            for r in rows
        ]

        def find(view, pattern):
            found = [
                re.fullmatch(pattern, name)
                for v, name in deps if v == view
            ]
            found = [m for m in found if m]
            require(len(found) == 1, f"Invalid dependency: {pattern}")
            return found[0]

        b03 = find(
            "topic_concept_link",
            r"topic_concept_link_p(\d+)_snapshot",
        )
        b04 = find(
            "topic_relation_candidate",
            r"b04_serving_manifest_r(\d{8}t\d+z)",
        )
        serving = find(
            "topic_relation_candidate",
            r"b04_serving_snapshot_r(\d{8}t\d+z)",
        )

        require(
            b04.group(1) == serving.group(1),
            "B04 dependency mismatch",
        )

        policy = int(b03.group(1))

        records = conn.execute(
            sql.SQL("SELECT manifest FROM {}.{}").format(
                sql.Identifier(SCHEMA),
                sql.Identifier(b04.group(0)),
            )
        ).fetchall()

        require(len(records) == 1, "Invalid DB manifest count")
        row = records[0]
        manifest = row["manifest"] if isinstance(row, dict) else row[0]

    if isinstance(manifest, str):
        manifest = json.loads(manifest)

    snapshot = manifest["snapshot_id"]

    require(snapshot.lower() == b04.group(1), "Snapshot mismatch")
    require(manifest["b03_policy"] == policy, "B03/B04 mismatch")

    final = resolve_final_dir(snapshot, expected=manifest)
    embedding = BASE / snapshot
    metadata = read(embedding / "metadata.json")

    require(metadata["snapshot_id"] == snapshot, "Embedding mismatch")
    require((embedding / "topic_embeddings.npz").is_file(), "Missing vectors")
    require((embedding / "topics.json").is_file(), "Missing topics")

    ce = embedding / "service_topic_candidates_v1/cross_encoder_v1"

    require(
        read(ce / "summary.json")["cross_encoder_completed"] is True,
        "Incomplete CE",
    )
    require((ce / "scored_candidates.jsonl").is_file(), "Missing CE scores")

    return {
        "parent_snapshot": snapshot,
        "parent_b03_policy": policy,
        "parent_candidate_dir": final.name,
        "parent_embedding_dir": str(embedding.relative_to(ROOT)),
        "parent_ce_dir": str(ce.relative_to(ROOT)),
    }


if __name__ == "__main__":
    print(json.dumps(active_parent(), indent=2))
