"""Assemble a guarded, transactional deployment package."""

import argparse
import gzip
import json
import os
import re
import shutil
import tempfile
import time

from pathlib import Path

from .baseline import file_sha256
from .build_dml import ident, qi, literal, check
from .prepare import require, FLAT_KEYS
from .serving_flat import (
    write_create_tables,
    write_flat_switch,
    write_source_restore,
    write_view_guard,
    write_flat_graph_checks,
)


def json_literal(value):
    return literal(json.dumps(
        value, ensure_ascii=False
    )) + "::jsonb"


def schema_check(out, name, table):
    relation = literal(name) + "::regclass"

    columns = [
        [
            c["name"],
            c["type"],
            c["not_null"],
            c["identity"],
            c["generated"],
            c["default"],
            c["sequence"],
        ]
        for c in table["columns"]
    ]

    check(
        out,
        f"""(
            SELECT jsonb_agg(
                jsonb_build_array(
                    a.attname,
                    format_type(a.atttypid, a.atttypmod),
                    a.attnotnull,
                    a.attidentity,
                    a.attgenerated,
                    pg_get_expr(d.adbin, d.adrelid),
                    pg_get_serial_sequence(
                        {literal(name)}, a.attname
                    )
                ) ORDER BY a.attnum
            )
            FROM pg_attribute a
            LEFT JOIN pg_attrdef d
              ON d.adrelid = a.attrelid
             AND d.adnum = a.attnum
            WHERE a.attrelid = {relation}
              AND a.attnum > 0
              AND NOT a.attisdropped
        ) = {json_literal(columns)}""",
        f"Remote column mismatch: {name}"
    )

    constraints = [
        c[1:] for c in table["constraints"]
    ]

    check(
        out,
        f"""(
            WITH actual AS (
                SELECT jsonb_build_array(
                    contype,
                    conrelid::regclass::text,
                    CASE WHEN confrelid <> 0
                        THEN confrelid::regclass::text
                    END,
                    pg_get_constraintdef(oid),
                    convalidated
                ) AS item
                FROM pg_constraint
                WHERE conrelid = {relation}
                   OR confrelid = {relation}
            ),
            expected AS (
                SELECT jsonb_array_elements(
                    {json_literal(constraints)}
                ) AS item
            )
            SELECT NOT EXISTS (
                (SELECT item FROM actual
                 EXCEPT ALL
                 SELECT item FROM expected)
                UNION ALL
                (SELECT item FROM expected
                 EXCEPT ALL
                 SELECT item FROM actual)
            )
        )""",
        f"Remote constraint mismatch: {name}"
    )

    indexes = []

    for definition, unique, valid, ready in table["indexes"]:
        match = re.search(r" USING .+$", definition)
        require(match, f"Unsupported index: {name}")
        require(valid and ready, f"Invalid index: {name}")

        indexes.append([
            match.group(0), unique, valid, ready
        ])

    check(
        out,
        f"""(
            WITH actual AS (
                SELECT jsonb_build_array(
                    substring(
                        pg_get_indexdef(indexrelid)
                        FROM ' USING .+$'
                    ),
                    indisunique,
                    indisvalid,
                    indisready
                ) AS item
                FROM pg_index
                WHERE indrelid = {relation}
            ),
            expected AS (
                SELECT jsonb_array_elements(
                    {json_literal(indexes)}
                ) AS item
            )
            SELECT NOT EXISTS (
                (SELECT item FROM actual
                 EXCEPT ALL
                 SELECT item FROM expected)
                UNION ALL
                (SELECT item FROM expected
                 EXCEPT ALL
                 SELECT item FROM actual)
            )
        )""",
        f"Remote index mismatch: {name}"
    )

    require(
        not table["triggers"],
        f"Unsupported user trigger: {name}"
    )

    check(
        out,
        f"""NOT EXISTS (
            SELECT 1 FROM pg_trigger
            WHERE tgrelid = {relation}
              AND NOT tgisinternal
        )""",
        f"Unexpected remote trigger: {name}"
    )


