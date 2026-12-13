"""Advance an approved deployment baseline using committed deltas."""

import argparse
import csv
import gzip
import hashlib
import json
import os
import shutil
import tempfile
import time

from collections import Counter
from pathlib import Path

from .baseline import (
    load_baseline,
    sql_fingerprints,
    file_sha256,
    fingerprint,
    validate_hash,
    require,
)
from .build_delta import key_text, record_key
from .prepare import begin_read_only, active_state, FLAT_KEYS
from ..incremental.export_extraction import connect_local


GRAPH = {
    "graph_store_v1.node": ("NODE", "node_type"),
    "graph_store_v1.edge": ("EDGE", "edge_group"),
}


def read_json(path):
    return json.loads(path.read_text())


def write_json(path, value):
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    )


def row_hash(payload):
    return hashlib.md5(payload.encode("utf-8")).hexdigest()


def read_changes(directory, name, meta):
    upsert = directory / f"{name}.upsert.csv.gz"
    delete = directory / f"{name}.delete.csv.gz"

    require(
        file_sha256(upsert) == meta["upsert_sha256"],
        f"Upsert checksum mismatch: {name}"
    )
    require(
        file_sha256(delete) == meta["delete_sha256"],
        f"Delete checksum mismatch: {name}"
    )

    changes = {}
    counts = Counter()

    with gzip.open(upsert, "rt", newline="") as f:
        for key, previous, new, payload in csv.reader(f):
            validate_hash(new)

            require(
                row_hash(payload) == new,
                f"Invalid payload hash: {name}"
            )

            record = json.loads(payload)

            require(
                record_key(record, meta["keys"]) == key,
                f"Payload key mismatch: {name}"
            )
            require(key not in changes, f"Duplicate key: {name}")

            if previous:
                validate_hash(previous)
                require(previous != new, f"No-op update: {name}")
                counts["update"] += 1
            else:
                counts["insert"] += 1

            value = (
                record[GRAPH[name][1]]
                if name in GRAPH else payload
            )

            changes[key] = (previous, new, value)

    with gzip.open(delete, "rt", newline="") as f:
        for key, previous in csv.reader(f):
            validate_hash(previous)

            require(key not in changes, f"Duplicate key: {name}")

            changes[key] = (previous, None, None)
            counts["delete"] += 1

    for op in ("insert", "update", "delete"):
        require(
            counts[op] == meta[op],
            f"Delta {op} count mismatch: {name}"
        )

    return changes


def old_rows(base, name, state):
    if state is None:
        return

    if name in GRAPH:
        path = base / "graph_local.csv"
        kind = GRAPH[name][0]

        with path.open(newline="") as f:
            for row_kind, subtype, key, h in csv.reader(f):
                if row_kind == kind:
                    yield key_text([key]), h, subtype
    else:
        path = base / "relations" / f"{name}.csv.gz"

        with gzip.open(path, "rt", newline="") as f:
            for h, payload in csv.reader(f):
                key = record_key(
                    json.loads(payload), state["keys"]
                )
                yield key, h, payload

    require(
        file_sha256(path) == state["file_sha256"],
        f"Source baseline changed: {name}"
    )


def replay_table(base, delta_dir, name, meta, state, emit):
    changes = read_changes(delta_dir, name, meta)
    hashes = []
    counts = Counter()
    before = 0

    def output(key, h, value):
        emit(key, h, value)
        hashes.append(h)

    for key, h, value in old_rows(base, name, state):
        before += 1
        change = changes.pop(key, None)

        if change is None:
            output(key, h, value)
            counts["unchanged"] += 1
            continue

        previous, new, replacement = change

        require(
            previous == h,
            f"Old row conflict: {name} {key}"
        )

        if new is None:
            counts["delete"] += 1
        else:
            output(key, new, replacement)
            counts["update"] += 1

    for key, (previous, new, value) in changes.items():
        require(
            previous == "" and new is not None,
            f"Missing previous row: {name} {key}"
        )
        output(key, new, value)
        counts["insert"] += 1

    require(before == meta["before"], f"Before mismatch: {name}")
    require(len(hashes) == meta["after"], f"After mismatch: {name}")

    for op in ("insert", "update", "delete", "unchanged"):
        require(
            counts[op] == meta[op],
            f"Replay {op} mismatch: {name}"
        )

    require(
        fingerprint(hashes) == meta["target_fingerprint"],
        f"Target fingerprint mismatch: {name}"
    )

    print(f"REPLAY PASS {name} rows={len(hashes)}", flush=True)


def read_target_views(delta):
    # Read metadata only, using the legacy parent-view format.
    with connect_local() as conn:
        begin_read_only(conn, os.environ.get("AF_LOCAL_DB", "content_exploration"))

        current = active_state(conn)

        require(
            current == delta["local_active"],
            "Local active state differs from deployed snapshot"
        )

        conn.execute(
            "SET LOCAL search_path = public, pg_catalog"
        )

        views = {}

        for name in current["views"]:
            views[name] = conn.execute(
                "SELECT pg_get_viewdef(%s::regclass, true)",
                (name,)
            ).fetchone()[0]

        conn.rollback()

    return views


