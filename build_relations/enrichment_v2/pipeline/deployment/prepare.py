"""Read-only preflight for incremental deployment."""

import argparse
import json
import os
import re
from pathlib import Path

from psycopg import sql
from psycopg.rows import tuple_row

from ..incremental.export_extraction import connect_local
from .ssh_read import read_remote


STATIC_KEYS = {
    "content_policy_v1.release": ["policy_version"],
    "content_policy_v1.content_identity": ["content_id"],
    "content_policy_v1.content_eligibility": [
        "content_id", "purpose", "policy_version"
    ],
    "content_policy_v1.topic_owner": ["topic_id"],
    "content_policy_v1.blocked_node": ["node_key"],
    "enrichment.concept_link_run": ["run_id"],
    "enrichment.concept_link_policy": ["policy_id"],
    "enrichment.topic_concept_candidate": ["candidate_id"],
    "enrichment.topic_concept_evidence": ["evidence_id"],
    "enrichment.concept_link_decision": ["decision_id"],
    "enrichment.era_incremental_node_v1": ["era_code"],
    "enrichment.era_incremental_setting_v1": [
        "setting_id", "release_id", "run_id"
    ],
    "serving_integration_v1.era_node_candidate_v2": [
        "era_code"
    ],
    "serving_integration_v1.event_v1": [
        "source_key", "target_key"
    ],
    "serving_integration_v1.b04_review_hold_snapshot_v1": [
        "edge_id"
    ],
    "serving_integration_v1.contextual_relevance_v1": [
        "content_key", "concept_key"
    ],
    "serving_integration_v1.contextual_overlap_v1": [
        "left_key", "right_key"
    ],
    "graph_store_v1.node": ["node_key"],
    "graph_store_v1.edge": ["edge_key"],
}

VIEW_NAMES = (
    "serving_v1.topic_concept",
    "serving_integration_v1.topic_concept_link",
    "serving_integration_v1.topic_relation_candidate",
)

RELEASE_TABLE = "graph_store_v1.release"

# Flat serving mode (AF05_SERVING_MODE=flat). The flat tables are deployed
# incrementally like the other mutable tables, while the original graph tables
# stay frozen at the cutover state in the remote database. The local database
# keeps the original tables and views as the full source and rollback origin.
FLAT_KEYS = {
    "serving_lite_v1.node_flat": ["node_key"],
    "serving_lite_v1.edge_flat": ["edge_key"],
}

GRAPH_TABLES = (
    "graph_store_v1.node",
    "graph_store_v1.edge",
)

SERVICE_VIEW_NAMES = (
    "service_api_v1.eligible_node",
    "service_api_v1.eligible_edge",
    "service_api_v1.explicit_edge",
    "service_api_v1.filter_edge",
    "service_api_v1.semantic_edge",
    "service_api_v1.topic_candidate_edge",
    "service_api_v1.topic_concept_fallback",
    "service_api_v1.topic_concept_overlap",
    "service_api_v1.node",
    "service_api_v1.contextual_signal",
    "service_api_v1.feature_concept",
    "service_api_v1.feature_topic",
    "service_api_v1.temporal_candidate_edge",
    "service_api_v1.temporal_hierarchy_edge",
    "service_api_v1.temporal_exploration_edge",
)

SERVING_MODES = ("graph", "flat")


def serving_mode():
    mode = os.environ.get("AF05_SERVING_MODE", "graph")

    require(
        mode in SERVING_MODES,
        f"Invalid AF05_SERVING_MODE: {mode}",
    )

    return mode


def static_keys(mode):
    require(mode in SERVING_MODES, f"Invalid serving mode: {mode}")

    if mode == "flat":
        return {**STATIC_KEYS, **FLAT_KEYS}

    return dict(STATIC_KEYS)


def previous_serving_mode(names):
    tracked = set(FLAT_KEYS) & set(names)

    require(
        tracked in (set(), set(FLAT_KEYS)),
        "Partial flat serving baseline",
    )

    return "flat" if tracked else "graph"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def ident(name):
    return sql.Identifier(*name.split("."))


def read_json(path):
    return json.loads(Path(path).read_text())


def begin_read_only(conn, expected_db):
    conn.row_factory = tuple_row

    conn.execute(
        "SET TRANSACTION ISOLATION LEVEL "
        "REPEATABLE READ, READ ONLY"
    )
    conn.execute("SET LOCAL TIME ZONE 'UTC'")
    conn.execute("SET LOCAL jit = off")
    conn.execute("SET LOCAL work_mem = '16MB'")
    conn.execute(
        "SET LOCAL max_parallel_workers_per_gather = 0"
    )
    conn.execute("SET LOCAL lock_timeout = '5s'")
    conn.execute("SET LOCAL statement_timeout = '120s'")

    database = conn.execute(
        "SELECT current_database()"
    ).fetchone()[0]

    require(
        database == expected_db,
        f"Unexpected database: {database}",
    )

    return database


