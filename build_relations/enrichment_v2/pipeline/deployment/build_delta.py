"""Build deployment deltas from an approved local baseline."""

import argparse
import csv
import gzip
import hashlib
import json
import shutil
import tempfile
import time

from pathlib import Path

from psycopg import sql

from ..incremental.export_extraction import connect_local

from .baseline import (
    load_baseline,
    file_sha256,
    fingerprint,
)

from .prepare import (
    STATIC_KEYS,
    FLAT_KEYS,
    GRAPH_TABLES,
    SERVICE_VIEW_NAMES,
    serving_mode,
    static_keys,
    previous_serving_mode,
    dynamic_keys,
    active_state,
    begin_read_only,
    verify_counts,
    require,
)


def key_text(values):
    require(
        all(v is not None for v in values),
        "NULL identity"
    )

    return json.dumps(
        values,
        ensure_ascii=False,
        separators=(",", ":")
    )


def record_key(record, keys):
    return key_text([record[k] for k in keys])


def baseline_rows(base, name, state):
    rows = {}

    if name in ("graph_store_v1.node",
                "graph_store_v1.edge"):

        path = base / "graph_local.csv"

        target = (
            "NODE" if name.endswith(".node")
            else "EDGE"
        )

        with path.open(newline="") as f:
            for kind, subtype, key, h in csv.reader(f):
                if kind != target:
                    continue

                identity = key_text([key])

                require(
                    identity not in rows,
                    f"Duplicate baseline key: {name}"
                )

                rows[identity] = h

    else:
        path = base / "relations" / f"{name}.csv.gz"

        with gzip.open(path, "rt", newline="") as f:
            for h, payload in csv.reader(f):
                identity = record_key(
                    json.loads(payload),
                    state["keys"]
                )

                require(
                    identity not in rows,
                    f"Duplicate baseline key: {name}"
                )

                rows[identity] = h

    require(
        file_sha256(path) == state["file_sha256"],
        f"Baseline file changed: {name}"
    )

    require(
        len(rows) == state["count"],
        f"Baseline count mismatch: {name}"
    )

    require(
        fingerprint(rows.values()) == state["fingerprint"],
        f"Baseline fingerprint mismatch: {name}"
    )

    return rows


def compare_table(conn, name, keys, old, output):
    before = len(old)
    seen = set()
    hashes = []

    counts = {
        "insert": 0,
        "update": 0,
        "delete": 0,
        "unchanged": 0,
    }

    upsert = output / f"{name}.upsert.csv.gz"
    delete = output / f"{name}.delete.csv.gz"

    with (
        gzip.open(upsert, "wt", newline="") as uf,
        gzip.open(delete, "wt", newline="") as df,
        conn.cursor(name="deployment_delta_rows") as cur
    ):

        uw = csv.writer(uf)
        dw = csv.writer(df)

        cur.execute(
            sql.SQL("""
                SELECT to_jsonb(t)::text
                FROM {} AS t
            """).format(
                sql.Identifier(*name.split("."))
            )
        )

        while batch := cur.fetchmany(2000):
            for (payload,) in batch:
                record = json.loads(payload)
                key = record_key(record, keys)

                require(
                    key not in seen,
                    f"Duplicate local key: {name}"
                )

                seen.add(key)

                h = hashlib.md5(
                    payload.encode("utf-8")
                ).hexdigest()

                hashes.append(h)

                previous = old.pop(key, None)

                if previous is None:
                    counts["insert"] += 1
                    uw.writerow([key, "", h, payload])

                elif previous != h:
                    counts["update"] += 1
                    uw.writerow([key, previous, h, payload])

                else:
                    counts["unchanged"] += 1

        for key, previous in sorted(old.items()):
            dw.writerow([key, previous])
            counts["delete"] += 1

    after = len(seen)

    require(
        before + counts["insert"] - counts["delete"]
        == after,
        f"Delta count mismatch: {name}"
    )

    require(
        counts["unchanged"] + counts["update"]
        + counts["insert"] == after,
        f"Target count mismatch: {name}"
    )

    return {
        "keys": keys,
        "before": before,
        "after": after,
        **counts,
        "target_fingerprint": fingerprint(hashes),
        "upsert_sha256": file_sha256(upsert),
        "delete_sha256": file_sha256(delete),
    }