def verify_fingerprint(out, name, count, fp):
    require(
        re.fullmatch(r"[0-9a-f]{32}", fp),
        f"Invalid fingerprint: {name}"
    )

    out.write(f"\\echo === FINAL VERIFY {name} ===\n")

    check(
        out,
        f"""(
            SELECT count(*) = {int(count)}
               AND md5(COALESCE(
                   string_agg(
                       h, '' ORDER BY h COLLATE "C"
                   ), ''
               )) = {literal(fp)}
            FROM (
                SELECT md5(to_jsonb(t)::text) AS h
                FROM {ident(name)} t
            ) hashes
        )""",
        f"Final fingerprint mismatch: {name}"
    )


def sync_sequence(out, name, column, sequence):
    table = ident(name)
    col = qi(column)
    seq = ident(sequence)

    check(
        out,
        f"""(
            SELECT seqincrement = 1
               AND seqcache = 1
               AND NOT seqcycle
            FROM pg_sequence
            WHERE seqrelid = {literal(sequence)}::regclass
        )""",
        f"Unexpected sequence configuration: {sequence}"
    )

    out.write(f"""
DO $af05$
DECLARE
    required_next bigint;
    current_next bigint;
BEGIN
    SELECT COALESCE(max({col}), 0) + 1
      INTO required_next FROM {table};

    SELECT last_value +
           CASE WHEN is_called THEN 1 ELSE 0 END
      INTO current_next FROM {seq};

    IF required_next > current_next THEN
        EXECUTE {literal(
            f"ALTER SEQUENCE {seq} RESTART WITH "
        )} || required_next;
    END IF;
END
$af05$;
""")


