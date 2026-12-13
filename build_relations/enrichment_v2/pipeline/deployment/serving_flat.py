"""Flat serving tables (AF05_SERVING_MODE=flat).

Local: rebuild serving_lite_v1.node_flat/edge_flat from the local source
tables and views before the delta is built.

Remote SQL helpers: create the flat tables at cutover, switch the
service_api_v1 views to the flat bodies, or restore the source bodies when a
graph run follows flat mode.
"""

import argparse
import re
import time

from pathlib import Path

from ..incremental.export_extraction import connect_local
from .build_dml import ident, qi, literal, check
from .prepare import (
    FLAT_KEYS,
    SERVICE_VIEW_NAMES,
    require,
)


SQL_DIR = Path(__file__).resolve().parent / "sql"
BUILD_SQL = SQL_DIR / "serving_flat_build.sql"
VIEWS_SQL = SQL_DIR / "serving_flat_views.sql"
FLAT_SCHEMA = "serving_lite_v1"


def flat_view_bodies():
    text = VIEWS_SQL.read_text()

    bodies = dict(re.findall(
        r"^-- view: (\S+)\n(.*?);\n",
        text,
        re.S | re.M,
    ))

    require(
        set(bodies) == set(SERVICE_VIEW_NAMES),
        "Flat view SQL coverage mismatch"
    )

    return bodies


def view_sql(name, body, options):
    with_options = (
        f" WITH ({', '.join(options)})" if options else ""
    )

    return (
        f"CREATE OR REPLACE VIEW {ident(name)}{with_options} AS\n"
        f"{body.strip().rstrip(';')};\n"
    )


def write_flat_switch(out, service_views):
    """Point the service views at the flat tables, keeping options."""
    bodies = flat_view_bodies()

    out.write("\\echo === SERVING VIEW SWITCH: FLAT ===\n")

    for name in SERVICE_VIEW_NAMES:
        out.write(view_sql(
            name, bodies[name],
            service_views[name]["options"],
        ))

    for name in SERVICE_VIEW_NAMES:
        check(
            out,
            f"pg_get_viewdef({literal(name)}::regclass, true)"
            f" LIKE '%{FLAT_SCHEMA}.%'",
            f"Flat view switch failed: {name}"
        )


def write_source_restore(out, service_views):
    """Restore the original service view bodies (rollback path)."""
    out.write("\\echo === SERVING VIEW SWITCH: SOURCE ===\n")

    for name in SERVICE_VIEW_NAMES:
        view = service_views[name]

        out.write(view_sql(
            name, view["definition"], view["options"]
        ))

    for name in SERVICE_VIEW_NAMES:
        check(
            out,
            f"pg_get_viewdef({literal(name)}::regclass, true)"
            f" = {literal(service_views[name]['definition'])}",
            f"Source view restore failed: {name}"
        )


def write_view_guard(out, flat):
    for name in SERVICE_VIEW_NAMES:
        condition = (
            f"pg_get_viewdef({literal(name)}::regclass, true)"
            f" LIKE '%{FLAT_SCHEMA}.%'"
        )

        if not flat:
            condition = f"NOT ({condition})"

        check(
            out,
            condition,
            f"Unexpected serving view state: {name}"
        )