def frozen_table(base, name, state, output):
    """Carry a frozen table forward unchanged: no rows are compared or shipped.

    The deployment still verifies the remote fingerprint against the baseline,
    so any drift in the frozen remote table stops the deployment.
    """
    rows = baseline_rows(base, name, state)

    upsert = output / f"{name}.upsert.csv.gz"
    delete = output / f"{name}.delete.csv.gz"

    for path in (upsert, delete):
        with gzip.open(path, "wt", newline=""):
            pass

    return {
        "keys": state["keys"],
        "before": len(rows),
        "after": len(rows),
        "insert": 0,
        "update": 0,
        "delete": 0,
        "unchanged": len(rows),
        "target_fingerprint": state["fingerprint"],
        "upsert_sha256": file_sha256(upsert),
        "delete_sha256": file_sha256(delete),
        "frozen": True,
    }


def verify_flat_source(conn):
    """The local flat tables must be built from the current local state."""
    for name in SERVICE_VIEW_NAMES:
        definition = conn.execute(
            "SELECT pg_get_viewdef(%s::regclass, false)",
            (name,)
        ).fetchone()[0]

        require(
            "serving_lite_v1." not in definition,
            f"Local service view must stay on the source tables: {name}"
        )

    pairs = (
        (
            "SELECT count(*) FROM service_api_v1.eligible_node",
            "SELECT count(*) FROM serving_lite_v1.node_flat",
        ),
        (
            "SELECT count(*) FROM service_api_v1.eligible_edge",
            "SELECT count(*) FROM serving_lite_v1.edge_flat"
            " WHERE is_eligible",
        ),
        (
            "SELECT count(*)"
            " FROM service_api_v1.temporal_hierarchy_edge",
            "SELECT count(*) FROM serving_lite_v1.edge_flat"
            " WHERE is_temporal_hierarchy",
        ),
    )

    for source, flat in pairs:
        expected = conn.execute(source).fetchone()[0]
        actual = conn.execute(flat).fetchone()[0]

        require(
            expected == actual,
            f"Stale local flat table: {flat}"
        )

    print("FLAT SOURCE PASS", flush=True)


