"""Capture local deployment schema contracts."""

import argparse
import json
import os
import tempfile
import time

from pathlib import Path

from .baseline import file_sha256
from .prepare import (
    VIEW_NAMES,
    FLAT_KEYS,
    SERVICE_VIEW_NAMES,
    static_keys,
    dynamic_keys,
    active_state,
    begin_read_only,
    require,
)
from ..incremental.export_extraction import connect_local


COLUMN_FIELDS = (
    "name",
    "type",
    "not_null",
    "identity",
    "generated",
    "default",
    "sequence",
)


def read_json(path):
    return json.loads(path.read_text())


def capture_table(conn, name):
    columns = conn.execute("""
        SELECT
            a.attname,
            format_type(a.atttypid, a.atttypmod),
            a.attnotnull,
            a.attidentity,
            a.attgenerated,
            pg_get_expr(d.adbin, d.adrelid),
            pg_get_serial_sequence(%s, a.attname)
        FROM pg_attribute a
        LEFT JOIN pg_attrdef d
            ON d.adrelid = a.attrelid
           AND d.adnum = a.attnum
        WHERE a.attrelid = %s::regclass
          AND a.attnum > 0
          AND NOT a.attisdropped
        ORDER BY a.attnum
    """, (name, name)).fetchall()

    require(bool(columns), f"No columns found: {name}")

    constraints = conn.execute("""
        SELECT
            conname,
            contype,
            conrelid::regclass::text,
            CASE WHEN confrelid <> 0
                THEN confrelid::regclass::text
            END,
            pg_get_constraintdef(oid),
            convalidated
        FROM pg_constraint
        WHERE conrelid = %s::regclass
           OR confrelid = %s::regclass
        ORDER BY conname, conrelid, oid
    """, (name, name)).fetchall()

    indexes = conn.execute("""
        SELECT
            pg_get_indexdef(indexrelid),
            indisunique,
            indisvalid,
            indisready
        FROM pg_index
        WHERE indrelid = %s::regclass
        ORDER BY pg_get_indexdef(indexrelid)
    """, (name,)).fetchall()

    triggers = conn.execute("""
        SELECT tgname, pg_get_triggerdef(oid)
        FROM pg_trigger
        WHERE tgrelid = %s::regclass
          AND NOT tgisinternal
        ORDER BY tgname
    """, (name,)).fetchall()

    require(
        all(row[2] and row[3] for row in indexes),
        f"Invalid index: {name}"
    )

    require(
        not triggers,
        f"Unsupported user trigger: {name}"
    )

    return {
        "columns": [
            dict(zip(COLUMN_FIELDS, row))
            for row in columns
        ],
        "constraints": [list(row) for row in constraints],
        "indexes": [list(row) for row in indexes],
        "triggers": [list(row) for row in triggers],
    }