def advance(args):
    start = time.monotonic()

    base = Path(args.baseline_dir).resolve()
    deployment = Path(args.deployment_dir).resolve()
    destination = Path(args.output_dir).resolve()

    delta_dir = deployment / "delta_v1"
    delta_path = delta_dir / "manifest.json"
    deploy = deployment / "deploy_v2.sql.gz"
    apply_log = Path(args.apply_log).resolve()

    require(not destination.exists(), "Destination already exists")

    require(
        file_sha256(deploy) == args.deploy_sha256,
        "Deployment SQL checksum mismatch"
    )

    log = apply_log.read_text()

    require(
        "=== ALL VALIDATION PASS ===" in log.splitlines()
        and log.strip().endswith("COMMIT"),
        "Successful deployment COMMIT not found"
    )

    old = load_baseline(base)
    delta = read_json(delta_path)
    old_manifest = read_json(base / "relations/manifest.json")

    require(
        delta["contract_version"] == "deployment-delta-v1"
        and delta["status"] == "LOCAL_DELTA_PASS",
        "Invalid delta contract"
    )

    expected = sql_fingerprints(deploy)
    tables = delta["tables"]

    parents = set(old_manifest["snapshots"])
    retained = set(expected) - set(tables)

    require(retained == parents, "Parent snapshot mismatch")
    require(set(tables) <= set(expected), "Missing target guard")

    # Flat tables enter the baseline at a flat cutover and leave it when a
    # graph run restores the source views; neither is a snapshot.
    target_snapshots = (
        set(tables) - set(old["tables"]) - set(FLAT_KEYS)
    )

    require(
        len(target_snapshots) == 3,
        "Unexpected new snapshot coverage"
    )
    require(
        set(old["tables"]) - set(tables) - set(FLAT_KEYS)
        == parents,
        "Unexpected baseline table removal"
    )

    for name in retained:
        require(
            expected[name] == old["tables"][name]["fingerprint"],
            f"Parent fingerprint mismatch: {name}"
        )

    for name, meta in tables.items():
        state = old["tables"].get(name)

        require(
            expected[name] == meta["target_fingerprint"],
            f"Deployment fingerprint mismatch: {name}"
        )
        require(
            meta["before"] == (state["count"] if state else 0),
            f"Baseline count mismatch: {name}"
        )

        if state:
            require(
                state["keys"] == meta["keys"],
                f"Key contract mismatch: {name}"
            )

    views = read_target_views(delta)
    print("TARGET VIEW METADATA PASS", flush=True)

    destination.parent.mkdir(parents=True, exist_ok=True)

    temp = Path(tempfile.mkdtemp(
        prefix=".baseline-",
        dir=destination.parent
    ))

    try:
        relations = temp / "relations"
        relations.mkdir()

        relation_keys = {}
        relation_manifest = {}

        for name, meta in sorted(tables.items()):
            if name in GRAPH:
                continue

            path = relations / f"{name}.csv.gz"

            with gzip.open(path, "wt", newline="") as f:
                writer = csv.writer(f)

                replay_table(
                    base, delta_dir, name, meta,
                    old["tables"].get(name),
                    lambda key, h, payload: writer.writerow(
                        [h, payload]
                    )
                )

            relation_keys[name] = meta["keys"]
            relation_manifest[name] = {
                "rows": meta["after"],
                "sha256": file_sha256(path),
            }

        with (temp / "graph_local.csv").open(
            "w", newline=""
        ) as f:
            writer = csv.writer(f)

            for name, (kind, _) in GRAPH.items():
                replay_table(
                    base, delta_dir, name, tables[name],
                    old["tables"][name],
                    lambda key, h, subtype: writer.writerow(
                        [kind, subtype, json.loads(key)[0], h]
                    )
                )

        write_json(temp / "relation_keys.json", relation_keys)
        write_json(relations / "views.json", views)

        write_json(relations / "manifest.json", {
            "tables": relation_manifest,
            "snapshots": sorted(target_snapshots),
            "retained_parent_fingerprints": {
                n: expected[n] for n in sorted(retained)
            },
        })

        shutil.copy2(deploy, temp / "deploy.sql.gz")
        shutil.copy2(apply_log, temp / "apply.log")

        require(
            file_sha256(temp / "deploy.sql.gz")
            == args.deploy_sha256,
            "Copied deployment checksum mismatch"
        )

        result = load_baseline(temp)

        require(
            set(result["tables"]) == set(tables),
            "New baseline coverage mismatch"
        )

        for name, meta in tables.items():
            require(
                result["tables"][name]["fingerprint"]
                == meta["target_fingerprint"]
                and result["tables"][name]["count"]
                == meta["after"],
                f"Final baseline mismatch: {name}"
            )

        write_json(temp / "provenance.json", {
            "contract_version": "baseline-advance-v1",
            "run_id": delta["run_id"],
            "snapshot": delta["target_snapshot"],
            "b03_policy": delta["target_b03_policy"],
            "serving_mode": delta.get("serving_mode", "graph"),
            "parent_baseline": str(base),
            "delta_manifest_sha256": file_sha256(delta_path),
            "deploy_sha256": file_sha256(deploy),
            "apply_log_sha256": file_sha256(apply_log),
            "tables": result["tables"],
            "status": "BASELINE_ADVANCE_PASS",
        })

        require(
            not destination.exists(),
            "Destination appeared during generation"
        )

        temp.rename(destination)

    except BaseException:
        shutil.rmtree(temp, ignore_errors=True)
        raise

    print("=== BASELINE ADVANCE RESULT ===")
    print("OUTPUT:", destination)
    print("SNAPSHOT:", delta["target_snapshot"])
    print("B03_POLICY:", delta["target_b03_policy"])
    print("TARGET_TABLES:", len(tables))
    print("RETAINED_PARENT_GUARDS:", len(retained))
    print("STATUS: BASELINE_ADVANCE_PASS")
    print("DATABASE_CHANGES: NONE")
    print("ELAPSED_SECONDS:", round(time.monotonic() - start, 2))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline-dir", required=True)
    parser.add_argument("--deployment-dir", required=True)
    parser.add_argument("--apply-log", required=True)
    parser.add_argument("--deploy-sha256", required=True)
    parser.add_argument("--output-dir", required=True)
    advance(parser.parse_args())


if __name__ == "__main__":
    main()
