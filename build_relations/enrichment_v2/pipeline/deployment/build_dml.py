"""Generate guarded deployment DML from verified local deltas."""

import argparse
import csv
import gzip
import hashlib
import json
import os
import re
import tempfile
import time

from collections import Counter
from pathlib import Path

from .baseline import file_sha256
from .build_delta import record_key
from .prepare import require, FLAT_KEYS


def qi(value):
    return '"' + value.replace('"', '""') + '"'


def ident(name):
    return ".".join(qi(x) for x in name.split("."))


def literal(value):
    return "'" + value.replace("'", "''") + "'"


def check(out, condition, message):
    out.write(f"""
DO $af05$
BEGIN
    IF ({condition}) IS DISTINCT FROM TRUE THEN
        RAISE EXCEPTION USING MESSAGE = {literal(message)};
    END IF;
END
$af05$;
""")


def join_keys(keys, left="t", right="s"):
    return " AND ".join(
        f"{left}.{qi(k)} = {right}.{qi(k)}"
        for k in keys
    )


def dependency_order(tables, schema):
    dependencies = {name: set() for name in tables}

    for name in tables:
        for c in schema[name]["constraints"]:
            if (
                c[1] == "f"
                and c[2] == name
                and c[3] in tables
                and c[3] != name
            ):
                dependencies[name].add(c[3])

    order = []

    while dependencies:
        ready = sorted(
            name for name, deps in dependencies.items()
            if not deps
        )

        require(ready, "Cyclic deployment dependency")

        for name in ready:
            order.append(name)
            del dependencies[name]

        for deps in dependencies.values():
            deps.difference_update(ready)

    return order


def valid_hash(value):
    return bool(re.fullmatch(r"[0-9a-f]{32}", value))


def emit_delete(out, directory, name, meta):
    if not meta["delete"]:
        return

    table = ident(name)
    keys = meta["keys"]
    join = join_keys(keys)

    key_json = ", ".join(
        f"{literal(k)}, k::jsonb -> {i}"
        for i, k in enumerate(keys)
    )

    key_columns = ", ".join(qi(k) for k in keys)
    missing = f"t.{qi(keys[0])} IS NULL"

    out.write(f"""
\\echo === DELETE {name} ===

CREATE TEMP TABLE raw_d (
    k text PRIMARY KEY,
    old_hash text NOT NULL
);

COPY raw_d FROM STDIN WITH CSV;
""")

    count = 0
    writer = csv.writer(out, lineterminator="\n")

    with gzip.open(
        directory / f"{name}.delete.csv.gz",
        "rt", newline=""
    ) as f:
        for key, old in csv.reader(f):
            require(valid_hash(old), "Invalid delete hash")
            writer.writerow([key, old])
            count += 1

    require(count == meta["delete"], name)
    out.write("\\.\n")

    out.write(f"""
CREATE TEMP TABLE stage_d AS
SELECT (
    jsonb_populate_record(
        NULL::{table},
        jsonb_build_object({key_json})
    )
).*,
    old_hash AS __old
FROM raw_d;

CREATE UNIQUE INDEX ON stage_d ({key_columns});
""")

    check(
        out,
        f"(SELECT count(*) FROM stage_d) = {count}",
        f"{name}: delete count mismatch"
    )

    check(
        out,
        f"""NOT EXISTS (
            SELECT 1 FROM stage_d s
            LEFT JOIN {table} t ON {join}
            WHERE {missing}
               OR md5(to_jsonb(t)::text)
                  IS DISTINCT FROM s.__old
        )""",
        f"{name}: delete conflict"
    )

    out.write(f"""
DELETE FROM {table} t
USING stage_d s
WHERE {join};
""")

    check(
        out,
        f"""NOT EXISTS (
            SELECT 1 FROM stage_d s
            JOIN {table} t ON {join}
        )""",
        f"{name}: delete verification failed"
    )

    out.write("DROP TABLE stage_d, raw_d;\n")