def dynamic_keys(snapshot, policy):
    snapshot = snapshot.lower()

    require(
        re.fullmatch(r"\d{8}t\d{12}z", snapshot),
        "Invalid snapshot identifier",
    )

    policy = int(policy)

    return {
        f"serving_integration_v1."
        f"b04_serving_manifest_r{snapshot}": [
            "policy_version"
        ],
        f"serving_integration_v1."
        f"b04_serving_snapshot_r{snapshot}": [
            "source_topic_id", "target_topic_id"
        ],
        f"serving_integration_v1."
        f"topic_concept_link_p{policy}_snapshot": [
            "topic_id", "concept_id"
        ],
    }


def parse_active_state(views, dictionary):
    policies = set(re.findall(
        r"topic_concept_link_p(\d+)_snapshot",
        views["serving_integration_v1.topic_concept_link"],
    ))

    snapshots = set(re.findall(
        r"b04_serving_snapshot_r(\d{8}t\d{12}z)",
        views[
            "serving_integration_v1.topic_relation_candidate"
        ].lower(),
    ))

    require(len(policies) == 1, "Ambiguous B03 policy")
    require(len(snapshots) == 1, "Ambiguous B04 snapshot")
    require(len(dictionary) == 1, "Ambiguous dictionary release")

    return {
        "snapshot": next(iter(snapshots)).upper(),
        "b03_policy": int(next(iter(policies))),
        "dictionary_release_id": dictionary[0],
        "views": views,
    }


def active_state(conn):
    views = {}

    for name in VIEW_NAMES:
        views[name] = conn.execute(
            "SELECT pg_get_viewdef(%s::regclass, false)",
            (name,),
        ).fetchone()[0]

    dictionary = conn.execute("""
        SELECT DISTINCT release_id::text
        FROM dictionary_quality_v1.active_mapping
        ORDER BY 1
    """).fetchall()

    return parse_active_state(
        views, [row[0] for row in dictionary]
    )


def exists(conn, name):
    return conn.execute(
        "SELECT to_regclass(%s) IS NOT NULL",
        (name,),
    ).fetchone()[0]


def table_state(conn, name):
    require(exists(conn, name), f"Missing table: {name}")

    columns = conn.execute("""
        SELECT
            attname,
            format_type(atttypid, atttypmod),
            attnotnull,
            attidentity,
            attgenerated
        FROM pg_attribute
        WHERE attrelid = %s::regclass
          AND attnum > 0
          AND NOT attisdropped
        ORDER BY attnum
    """, (name,)).fetchall()

    count, fingerprint = conn.execute(
        sql.SQL("""
            SELECT
                count(*),
                md5(COALESCE(
                    string_agg(h, '' ORDER BY h COLLATE "C"),
                    ''
                ))
            FROM (
                SELECT md5(to_jsonb(t)::text) AS h
                FROM {} AS t
            ) AS hashes
        """).format(ident(name))
    ).fetchone()

    return {
        "columns": [list(row) for row in columns],
        "count": count,
        "fingerprint": fingerprint,
    }


def collect_states(conn, names):
    result = {}

    for name in names:
        result[name] = table_state(conn, name)

    return result


def verify_counts(states, result, frozen=()):
    expected = {
        "graph_store_v1.node": result["nodes"],
        "graph_store_v1.edge": result["edges"],
        "serving_integration_v1.contextual_relevance_v1":
            result["relevance_count"],
        "serving_integration_v1.contextual_overlap_v1":
            result["duplicate_pair_count"],
    }

    for name, count in expected.items():
        if name in frozen:
            continue

        require(
            states[name]["count"] == count,
            f"Local result count mismatch: {name}",
        )