def build(args):
    run = Path(args.run_dir).resolve()
    directory = run / "deployment"

    delta_path = directory / "delta_v1/manifest.json"
    schema_path = directory / "schema_v1.json"
    ddl_path = directory / "ddl_manifest_v1.json"

    delta = json.loads(delta_path.read_text())
    schema = json.loads(schema_path.read_text())
    ddl = json.loads(ddl_path.read_text())

    require(
        delta["status"] == "LOCAL_DELTA_PASS",
        "Invalid delta status"
    )

    require(
        ddl["status"] == "DDL_GENERATED",
        "Invalid DDL status"
    )

    require(
        delta["run_id"] == schema["run_id"]
        == ddl["run_id"],
        "Run ID mismatch"
    )

    require(
        file_sha256(delta_path)
        == schema["delta_manifest_sha256"]
        == ddl["delta_manifest_sha256"],
        "Delta manifest checksum mismatch"
    )

    require(
        file_sha256(schema_path) == ddl["schema_sha256"],
        "Schema checksum mismatch"
    )

    dml_file = directory / "dml_v1.sql.gz"
    create_file = directory / "snapshot_ddl_v1.sql"
    switch_file = directory / "view_switch_v1.sql"

    require(
        file_sha256(dml_file) == args.dml_sha256,
        "DML checksum mismatch"
    )

    require(
        file_sha256(create_file)
        == ddl["snapshot_ddl_sha256"],
        "Snapshot DDL checksum mismatch"
    )

    require(
        file_sha256(switch_file)
        == ddl["view_switch_sha256"],
        "View SQL checksum mismatch"
    )

    tables = delta["tables"]
    baseline = delta["baseline"]["tables"]
    parents = schema["parent_keys"]
    targets = schema["target_keys"]
    structures = schema["tables"]

    require(
        not set(parents) & set(targets),
        "Snapshot overlap"
    )

    mode = delta.get("serving_mode", "graph")
    previous_mode = delta.get("previous_serving_mode", "graph")
    flat = set(FLAT_KEYS)

    cutover = mode == "flat" and previous_mode == "graph"
    restore = mode == "graph" and previous_mode == "flat"

    require(
        set(baseline) - flat == (
            set(tables) - set(targets) - flat
        ) | set(parents),
        "Baseline coverage mismatch"
    )

    require(
        (previous_mode == "flat") == (flat <= set(baseline)),
        "Serving mode baseline mismatch"
    )

    print("SERVING MODE", mode, "PREVIOUS", previous_mode)

    base = Path(delta["baseline"]["source_directory"])

    parent_views = json.loads(
        (base / "relations/views.json").read_text()
    )

    if "views" in parent_views:
        parent_views = parent_views["views"]

    require(
        set(parent_views) == set(schema["views"])
        and all(
            isinstance(v, str)
            for v in parent_views.values()
        ),
        "Unsupported baseline view format"
    )

    releases = schema["graph_releases"]

    require(
        len(releases) == 1,
        "Unexpected graph release count"
    )

    release_key = releases[0]["release_key"]

    nodes = tables["graph_store_v1.node"]["after"]
    edges = tables["graph_store_v1.edge"]["after"]

    # In flat mode the remote graph tables stay frozen, so the release
    # row keeps the frozen counts instead of the local ones.
    require(
        mode == "flat"
        or (
            releases[0]["node_count"] == nodes
            and releases[0]["edge_count"] == edges
        ),
        "Local graph release count mismatch"
    )

    changes = {
        f"{kind}_{action}":
            tables[f"graph_store_v1.{kind}"][action]
        for kind in ("node", "edge")
        for action in ("insert", "update", "delete")
    }

    if mode == "flat":
        changes.update({
            f"{name.split('.')[1]}_{action}": tables[name][action]
            for name in FLAT_KEYS
            for action in ("insert", "update", "delete")
        })
        changes["serving_mode"] = "flat"

    # Flat tables are locked while they are deployed; after a
    # restore they stay in place untouched and untracked.
    locked_tables = sorted(
        (set(baseline) - (flat if mode == "graph" else set())) | {
            "graph_store_v1.release",
            "graph_store_v1.refresh_log",
        }
    )

    final = directory / "deploy_v2.sql.gz"

    require(
        not final.exists(),
        "Deployment SQL already exists"
    )

    fd, temp_name = tempfile.mkstemp(
        prefix=".deploy-",
        suffix=".sql.gz",
        dir=directory
    )

    os.close(fd)
    temp = Path(temp_name)

    try:
        with gzip.open(temp, "wt", newline="") as out:
            out.write(f"""
\\set ON_ERROR_STOP on
\\if :{{?apply}}
\\else
    \\set apply false
\\endif

BEGIN;

SET LOCAL TIME ZONE 'UTC';
SET LOCAL standard_conforming_strings = on;
SET LOCAL jit = off;
SET LOCAL work_mem = '16MB';
SET LOCAL max_parallel_workers_per_gather = 0;
SET LOCAL max_parallel_maintenance_workers = 0;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '1200s';

SET LOCAL af05.deployment_run_id =
    {literal(delta["run_id"])};

""")

            check(
                out,
                f"current_database() = "
                f"{literal(args.expected_db)}",
                "Unexpected deployment database"
            )

            check(
                out,
                "pg_try_advisory_xact_lock("
                "hashtextextended("
                "'content_policy_v1.refresh', 0))",
                "Another deployment or policy refresh is active"
            )

            out.write(
                "LOCK TABLE "
                + ", ".join(
                    ident(n) for n in locked_tables
                )
                + " IN SHARE ROW EXCLUSIVE MODE;\n"
            )

            # Guard the currently active serving views.
            out.write(
                "SET LOCAL search_path = public, pg_catalog;\n"
            )

            for name, definition in parent_views.items():
                check(
                    out,
                    f"pg_get_viewdef("
                    f"{literal(name)}::regclass, true)"
                    f" = {literal(definition)}",
                    f"Parent view drift: {name}"
                )

            dictionary = delta["local_active"][
                "dictionary_release_id"
            ]

            check(
                out,
                f"""(
                    SELECT count(DISTINCT release_id) = 1
                       AND min(release_id::text)
                           = {literal(dictionary)}
                    FROM dictionary_quality_v1.active_mapping
                )""",
                "Dictionary release mismatch"
            )

            out.write(
                "SET LOCAL search_path = pg_catalog, pg_temp;\n"
            )

            print("=== REMOTE SCHEMA GUARDS ===")

            for name in locked_tables:
                schema_check(
                    out, name, structures[name]
                )

                print("SCHEMA GUARD GENERATED", name)

            check(
                out,
                f"""(
                    SELECT count(*) = 1
                       AND bool_and(
                           release_key = {literal(release_key)}
                           AND node_count =
                               {baseline['graph_store_v1.node']['count']}
                           AND edge_count =
                               {baseline['graph_store_v1.edge']['count']}
                       )
                    FROM graph_store_v1.release
                )""",
                "Graph release baseline mismatch"
            )

            # Serving views must be in the state the baseline records.
            write_view_guard(out, previous_mode == "flat")

            if cutover:
                write_create_tables(
                    out, structures, schema["flat_collations"]
                )

                for name in sorted(flat):
                    schema_check(out, name, structures[name])

            # Serving add-on (build_addon.py): curated tables shipped whole,
            # applied before the DML inside the same transaction.
            addon_manifest = directory / "addon_manifest_v1.json"

            if addon_manifest.exists():
                addon = json.loads(addon_manifest.read_text())
                addon_file = directory / "addon_v1.sql"

                require(
                    file_sha256(addon_file) == addon["sql_sha256"],
                    "Add-on checksum mismatch"
                )

                out.write(addon_file.read_text() + "\n")
                print("ADDON INCLUDED", sorted(addon["tables"]))

            out.write(create_file.read_text() + "\n")

            for parent, target in zip(
                parents, targets, strict=True
            ):
                schema_check(
                    out, target, structures[target]
                )

                # Refuse unexpected privileges introduced
                # by remote default ACL settings.
                check(
                    out,
                    f"""(
                        SELECT
                            a.relowner = b.relowner
                            AND COALESCE(
                                a.relacl,
                                acldefault('r', a.relowner)
                            ) = COALESCE(
                                b.relacl,
                                acldefault('r', b.relowner)
                            )
                        FROM pg_class a, pg_class b
                        WHERE a.oid =
                            {literal(target)}::regclass
                          AND b.oid =
                            {literal(parent)}::regclass
                    )""",
                    f"Snapshot privilege mismatch: {target}"
                )

            with gzip.open(dml_file, "rt") as source:
                shutil.copyfileobj(source, out)

            print("\n=== SEQUENCE GUARDS ===")

            for name in tables:
                for column in structures[name]["columns"]:
                    sequence = column["sequence"]

                    if sequence:
                        sync_sequence(
                            out,
                            name,
                            column["name"],
                            sequence
                        )

                        print(
                            "SEQUENCE SQL GENERATED",
                            sequence
                        )

            # Keep full final verification for the first
            # automated deployment.
            print("\n=== FINAL FINGERPRINT GUARDS ===")

            for name, meta in tables.items():
                verify_fingerprint(
                    out,
                    name,
                    meta["after"],
                    meta["target_fingerprint"]
                )

                print("FINAL CHECK GENERATED", name)

            # Previous snapshots must remain unchanged.
            for name in parents:
                verify_fingerprint(
                    out,
                    name,
                    baseline[name]["count"],
                    baseline[name]["fingerprint"]
                )

                print("PARENT CHECK GENERATED", name)

            if mode == "flat":
                write_flat_graph_checks(out)

            check(
                out,
                """NOT EXISTS (
                    SELECT 1 FROM graph_store_v1.edge e
                    LEFT JOIN graph_store_v1.node s
                      ON s.node_key = e.source_key
                    LEFT JOIN graph_store_v1.node t
                      ON t.node_key = e.target_key
                    WHERE s.node_key IS NULL
                       OR t.node_key IS NULL
                )""",
                "Invalid graph endpoints"
            )

            # Frozen graph tables may still hold nodes blocked after
            # the cutover; flat mode checks the served tables instead.
            if mode == "graph":
                check(
                    out,
                    """NOT EXISTS (
                        SELECT 1
                        FROM graph_store_v1.node
                        JOIN content_policy_v1.blocked_node
                          USING (node_key)
                    )""",
                    "Blocked graph node"
                )

                check(
                    out,
                    """NOT EXISTS (
                        SELECT 1 FROM graph_store_v1.edge
                        WHERE edge_group = 'TOPIC_CONCEPT'
                          AND general_semantic_eligible
                    )""",
                    "Invalid topic concept eligibility"
                )

            check(
                out,
                """NOT EXISTS (
                    SELECT 1
                    FROM content_policy_v1.topic_owner o
                    LEFT JOIN enrichment.active_topics a
                      ON a.topic_id = o.topic_id
                     AND a.content_id = o.content_id
                     AND a.release_id = o.release_id
                    WHERE a.topic_id IS NULL
                )""",
                "Topic owner source release mismatch"
            )

            out.write(switch_file.read_text() + "\n")

            if cutover:
                for name in sorted(flat):
                    out.write(f"ANALYZE {ident(name)};\n")

                write_flat_switch(out, schema["service_views"])

            if restore:
                write_source_restore(out, schema["service_views"])

            for name, definition in schema["views"].items():
                check(
                    out,
                    f"pg_get_viewdef("
                    f"{literal(name)}::regclass, false)"
                    f" = {literal(definition)}",
                    f"Final view mismatch: {name}"
                )

            out.write(f"""
UPDATE graph_store_v1.release
SET node_count = {nodes},
    edge_count = {edges}
WHERE release_key = {literal(release_key)};
""")

            check(
                out,
                f"""(
                    SELECT count(*) = 1
                       AND bool_and(
                           node_count = {nodes}
                           AND edge_count = {edges}
                       )
                    FROM graph_store_v1.release
                    WHERE release_key = {literal(release_key)}
                )""",
                "Graph release update failed"
            )

            # Avoid consuming a refresh_log sequence
            # value during a rollback-only dry run.
            out.write(f"""
\\if :apply

INSERT INTO graph_store_v1.refresh_log(
    release_key, changes
)
VALUES (
    {literal(release_key)},
    {json_literal(changes)}
);

\\endif

\\echo === ALL VALIDATION PASS ===

\\if :apply
    COMMIT;
\\else
    ROLLBACK;
\\endif
""")

        os.link(temp, final)

    finally:
        temp.unlink(missing_ok=True)

    print("\n=== DEPLOYMENT SQL RESULT ===")
    print("OUTPUT:", final)
    print("SIZE_MB:", round(final.stat().st_size / 2**20, 2))
    print("SHA256:", file_sha256(final))
    print("FINAL_FINGERPRINTS:", len(tables) + len(parents))
    print("DEFAULT_MODE: ROLLBACK")
    print("STATUS: DEPLOYMENT_SQL_GENERATED")
    print("REMOTE_CONTENT_VERIFIED: FALSE")
    print("DEPLOYMENT_AUTHORIZED: FALSE")
    print("DATABASE_CHANGES: NONE")


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--expected-db", required=True)
    parser.add_argument("--dml-sha256", required=True)

    start = time.monotonic()

    build(parser.parse_args())

    print(
        "ELAPSED_SECONDS:",
        round(time.monotonic() - start, 2)
    )


if __name__ == "__main__":
    main()