def build(args):
    run = Path(args.run_dir).resolve()
    base = Path(args.baseline_dir).resolve()

    context = json.loads(
        (run / "context.json").read_text()
    )

    result = json.loads(
        (run / "result.json").read_text()
    )

    require(result["status"] == "SUCCESS",
            "Pipeline not successful")

    require(
        context["run_id"] == result["run_id"],
        "Run ID mismatch"
    )

    for field in (
        "invalid_edges",
        "contextual_relevance_v1_invalid",
        "contextual_overlap_v1_invalid",
    ):
        require(result[field] == 0, field)

    baseline = load_baseline(base)
    states = baseline["tables"]

    destination = Path(
        context.get(
            "deployment_dir",
            run / "deployment"
        )
    ).resolve()

    require(
        destination.is_relative_to(run),
        "Invalid deployment directory"
    )

    destination.mkdir(parents=True, exist_ok=True)

    final = destination / "delta_v1"

    require(
        not final.exists(),
        "Delta already exists; refusing overwrite"
    )

    temp = Path(tempfile.mkdtemp(
        prefix=".delta-",
        dir=destination
    ))

    try:
        manifests = {}

        with connect_local() as conn:
            begin_read_only(conn, args.local_db)

            active = active_state(conn)

            require(
                active["snapshot"] == result["snapshot"]
                and active["b03_policy"] == result["b03_policy"],
                "Local active snapshot mismatch"
            )

            row = conn.execute("""
                SELECT selected_parameters->>'parent_policy_id'
                FROM enrichment.concept_link_policy
                WHERE policy_id = %s
            """, (result["b03_policy"],)).fetchone()

            require(row and row[0], "Missing parent policy")

            parent_keys = dynamic_keys(
                result["parent_snapshot"],
                int(row[0])
            )

            new_keys = dynamic_keys(
                result["snapshot"],
                result["b03_policy"]
            )

            mode = serving_mode()
            previous_mode = previous_serving_mode(states)
            keys_by_table = static_keys(mode)

            # A flat cutover starts without flat tables in the
            # baseline; a graph run after flat mode stops tracking
            # them and catches the frozen tables up instead.
            require(
                set(states) - set(FLAT_KEYS)
                == set(STATIC_KEYS) | set(parent_keys),
                "Baseline coverage mismatch"
            )

            print(
                "SERVING MODE", mode,
                "PREVIOUS", previous_mode,
                flush=True
            )

            if mode == "flat":
                verify_flat_source(conn)

            require(
                not set(new_keys) & set(states),
                "Target snapshot overlaps baseline"
            )

            # Verify that previous snapshots remain unchanged.
            parent_dir = temp / "parent_check"
            parent_dir.mkdir()

            for name, keys in parent_keys.items():
                require(
                    states[name]["keys"] == keys,
                    f"Parent key mismatch: {name}"
                )

                old = baseline_rows(base, name, states[name])

                meta = compare_table(
                    conn, name, keys, old, parent_dir
                )

                require(
                    meta["insert"] == 0
                    and meta["update"] == 0
                    and meta["delete"] == 0
                    and meta["target_fingerprint"]
                    == states[name]["fingerprint"],
                    f"Local parent drift: {name}"
                )

                print("PARENT PASS", name, flush=True)

            shutil.rmtree(parent_dir)

            # Build changes for mutable deployment tables.
            for name, keys in keys_by_table.items():
                if mode == "flat" and name in GRAPH_TABLES:
                    require(
                        states[name]["keys"] == keys,
                        f"Baseline key mismatch: {name}"
                    )

                    manifests[name] = frozen_table(
                        base, name, states[name], temp
                    )

                    print("FROZEN", name,
                          f"ROWS={manifests[name]['after']}",
                          flush=True)
                    continue

                if name in FLAT_KEYS and name not in states:
                    old = {}  # flat cutover: full initial load
                else:
                    require(
                        states[name]["keys"] == keys,
                        f"Baseline key mismatch: {name}"
                    )

                    old = baseline_rows(
                        base, name, states[name]
                    )

                meta = compare_table(
                    conn, name, keys, old, temp
                )

                manifests[name] = meta

                print(
                    "DELTA", name,
                    f"I={meta['insert']}",
                    f"U={meta['update']}",
                    f"D={meta['delete']}",
                    f"SAME={meta['unchanged']}",
                    flush=True
                )

            # New immutable snapshots are insert-only.
            for name, keys in new_keys.items():
                meta = compare_table(
                    conn, name, keys, {}, temp
                )

                manifests[name] = meta

                print(
                    "NEW SNAPSHOT", name,
                    f"ROWS={meta['after']}",
                    flush=True
                )

            verify_counts(
                {
                    name: {"count": meta["after"]}
                    for name, meta in manifests.items()
                },
                result,
                frozen=GRAPH_TABLES if mode == "flat" else ()
            )

        totals = {
            action: sum(
                meta[action]
                for meta in manifests.values()
            )
            for action in (
                "insert", "update",
                "delete", "unchanged"
            )
        }

        contract = {
            "contract_version": "deployment-delta-v1",
            "status": "LOCAL_DELTA_PASS",
            "run_id": result["run_id"],
            "parent_snapshot": result["parent_snapshot"],
            "parent_b03_policy": int(row[0]),
            "target_snapshot": result["snapshot"],
            "target_b03_policy": result["b03_policy"],
            "serving_mode": mode,
            "previous_serving_mode": previous_mode,
            "baseline": baseline,
            "local_active": active,
            "tables": manifests,
            "totals": totals,
            "parent_tables_verified": True,
            "remote_content_verified": False,
            "deployment_authorized": False,
        }

        (temp / "manifest.json").write_text(
            json.dumps(
                contract,
                indent=2,
                ensure_ascii=False
            ) + "\n"
        )

        require(
            not final.exists(),
            "Destination already exists"
        )

        temp.rename(final)

        print("\n=== LOCAL DELTA RESULT ===")
        print("TABLES:", len(manifests))
        print("TOTALS:", totals)
        print("OUTPUT:", final)
        print("STATUS: LOCAL_DELTA_PASS")
        print("REMOTE_CONTENT_VERIFIED: FALSE")
        print("DEPLOYMENT_AUTHORIZED: FALSE")
        print("DATABASE_CHANGES: NONE")

    except BaseException:
        if temp.exists():
            shutil.rmtree(temp)
        raise


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--baseline-dir", required=True)
    parser.add_argument("--local-db", required=True)

    start = time.monotonic()

    build(parser.parse_args())

    print(
        "ELAPSED_SECONDS:",
        round(time.monotonic() - start, 2)
    )


if __name__ == "__main__":
    main()