def emit_upsert(out, directory, name, meta, schema):
    if not meta["insert"] and not meta["update"]:
        return

    table = ident(name)
    keys = meta["keys"]
    join = join_keys(keys)

    columns = schema["columns"]
    names = [c["name"] for c in columns]

    require(
        not any(c["generated"] for c in columns),
        f"Generated column needs explicit handling: {name}"
    )

    require(
        not set(names) & {"__key", "__old", "__new"},
        f"Reserved staging column conflict: {name}"
    )

    require(
        not schema["triggers"],
        f"Unexpected user trigger: {name}"
    )

    require(
        not any(
            c["identity"] and c["name"] not in keys
            for c in columns
        ),
        f"Unexpected non-key identity column: {name}"
    )

    column_sql = ", ".join(qi(c) for c in names)
    key_sql = ", ".join(qi(k) for k in keys)

    key_expression = ", ".join(
        f"s.{qi(k)}" for k in keys
    )

    missing = f"t.{qi(keys[0])} IS NULL"

    assignments = ", ".join(
        f"{qi(c)} = s.{qi(c)}"
        for c in names if c not in keys
    )

    out.write(f"""
\\echo === UPSERT {name} ===

CREATE TEMP TABLE raw_u (
    k text PRIMARY KEY,
    old_hash text,
    new_hash text NOT NULL,
    payload jsonb NOT NULL
);

COPY raw_u FROM STDIN WITH CSV;
""")

    counts = Counter()
    writer = csv.writer(out, lineterminator="\n")

    with gzip.open(
        directory / f"{name}.upsert.csv.gz",
        "rt", newline=""
    ) as f:
        for key, old, new, payload in csv.reader(f):
            require(valid_hash(new), "Invalid new hash")
            require(not old or valid_hash(old),
                    "Invalid old hash")

            record = json.loads(payload)

            require(
                set(record) == set(names),
                f"Payload columns mismatch: {name}"
            )

            require(
                record_key(record, keys) == key,
                f"Payload key mismatch: {name}"
            )

            require(
                hashlib.md5(
                    payload.encode("utf-8")
                ).hexdigest() == new,
                f"Payload hash mismatch: {name}"
            )

            counts["update" if old else "insert"] += 1
            writer.writerow([key, old, new, payload])

    for action in ("insert", "update"):
        require(counts[action] == meta[action], name)

    out.write("\\.\n")

    out.write(f"""
CREATE TEMP TABLE stage_u AS
SELECT (
    jsonb_populate_record(NULL::{table}, payload)
).*,
    k AS __key,
    old_hash AS __old,
    new_hash AS __new
FROM raw_u;

CREATE UNIQUE INDEX ON stage_u ({key_sql});
""")

    check(
        out,
        f"""(
            SELECT count(*) FROM stage_u
            WHERE __old IS NULL
        ) = {meta['insert']}
        AND (
            SELECT count(*) FROM stage_u
            WHERE __old IS NOT NULL
        ) = {meta['update']}""",
        f"{name}: staging count mismatch"
    )

    check(
        out,
        f"""NOT EXISTS (
            SELECT 1 FROM stage_u s
            WHERE s.__key::jsonb
                IS DISTINCT FROM
                jsonb_build_array({key_expression})
            OR md5((
                to_jsonb(s)
                - ARRAY['__key','__old','__new']
            )::text) IS DISTINCT FROM s.__new
        )""",
        f"{name}: typed payload mismatch"
    )

    check(
        out,
        f"""NOT EXISTS (
            SELECT 1 FROM stage_u s
            LEFT JOIN {table} t ON {join}
            WHERE (
                s.__old IS NULL AND NOT ({missing})
            ) OR (
                s.__old IS NOT NULL
                AND (
                    {missing}
                    OR md5(to_jsonb(t)::text)
                       IS DISTINCT FROM s.__old
                )
            )
        )""",
        f"{name}: existing row conflict"
    )

    if meta["update"]:
        require(assignments, f"No update columns: {name}")

        out.write(f"""
UPDATE {table} t
SET {assignments}
FROM stage_u s
WHERE {join}
  AND s.__old IS NOT NULL;
""")

    if meta["insert"]:
        out.write(f"""
INSERT INTO {table} ({column_sql})
OVERRIDING SYSTEM VALUE
SELECT {column_sql}
FROM stage_u
WHERE __old IS NULL;
""")

    check(
        out,
        f"""NOT EXISTS (
            SELECT 1 FROM stage_u s
            LEFT JOIN {table} t ON {join}
            WHERE {missing}
               OR md5(to_jsonb(t)::text)
                  IS DISTINCT FROM s.__new
        )""",
        f"{name}: changed row verification failed"
    )

    out.write("DROP TABLE stage_u, raw_u;\n")


BULK_TYPES = {"text", "boolean", "bigint", "integer", "double precision"}


def csv_value(value):
    if value is None:
        return ""  # unquoted empty field = NULL

    if isinstance(value, bool):
        return "t" if value else "f"

    if isinstance(value, (int, float)):
        return repr(value)

    require(isinstance(value, str), "Unsupported bulk value")
    require("\\." not in value, "Unsupported bulk text value")

    return '"' + value.replace('"', '""') + '"'


def bulk_load_eligible(name, meta, schema):
    return (
        name in FLAT_KEYS
        and meta["before"] == 0
        and meta["update"] == 0
        and meta["delete"] == 0
        and meta["insert"] == meta["after"]
        and all(
            c["type"] in BULK_TYPES
            and not c["generated"]
            and not c["identity"]
            for c in schema["columns"]
        )
    )


