"""Serving add-on fragment: small curated tables shipped whole with each deployment.

These tables are not tracked by the delta baseline. Each deployment replaces their
remote contents with the local ones, inside the deployment transaction:

- serving_integration_v1.topic_priority_v1 and the service_api_v1.topic_priority view
  (all stored versions; the view keeps the local definition).
- serving_integration_v1.concept_display_label and its service view.

A table that does not exist locally is skipped, so a database without these
features builds the same deployment as before.

Output: deployment/addon_v1.sql and addon_manifest_v1.json. build_deploy includes the
fragment when the manifest exists.
"""

import argparse
import json
import os
import tempfile
from pathlib import Path

from ..incremental.export_extraction import connect_local
from .baseline import file_sha256
from .build_dml import check, ident, literal
from .prepare import require

TABLES = (
    {
        "name": "serving_integration_v1.topic_priority_v1",
        "ddl": """
CREATE TABLE IF NOT EXISTS serving_integration_v1.topic_priority_v1 (
    topic_key text NOT NULL,
    priority text NOT NULL CHECK (priority IN ('primary', 'secondary')),
    policy_version text NOT NULL,
    salience text CHECK (salience IN ('central', 'major', 'minor')),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (policy_version, topic_key)
);
CREATE INDEX IF NOT EXISTS topic_priority_v1_key
ON serving_integration_v1.topic_priority_v1 (topic_key);
""",
        "views": ("service_api_v1.topic_priority",),
    },
    {
        "name": "serving_integration_v1.concept_display_label",
        "ddl": """
CREATE TABLE IF NOT EXISTS serving_integration_v1.concept_display_label (
    node_key text COLLATE "C" PRIMARY KEY,
    original_label text NOT NULL,
    label_ko text NOT NULL,
    method text NOT NULL CHECK (method IN ('TRANSLATE','RULE')),
    policy_version text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (length(btrim(label_ko)) BETWEEN 1 AND 100)
);
""",
        "views": ("service_api_v1.concept_display_label",),
    },
)


def table_ddl(spec):
    return spec["ddl"]


def exists(conn, name):
    return conn.execute("SELECT to_regclass(%s) IS NOT NULL", (name,)).fetchone()[0]


def columns(conn, name):
    return [r[0] for r in conn.execute("""
        SELECT attname FROM pg_attribute
        WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped
        ORDER BY attnum
    """, (name,))]


def build(run, local_db):
    directory = run / "deployment"
    sql_path = directory / "addon_v1.sql"
    manifest_path = directory / "addon_manifest_v1.json"

    for path in (sql_path, manifest_path):
        require(not path.exists(), f"Output already exists: {path}")

    guard = (
        "current_setting('af05.deployment_run_id', true) IS NOT NULL"
    )

    manifest = {"contract_version": "deployment-addon-v1", "tables": {}, "views": {}}

    with connect_local() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        conn.execute("SET LOCAL search_path = public, pg_catalog")
        require(
            local_db is None
            or conn.execute("SELECT current_database()").fetchone()[0] == local_db,
            "Unexpected local database",
        )

        with tempfile.TemporaryDirectory(prefix=".addon-", dir=directory) as tmp:
            tmp_sql = Path(tmp) / sql_path.name
            with tmp_sql.open("w") as out:
                out.write("-- AF05 serving add-on fragment\n\\set ON_ERROR_STOP on\n")
                check(out, guard, "Deployment transaction guard missing")
                out.write("SET LOCAL search_path = public, pg_catalog;\n")

                for spec in TABLES:
                    name = spec["name"]
                    if not exists(conn, name):
                        print("ADDON SKIP", name)
                        continue

                    cols = columns(conn, name)
                    col_sql = ", ".join('"' + c.replace('"', '""') + '"' for c in cols)
                    with conn.cursor().copy(
                        f"COPY (SELECT {col_sql} FROM {ident(name)} ORDER BY 1, 2) "
                        "TO STDOUT WITH CSV"
                    ) as copy:
                        text = b"".join(bytes(block) for block in copy).decode()
                    count = conn.execute(f"SELECT count(*) FROM {ident(name)}").fetchone()[0]
                    require(text.count("\\.\n") == 0, f"Unsafe CSV terminator in {name}")

                    out.write(table_ddl(spec) + "\n")
                    out.write(f"DELETE FROM {ident(name)};\n")
                    out.write(f"COPY {ident(name)} ({col_sql}) FROM STDIN WITH CSV;\n")
                    out.write(text)
                    out.write("\\.\n")
                    check(out, f"(SELECT count(*) FROM {ident(name)}) = {count}",
                          f"Add-on count mismatch: {name}")
                    manifest["tables"][name] = {"rows": count, "columns": cols}
                    print("ADDON TABLE", name, f"ROWS={count}")

                    for view in spec["views"]:
                        if not exists(conn, view):
                            continue
                        definition = conn.execute(
                            "SELECT pg_get_viewdef(%s::regclass, false)", (view,)
                        ).fetchone()[0].strip().rstrip(";")
                        options = conn.execute(
                            "SELECT reloptions FROM pg_class WHERE oid = %s::regclass", (view,)
                        ).fetchone()[0]
                        with_sql = f" WITH ({', '.join(options)})" if options else ""
                        out.write(f"\nCREATE OR REPLACE VIEW {ident(view)}{with_sql} AS\n{definition};\n")
                        grants = conn.execute("""
                            SELECT DISTINCT grantee FROM information_schema.role_table_grants
                            WHERE table_schema || '.' || table_name = %s
                              AND privilege_type = 'SELECT' AND grantee <> current_user
                        """, (view,)).fetchall()
                        for (role,) in grants:
                            out.write(
                                f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {literal(role)}) "
                                f"THEN EXECUTE 'GRANT SELECT ON {ident(view)} TO {role}'; END IF; END $$;\n"
                            )
                        manifest["views"][view] = definition
                        print("ADDON VIEW", view)

                out.write("SET LOCAL search_path = pg_catalog, pg_temp;\n")

            manifest["sql_sha256"] = file_sha256(tmp_sql)
            tmp_manifest = Path(tmp) / manifest_path.name
            tmp_manifest.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
            os.link(tmp_sql, sql_path)
            os.link(tmp_manifest, manifest_path)

        conn.rollback()

    print("STATUS: ADDON_GENERATED")
    print("ADDON_SHA256:", manifest["sql_sha256"])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--local-db", default=None)
    args = parser.parse_args()
    build(Path(args.run_dir).resolve(), args.local_db)


if __name__ == "__main__":
    main()
