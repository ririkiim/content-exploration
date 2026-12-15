# Apply a reviewed concept identity mapping as a new dictionary release.

import argparse
import csv
import hashlib
import json
import subprocess
from pathlib import Path

import psycopg
from psycopg import sql

p = argparse.ArgumentParser()
p.add_argument("--prepared", required=True, type=Path)
base = p.parse_args().prepared

parent = json.loads(
    (base / "manifest.json").read_text()
)["parent_release"]

path = base / "mapping_preview/mapping_release.tsv"

with path.open() as f:
    delta = list(csv.DictReader(f, delimiter="\t"))

policy = "identity-incremental-v1"
release = hashlib.sha256(
    parent.encode() + policy.encode() + path.read_bytes()
).hexdigest()[:16]

schema = "dictionary_quality_v1"

tables = {
    "identity_mapping": "identity_mapping",
    "role_override": "role_overrides",
    "content_identity_exception": "content_identity_exceptions",
    "concept_access_policy": "access_policy",
    "relation_block": "relation_blocks"
}

password = subprocess.check_output([
    "docker", "exec", "content-exploration-pgdatabase-1",
    "sh", "-c",
    'printf "%s" "$POSTGRES_PASSWORD"'
], text=True)

with psycopg.connect(
    host="127.0.0.1", port=5433,
    dbname="content_exploration", user="root",
    password=password
) as conn:

    q = conn.execute

    q("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    q("SET LOCAL lock_timeout = '5s'")
    q("SET LOCAL statement_timeout = 0")
    q("SET LOCAL max_parallel_workers_per_gather = 0")
    q("SET LOCAL max_parallel_maintenance_workers = 0")
    q("SET LOCAL work_mem = '64MB'")

    existing = q("""
        SELECT release_id, concept_id, canonical_concept_id
        FROM dictionary_quality_v1.active_mapping
    """).fetchall()

    assert {r[0] for r in existing} == {parent}

    old = {r[1]: r[2] for r in existing}
    new = {r["concept_id"]: r["canonical_concept_id"] for r in delta}

    assert len(new) == len(delta)
    assert not old.keys() & new.keys()

    merged = old | new
    assert all(merged.get(c) == c for c in new.values())

    q("""
        INSERT INTO dictionary_quality_v1.release
            (release_id, policy_version, payload)
        SELECT %s, %s, payload::jsonb || jsonb_build_object(
            'parent_release_id', %s::text,
            'policy_version', %s::text
        )
        FROM dictionary_quality_v1.release
        WHERE release_id = %s
    """, (release, policy, parent, policy, parent))

    # 기존 정책 전체 승계
    for table in tables:
        ident = sql.Identifier(schema, table)

        cols = [
            r[0] for r in q("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = %s AND table_name = %s
                  AND column_name <> 'release_id'
                  AND is_generated = 'NEVER'
                  AND is_identity = 'NO'
                ORDER BY ordinal_position
            """, (schema, table))
        ]

        columns = sql.SQL(", ").join(map(sql.Identifier, cols))

        q(sql.SQL("""
            INSERT INTO {t} (release_id, {c})
            SELECT %s, {c} FROM {t}
            WHERE release_id = %s
        """).format(t=ident, c=columns), (release, parent))

    with conn.cursor() as cur:
        cur.executemany("""
            INSERT INTO dictionary_quality_v1.identity_mapping
            (release_id, concept_id, canonical_concept_id,
             display_label, basis, source)
            VALUES (%s,%s,%s,%s,%s,%s)
        """, [
            (
                release, r["concept_id"],
                r["canonical_concept_id"], r["display_label"],
                r["basis"], r["source"]
            )
            for r in delta
        ])

    # Release payload 동기화
    for table, key in tables.items():
        q(sql.SQL("""
            UPDATE dictionary_quality_v1.release
            SET payload = payload || jsonb_build_object(
                %s::text,
                (
                    SELECT COALESCE(
                        jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)::text),
                        '[]'::jsonb
                    )
                    FROM {} t WHERE release_id = %s
                )
            )
            WHERE release_id = %s
        """).format(sql.Identifier(schema, table)),
            (key, release, release))

    # 기존 View 정의 보존, Release ID만 교체
    views = q("""
        SELECT viewname, definition
        FROM pg_views
        WHERE schemaname = %s AND definition LIKE %s
    """, (schema, f"%{parent}%")).fetchall()

    assert {v[0] for v in views} == {
        "active_mapping", "active_role_override",
        "active_exception", "active_access_policy",
        "active_relation_block", "edge_identity_core"
    }

    for name, definition in views:
        q(sql.SQL("CREATE OR REPLACE VIEW {} AS {}").format(
            sql.Identifier(schema, name),
            sql.SQL(definition.replace(parent, release))
        ))

    assert dict(q("""
        SELECT concept_id, canonical_concept_id
        FROM dictionary_quality_v1.active_mapping
    """).fetchall()) == merged

    # 기존 그래프 갱신 함수 재사용
    q("SELECT graph_store_v1.refresh_graph()")

    # 기존 탐색 단절 사례 회귀 검증
    contents, origin = q("""
        SELECT COUNT(DISTINCT source_key),
               COUNT(*) FILTER (WHERE source_key = 'content:78990')
        FROM service_api_v1.semantic_edge
        WHERE edge_group = 'CONTENT_CONCEPT'
          AND target_key =
              'concept:C_1d58c72da575df448b6aaceade805816'
    """).fetchone()

    assert contents >= 143 and origin > 0

    aliases = ["concept:" + c for c, r in new.items() if c != r]

    assert q("""
        SELECT COUNT(*)
        FROM service_api_v1.semantic_edge
        WHERE source_key = ANY(%s) OR target_key = ANY(%s)
    """, (aliases, aliases)).fetchone()[0] == 0

print(f"PASS | Release={release} | 매핑={len(merged)} | 치매 후속 콘텐츠={contents-1}")