def emit_bulk_load(out, directory, name, meta, schema):
    """Initial load of an empty flat table at a flat cutover.

    The generic upsert stages every row as jsonb first; for ~0.8M rows that
    exceeded the statement timeout on the 1GB server. Rows are copied as
    typed CSV instead. Payload hashes are checked here, and the final
    fingerprint guard still verifies every row remotely.
    """
    table = ident(name)
    names = [c["name"] for c in schema["columns"]]
    column_sql = ", ".join(qi(c) for c in names)

    check(
        out,
        f"NOT EXISTS (SELECT 1 FROM {table})",
        f"{name}: bulk load target is not empty"
    )

    out.write(f"""
\\echo === BULK LOAD {name} ===

COPY {table} ({column_sql}) FROM STDIN WITH (FORMAT csv);
""")

    count = 0

    with gzip.open(
        directory / f"{name}.upsert.csv.gz",
        "rt", newline=""
    ) as f:
        for key, old, new, payload in csv.reader(f):
            require(not old, f"Bulk load update row: {name}")
            require(valid_hash(new), "Invalid new hash")

            require(
                hashlib.md5(
                    payload.encode("utf-8")
                ).hexdigest() == new,
                f"Payload hash mismatch: {name}"
            )

            record = json.loads(payload)

            require(
                set(record) == set(names),
                f"Payload columns mismatch: {name}"
            )
            require(
                record_key(record, meta["keys"]) == key,
                f"Payload key mismatch: {name}"
            )

            out.write(
                ",".join(csv_value(record[c]) for c in names)
                + "\n"
            )
            count += 1

    require(count == meta["insert"], f"Bulk count mismatch: {name}")
    out.write("\\.\n")

    check(
        out,
        f"(SELECT count(*) FROM {table}) = {count}",
        f"{name}: bulk load count mismatch"
    )


def build(run):
    directory = run / "deployment"
    delta = directory / "delta_v1"
    manifest_path = delta / "manifest.json"

    manifest = json.loads(manifest_path.read_text())

    contract = json.loads(
        (directory / "schema_v1.json").read_text()
    )

    require(
        manifest["status"] == "LOCAL_DELTA_PASS",
        "Invalid delta status"
    )

    require(
        contract["run_id"] == manifest["run_id"],
        "Run mismatch"
    )

    require(
        contract["delta_manifest_sha256"]
        == file_sha256(manifest_path),
        "Delta manifest changed"
    )

    tables = manifest["tables"]
    schema = contract["tables"]

    for name, meta in tables.items():
        require(
            file_sha256(
                delta / f"{name}.upsert.csv.gz"
            ) == meta["upsert_sha256"],
            f"Upsert file changed: {name}"
        )

        require(
            file_sha256(
                delta / f"{name}.delete.csv.gz"
            ) == meta["delete_sha256"],
            f"Delete file changed: {name}"
        )

        if meta["delete"]:
            for c in schema[name]["constraints"]:
                if c[1] == "f" and c[3] == name:
                    require(
                        not re.search(
                            r"ON DELETE "
                            r"(CASCADE|SET NULL|SET DEFAULT)",
                            c[4], re.I
                        ),
                        f"Cascading deletion risk: {name}"
                    )

    order = dependency_order(tables, schema)

    final = directory / "dml_v1.sql.gz"

    require(
        not final.exists(),
        "DML output already exists"
    )

    fd, temp_name = tempfile.mkstemp(
        prefix=".dml-",
        suffix=".sql.gz",
        dir=directory
    )

    os.close(fd)
    temp = Path(temp_name)

    try:
        with gzip.open(temp, "wt", newline="") as out:
            out.write(
                "-- AF05 guarded DML fragment\n"
                "-- Requires deployment transaction, "
                "locks and snapshot DDL.\n"
                "-- Do not execute independently.\n"
                "\\set ON_ERROR_STOP on\n"
            )

            check(
                out,
                "current_setting("
                "'af05.deployment_run_id', true"
                ") = " + literal(manifest["run_id"]),
                "Deployment transaction guard missing"
            )

            print("=== DELETE ORDER ===")

            for name in reversed(order):
                if tables[name]["delete"]:
                    emit_delete(
                        out, delta, name, tables[name]
                    )

                    print("DELETE SQL PASS", name)

            print("\n=== INSERT / UPDATE ORDER ===")

            for name in order:
                meta = tables[name]

                if bulk_load_eligible(name, meta, schema[name]):
                    emit_bulk_load(
                        out, delta, name, meta,
                        schema[name]
                    )

                    print("BULK LOAD SQL PASS", name)

                elif meta["insert"] or meta["update"]:
                    emit_upsert(
                        out, delta, name, meta,
                        schema[name]
                    )

                    print("UPSERT SQL PASS", name)

            out.write(
                "\\echo === CHANGED ROWS DML PASS ===\n"
            )

        os.link(temp, final)

    finally:
        temp.unlink(missing_ok=True)

    print("\n=== DML GENERATION RESULT ===")
    print("TABLES:", len(tables))
    print("TOTALS:", manifest["totals"])
    print("OUTPUT:", final)
    print("SIZE_MB:", round(final.stat().st_size / 2**20, 2))
    print("SHA256:", file_sha256(final))
    print("STATUS: DML_GENERATED")
    print("REMOTE_CONTENT_VERIFIED: FALSE")
    print("DEPLOYMENT_AUTHORIZED: FALSE")
    print("DATABASE_CHANGES: NONE")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True)
    args = parser.parse_args()

    start = time.monotonic()

    build(Path(args.run_dir).resolve())

    print(
        "ELAPSED_SECONDS:",
        round(time.monotonic() - start, 2)
    )


if __name__ == "__main__":
    main()