def write_create_tables(out, structures, collations):
    """Create the flat tables at cutover from the captured local schema."""
    out.write(
        f"\\echo === CREATE FLAT SERVING TABLES ===\n"
        f"CREATE SCHEMA IF NOT EXISTS {qi(FLAT_SCHEMA)};\n"
    )

    for name in FLAT_KEYS:
        check(
            out,
            f"to_regclass({literal(name)}) IS NULL",
            f"Flat table already exists: {name}"
        )

        table = structures[name]

        collation = collations.get(name, {})

        columns = ",\n    ".join(
            f"{qi(c['name'])} {c['type']}"
            + (
                f" COLLATE {qi(collation[c['name']])}"
                if c["name"] in collation else ""
            )
            + (" NOT NULL" if c["not_null"] else "")
            for c in table["columns"]
        )

        require(
            not any(
                c["identity"] or c["generated"] or c["default"]
                for c in table["columns"]
            ),
            f"Unsupported flat column: {name}"
        )

        out.write(f"CREATE TABLE {ident(name)} (\n    {columns}\n);\n")

        constraint_indexes = set()

        for conname, contype, rel, _, definition, _ in (
            table["constraints"]
        ):
            if contype == "n":
                continue  # NOT NULL is part of the column list

            require(
                contype == "p" and rel == name,
                f"Unsupported flat constraint: {name}"
            )

            constraint_indexes.add(conname)

            out.write(
                f"ALTER TABLE {ident(name)} ADD CONSTRAINT "
                f"{qi(conname)} {definition};\n"
            )

        for definition, unique, valid, ready in table["indexes"]:
            index = re.match(
                r"CREATE (?:UNIQUE )?INDEX (\S+) ON ",
                definition
            )

            require(index, f"Unsupported index: {name}")

            if index.group(1) in constraint_indexes:
                continue

            out.write(definition + ";\n")

        out.write(
            f"REVOKE ALL ON {ident(name)} FROM PUBLIC;\n"
        )

    # The service views are owned by another role (e.g. service_deploy_um),
    # so the flat tables need the same grants the graph tables have on the
    # target server; otherwise every switched view fails with
    # "permission denied". Copied from graph_store_v1 at apply time.
    out.write(r"""
DO $af05$
DECLARE
    g record;
BEGIN
    FOR g IN
        SELECT DISTINCT pg_get_userbyid(a.grantee) AS role
        FROM pg_namespace n, aclexplode(n.nspacl) a
        WHERE n.nspname = 'graph_store_v1'
          AND a.privilege_type = 'USAGE'
          AND a.grantee <> 0
          AND a.grantee <> n.nspowner
    LOOP
        EXECUTE format(
            'GRANT USAGE ON SCHEMA serving_lite_v1 TO %I', g.role
        );
    END LOOP;

    FOR g IN
        SELECT pg_get_userbyid(a.grantee) AS role,
               string_agg(a.privilege_type, ', ') AS privileges
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace,
             aclexplode(c.relacl) a
        WHERE n.nspname = 'graph_store_v1'
          AND c.relname = 'edge'
          AND a.grantee <> 0
          AND a.grantee <> c.relowner
        GROUP BY a.grantee
    LOOP
        EXECUTE format(
            'GRANT %s ON serving_lite_v1.edge_flat, '
            'serving_lite_v1.node_flat TO %I',
            g.privileges, g.role
        );
    END LOOP;
END
$af05$;
""")


def write_flat_graph_checks(out):
    """Graph integrity checks, applied to the served (flat) tables."""
    check(
        out,
        """NOT EXISTS (
            SELECT 1 FROM serving_lite_v1.edge_flat e
            LEFT JOIN serving_lite_v1.node_flat s
              ON s.node_key = e.source_key
            LEFT JOIN serving_lite_v1.node_flat t
              ON t.node_key = e.target_key
            WHERE e.is_eligible
              AND (s.node_key IS NULL OR t.node_key IS NULL)
        )""",
        "Invalid flat endpoints"
    )

    check(
        out,
        """NOT EXISTS (
            SELECT 1
            FROM serving_lite_v1.node_flat
            JOIN content_policy_v1.blocked_node
              USING (node_key)
        )""",
        "Blocked flat node"
    )

    check(
        out,
        """NOT EXISTS (
            SELECT 1 FROM serving_lite_v1.edge_flat
            WHERE edge_group = 'TOPIC_CONCEPT'
              AND general_semantic_eligible
        )""",
        "Invalid flat topic concept eligibility"
    )


def build_local(local_db):
    start = time.monotonic()
    statements = BUILD_SQL.read_text()

    with connect_local() as conn:
        conn.autocommit = True  # the build script has its own transaction

        database = conn.execute(
            "SELECT current_database()"
        ).fetchone()[0]

        require(
            database == local_db,
            f"Unexpected database: {database}"
        )

        for name in SERVICE_VIEW_NAMES:
            definition = conn.execute(
                "SELECT pg_get_viewdef(%s::regclass, false)",
                (name,)
            ).fetchone()[0]

            require(
                f"{FLAT_SCHEMA}." not in definition,
                f"Local service view reads flat tables: {name}"
            )

        conn.execute("SET max_parallel_workers_per_gather = 0")
        conn.execute(statements)

        counts = {
            name: conn.execute(
                f"SELECT count(*) FROM {ident(name)}"
            ).fetchone()[0]
            for name in FLAT_KEYS
        }

    print("=== LOCAL FLAT BUILD RESULT ===")

    for name, count in counts.items():
        print("ROWS", name, count)

    print("ELAPSED_SECONDS:", round(time.monotonic() - start, 1))
    print("STATUS: LOCAL_FLAT_BUILD_PASS")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--local-db", required=True)
    args = parser.parse_args()

    build_local(args.local_db)


if __name__ == "__main__":
    main()