def capture(run, local_db):
    directory = run / "deployment"
    delta_path = directory / "delta_v1/manifest.json"

    context = read_json(run / "context.json")
    result = read_json(run / "result.json")
    delta = read_json(delta_path)

    manifest_sha = file_sha256(delta_path)

    require(
        delta["contract_version"] == "deployment-delta-v1"
        and delta["status"] == "LOCAL_DELTA_PASS",
        "Invalid delta manifest"
    )

    require(
        result["status"] == "SUCCESS",
        "Local pipeline has not completed"
    )

    require(
        context["run_id"] == result["run_id"] == delta["run_id"],
        "Run ID mismatch"
    )

    require(
        result["snapshot"] == delta["target_snapshot"]
        and result["b03_policy"] == delta["target_b03_policy"],
        "Pipeline target mismatch"
    )

    parents = dynamic_keys(
        delta["parent_snapshot"],
        delta["parent_b03_policy"]
    )

    targets = dynamic_keys(
        delta["target_snapshot"],
        delta["target_b03_policy"]
    )

    require(
        not set(parents) & set(targets),
        "Parent and target overlap"
    )

    require(
        set(delta["tables"])
        == set(static_keys(delta.get("serving_mode", "graph")))
        | set(targets),
        "Unexpected delta table coverage"
    )

    names = (
        set(delta["tables"])
        | set(parents)
        | {
            "graph_store_v1.release",
            "graph_store_v1.refresh_log",
        }
    )

    tables = {}
    views = {}

    with connect_local() as conn:
        begin_read_only(conn, local_db)

        current = active_state(conn)

        require(
            current == delta["local_active"],
            "Local active state changed"
        )

        conn.execute(
            "SET LOCAL search_path = pg_catalog"
        )

        for name in sorted(names):
            tables[name] = capture_table(conn, name)
            print("SCHEMA CAPTURE PASS", name, flush=True)

        for name in VIEW_NAMES:
            views[name] = conn.execute(
                "SELECT pg_get_viewdef(%s::regclass, false)",
                (name,)
            ).fetchone()[0]

            require(bool(views[name]), f"Missing view: {name}")
            print("VIEW CAPTURE PASS", name, flush=True)

        # Column collations of the flat tables, needed to create them
        # remotely at a flat cutover (views depend on "C" keys).
        flat_collations = {}

        for name in sorted(FLAT_KEYS):
            if name not in tables:
                continue

            flat_collations[name] = dict(conn.execute("""
                SELECT a.attname, c.collname
                FROM pg_attribute a
                JOIN pg_collation c ON c.oid = a.attcollation
                WHERE a.attrelid = %s::regclass
                  AND a.attnum > 0
                  AND NOT a.attisdropped
                  AND c.collname <> 'default'
            """, (name,)).fetchall())

        # Local service views are the original (source) bodies. They are
        # restored remotely when a graph run follows flat mode.
        service_views = {}

        for name in SERVICE_VIEW_NAMES:
            definition, options = conn.execute("""
                SELECT pg_get_viewdef(c.oid, true), c.reloptions
                FROM pg_class c
                WHERE c.oid = %s::regclass
            """, (name,)).fetchone()

            require(
                "serving_lite_v1." not in definition,
                f"Local service view is not a source view: {name}"
            )

            service_views[name] = {
                "definition": definition,
                "options": options or [],
            }

        releases = [
            row[0]
            for row in conn.execute("""
                SELECT to_jsonb(r)
                FROM graph_store_v1.release r
                ORDER BY r.release_key
            """).fetchall()
        ]

        require(
            len(releases) == 1,
            "Unexpected graph release coverage"
        )

        require(
            releases[0]["node_count"] == result["nodes"]
            and releases[0]["edge_count"] == result["edges"],
            "Graph release count mismatch"
        )

        conn.rollback()

    require(
        file_sha256(delta_path) == manifest_sha,
        "Delta manifest changed during capture"
    )

    return {
        "contract_version": "deployment-schema-v1",
        "run_id": delta["run_id"],
        "delta_manifest_sha256": manifest_sha,
        "parent_keys": parents,
        "target_keys": targets,
        "tables": tables,
        "views": views,
        "service_views": service_views,
        "flat_collations": flat_collations,
        "graph_releases": releases,
        "deployment_authorized": False,
    }


def normalize(contract):
    """Ignore ordering differences in unordered catalog records."""
    value = json.loads(json.dumps(contract))

    for table in value["tables"].values():
        for key in ("constraints", "indexes", "triggers"):
            table[key] = sorted(
                table[key],
                key=lambda row: json.dumps(
                    row, ensure_ascii=False, sort_keys=True
                )
            )

    return value


def verify_existing(actual, existing):
    actual = normalize(actual)
    existing = normalize(existing)

    require(
        set(actual) == set(existing),
        "Schema contract fields differ"
    )

    require(
        set(actual["tables"]) == set(existing["tables"]),
        "Schema table coverage differs"
    )

    for name in sorted(actual["tables"]):
        for field in ("columns", "constraints", "indexes", "triggers"):
            require(
                actual["tables"][name][field]
                == existing["tables"][name][field],
                f"Schema mismatch: {name}.{field}"
            )

        print("SCHEMA MATCH", name)

    for field in actual:
        if field == "tables":
            continue

        require(
            actual[field] == existing[field],
            f"Contract mismatch: {field}"
        )

    print("EXISTING SCHEMA CONTRACT MATCH")


def write_exclusive(path, data):
    fd, name = tempfile.mkstemp(
        prefix=".schema-",
        dir=path.parent
    )

    temp = Path(name)

    try:
        with os.fdopen(fd, "w") as f:
            json.dump(
                data, f,
                ensure_ascii=False,
                indent=2
            )
            f.write("\n")

        os.link(temp, path)

    finally:
        temp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--local-db", required=True)
    parser.add_argument(
        "--verify-existing",
        action="store_true"
    )

    args = parser.parse_args()
    start = time.monotonic()

    run = Path(args.run_dir).resolve()
    output = run / "deployment/schema_v1.json"

    if args.verify_existing:
        require(output.is_file(), "Existing contract not found")
    else:
        require(not output.exists(), "Output already exists")

    contract = capture(run, args.local_db)

    if args.verify_existing:
        verify_existing(contract, read_json(output))
        print("EXISTING_FILE_MODIFIED: FALSE")
    else:
        write_exclusive(output, contract)

    print("=== SCHEMA CAPTURE RESULT ===")
    print("TABLES:", len(contract["tables"]))
    print("VIEWS:", len(contract["views"]))
    print("GRAPH_RELEASES:", len(contract["graph_releases"]))
    print("OUTPUT:", output)
    print("STATUS: SCHEMA_CAPTURE_PASS")
    print("DEPLOYMENT_AUTHORIZED: FALSE")
    print("DATABASE_CHANGES: NONE")
    print("ELAPSED_SECONDS:", round(time.monotonic() - start, 2))


if __name__ == "__main__":
    main()