def prepare(args):
    run_dir = Path(args.run_dir).resolve()

    context = read_json(run_dir / "context.json")
    result = read_json(run_dir / "result.json")

    require(result["status"] == "SUCCESS",
            "Pipeline is not successful")

    require(
        context["run_id"] == result["run_id"],
        "Run ID mismatch",
    )

    for key in (
        "invalid_edges",
        "contextual_relevance_v1_invalid",
        "contextual_overlap_v1_invalid",
    ):
        require(result[key] == 0, f"Invalid result: {key}")

    with connect_local() as local:
        local_db = begin_read_only(local, args.local_db)
        local_active = active_state(local)

        require(
            local_active["snapshot"] == result["snapshot"],
            "Local B04 snapshot mismatch",
        )
        require(
            local_active["b03_policy"] == result["b03_policy"],
            "Local B03 policy mismatch",
        )

        row = local.execute("""
            SELECT selected_parameters->>'parent_policy_id'
            FROM enrichment.concept_link_policy
            WHERE policy_id = %s
        """, (result["b03_policy"],)).fetchone()

        require(row and row[0], "Parent policy not found")
        parent_policy = int(row[0])

        new_keys = dynamic_keys(
            result["snapshot"],
            result["b03_policy"],
        )

        parent_keys = dynamic_keys(
            result["parent_snapshot"],
            parent_policy,
        )

        require(
            not (set(new_keys) & set(parent_keys)),
            "Parent and target tables overlap",
        )

        print("LOCAL_ACTIVE PASS", flush=True)

        local_states = collect_states(
            local,
            [
                *STATIC_KEYS,
                *new_keys,
                *parent_keys,
                RELEASE_TABLE,
            ],
        )

        verify_counts(local_states, result)
        print("LOCAL_COUNTS PASS", flush=True)

    remote_data = read_remote(
        args,
        tables=[
            *STATIC_KEYS,
            *parent_keys,
            RELEASE_TABLE,
        ],
        views=VIEW_NAMES,
        new_tables=new_keys,
    )

    remote_db = remote_data["database"]

    remote_active = parse_active_state(
        remote_data["views"],
        remote_data["dictionary"],
    )

    require(
        remote_active["snapshot"]
        == result["parent_snapshot"],
        "Remote B04 parent mismatch",
    )

    require(
        remote_active["b03_policy"] == parent_policy,
        "Remote B03 parent mismatch",
    )

    require(
        remote_active["dictionary_release_id"]
        == local_active["dictionary_release_id"],
        "Dictionary release mismatch",
    )

    print("REMOTE_PARENT PASS", flush=True)

    for name, present in remote_data["exists"].items():
        require(
            not present,
            f"Target already exists remotely: {name}",
        )

    remote_states = remote_data["tables"]

    for name in remote_states:
        require(
            local_states[name]["columns"]
            == remote_states[name]["columns"],
            f"Column mismatch: {name}",
        )

    print("COMMON_SCHEMA PASS", flush=True)

    for name in parent_keys:
        require(
            local_states[name] == remote_states[name],
            f"Parent table drift: {name}",
        )

    print("PARENT_FINGERPRINT PASS", flush=True)

    for new, parent in zip(
        new_keys, parent_keys, strict=True
    ):
        require(
            local_states[new]["columns"]
            == remote_states[parent]["columns"],
            f"Snapshot template mismatch: {new}",
        )

    print("SNAPSHOT_TEMPLATE PASS", flush=True)


    deployment_dir = Path(
        context.get(
            "deployment_dir",
            run_dir / "deployment",
        )
    ).resolve()

    require(
        deployment_dir.is_relative_to(run_dir),
        "Deployment directory outside run directory",
    )

    deployment_dir.mkdir(
        parents=True, exist_ok=True
    )

    contract = {
        "contract_version": "deployment-preflight-v1",
        "status": "PREFLIGHT_PASS",
        "run_id": result["run_id"],
        "local_database": local_db,
        "remote_database": remote_db,
        "local_active": local_active,
        "remote_active": remote_active,
        "static_keys": STATIC_KEYS,
        "new_keys": new_keys,
        "parent_keys": parent_keys,
        "local_tables": local_states,
        "remote_tables": remote_states,
        "approved_baseline_verified": False,
        "deployment_authorized": False,
    }

    output = deployment_dir / "preflight.json"

    if output.exists():
        require(
            read_json(output) == contract,
            "Existing preflight differs; refusing overwrite",
        )
        print("PREFLIGHT_REUSE")
    else:
        tmp = output.with_suffix(".tmp")

        with tmp.open("x") as f:
            json.dump(
                contract, f,
                ensure_ascii=False, indent=2,
            )
            f.write("\n")

        try:
            os.link(tmp, output)
        finally:
            tmp.unlink()

    print("=== DEPLOYMENT PREFLIGHT PASS ===")
    print("LOCAL_SNAPSHOT:", local_active["snapshot"])
    print("REMOTE_SNAPSHOT:", remote_active["snapshot"])
    print("LOCAL_POLICY:", local_active["b03_policy"])
    print("REMOTE_POLICY:", remote_active["b03_policy"])
    print("DICTIONARY:", local_active["dictionary_release_id"])
    print("TARGET_TABLES:", len(STATIC_KEYS) + len(new_keys))
    print("NEW_TABLES:", len(new_keys))
    print("MANIFEST:", output)
    print("DATABASE_CHANGES: NONE")
    print("APPROVED_BASELINE_VERIFIED: FALSE")
    print("DEPLOYMENT_AUTHORIZED: FALSE")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--local-db", required=True)
    parser.add_argument("--remote-db", required=True)
    parser.add_argument("--remote-user", default="root")
    parser.add_argument("--remote-vm", required=True)
    parser.add_argument("--remote-project", required=True)
    parser.add_argument("--remote-zone", required=True)
    parser.add_argument("--remote-container", required=True)

    prepare(parser.parse_args())


if __name__ == "__main__":
    main()
