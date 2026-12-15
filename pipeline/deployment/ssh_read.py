# Read production DB state through SSH and container-local psql (read only).

import json
import shlex
import subprocess

from psycopg import sql


def literal(value):
    return sql.Literal(value).as_string()


def identifier(name):
    return sql.Identifier(*name.split(".")).as_string()


def read_remote(args, tables, views, new_tables, *, metadata_only=False):
    statements = [
        "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;",
        "SET LOCAL TIME ZONE 'UTC';",
        "SET LOCAL jit = off;",
        "SET LOCAL work_mem = '16MB';",
        "SET LOCAL max_parallel_workers_per_gather = 0;",
        "SET LOCAL lock_timeout = '5s';",
        ("SET LOCAL statement_timeout = '20s';" if metadata_only else "SET LOCAL statement_timeout = '1200s';"),
        """
        SELECT json_build_object(
            'kind', 'database',
            'value', current_database()
        );
        """,
        """
        SELECT json_build_object(
            'kind', 'dictionary',
            'value', COALESCE(
                json_agg(release_id ORDER BY release_id),
                '[]'::json
            )
        )
        FROM (
            SELECT DISTINCT release_id::text AS release_id
            FROM dictionary_quality_v1.active_mapping
        ) AS d;
        """,
    ]

    for name in views:
        statements.append(f"""
            SELECT json_build_object(
                'kind', 'view',
                'name', {literal(name)},
                'value', pg_get_viewdef(
                    {literal(name)}::regclass, false
                )
            );
        """)

    for name in new_tables:
        statements.append(f"""
            SELECT json_build_object(
                'kind', 'exists',
                'name', {literal(name)},
                'value',
                    to_regclass({literal(name)}) IS NOT NULL
            );
        """)

    for name in tables:
        if metadata_only:
            statements.append(f"""
                SELECT json_build_object(
                    'kind', 'table',
                    'name', {literal(name)},
                    'value', json_build_object(
                        'columns', (
                            SELECT json_agg(
                                json_build_array(
                                    attname,
                                    format_type(atttypid, atttypmod),
                                    attnotnull,
                                    attidentity,
                                    attgenerated
                                )
                                ORDER BY attnum
                            )
                            FROM pg_attribute
                            WHERE attrelid =
                                {literal(name)}::regclass
                              AND attnum > 0
                              AND NOT attisdropped
                        )
                    )
                );
            """)
            continue

        statements.append(f"\\warn REMOTE_TABLE_START {name}")
        statements.append(f"""
            SELECT json_build_object(
                'kind', 'table',
                'name', {literal(name)},
                'value', json_build_object(
                    'columns', (
                        SELECT json_agg(
                            json_build_array(
                                attname,
                                format_type(
                                    atttypid, atttypmod
                                ),
                                attnotnull,
                                attidentity,
                                attgenerated
                            )
                            ORDER BY attnum
                        )
                        FROM pg_attribute
                        WHERE attrelid =
                            {literal(name)}::regclass
                          AND attnum > 0
                          AND NOT attisdropped
                    ),
                    'count', count(*),
                    'fingerprint', md5(COALESCE(
                        string_agg(
                            h, '' ORDER BY h COLLATE "C"
                        ),
                        ''
                    ))
                )
            )
            FROM (
                SELECT md5(to_jsonb(t)::text) AS h
                FROM {identifier(name)} AS t
            ) AS hashes;
        """)

        statements.append(f"\\warn REMOTE_TABLE_DONE {name}")

    statements.append("ROLLBACK;")

    remote_command = shlex.join([
        "sudo", "-n", "docker", "exec", "-i",
        args.remote_container,
        "psql", "-X", "-qAt",
        "-v", "ON_ERROR_STOP=1",
        "-U", args.remote_user,
        "-d", args.remote_db,
    ])

    command = [
        "gcloud", "compute", "ssh",
        args.remote_vm,
        f"--project={args.remote_project}",
        f"--zone={args.remote_zone}",
        "--tunnel-through-iap",
        "--quiet",
        f"--command={remote_command}",
        "--", "-T",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=10",
        "-o", "ConnectTimeout=15",
    ]

    print("REMOTE_READ START", flush=True)

    completed = subprocess.run(
        command,
        input="\n".join(statements) + "\n",
        stdout=subprocess.PIPE,
        text=True,
        check=True,
    )

    records = [
        json.loads(line)
        for line in completed.stdout.splitlines()
        if line.strip()
    ]

    result = {
        "views": {},
        "tables": {},
        "exists": {},
    }

    for record in records:
        kind = record["kind"]

        if kind in ("database", "dictionary"):
            if kind in result:
                raise RuntimeError(
                    f"Duplicate remote result: {kind}"
                )
            result[kind] = record["value"]

        elif kind in ("view", "table", "exists"):
            key = {
                "view": "views",
                "table": "tables",
                "exists": "exists",
            }[kind]

            name = record["name"]

            if name in result[key]:
                raise RuntimeError(
                    f"Duplicate remote result: {name}"
                )

            result[key][name] = record["value"]

        else:
            raise RuntimeError(
                f"Unexpected result: {kind}"
            )

    if (
        result.get("database") != args.remote_db
        or "dictionary" not in result
        or set(result["views"]) != set(views)
        or set(result["tables"]) != set(tables)
        or set(result["exists"]) != set(new_tables)
    ):
        raise RuntimeError("Incomplete remote state")

    if metadata_only:
        result["verification_scope"] = "METADATA_ONLY"
        print("REMOTE_METADATA PASS", flush=True)
    else:
        print("REMOTE_READ PASS", flush=True)

    return result
