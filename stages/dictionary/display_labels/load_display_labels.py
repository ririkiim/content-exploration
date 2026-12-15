# Load reviewed Korean display labels for concepts into serving_integration_v1.concept_display_label.

import csv
import subprocess
from pathlib import Path
import psycopg

HERE = Path(__file__).resolve().parent
path = Path.home() / "Backups/dictionary-identity/labels/translation_preview.tsv"

with path.open() as f:
    rows = [
        r for r in csv.DictReader(f, delimiter="\t")
        if r["status"] in ("TRANSLATE", "RULE")
    ]

assert len(rows) == len({r["node_key"] for r in rows})
assert rows

password = subprocess.check_output([
    "docker", "exec", "content-exploration-pgdatabase-1",
    "sh", "-c", 'printf "%s" "$POSTGRES_PASSWORD"'
], text=True)

with psycopg.connect(
    host="127.0.0.1", port=5433,
    dbname="content_exploration",
    user="root", password=password
) as conn:
    q = conn.execute

    q("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    q("SET LOCAL lock_timeout='5s'")
    q("SET LOCAL statement_timeout='180s'")
    q("SET LOCAL jit=off")

    assert q("""
        SELECT DISTINCT release_id
        FROM dictionary_quality_v1.active_mapping
    """).fetchall() == [("b01540ce291ba80c",)]

    nodes = dict(q("""
        SELECT node_key, display_label
        FROM service_api_v1.eligible_node
        WHERE node_type='CONCEPT'
    """))

    assert all(
        nodes.get(r["node_key"]) == r["original_label"]
        for r in rows
    )

    q((HERE / "create_display_labels.sql").read_text())

    with conn.cursor() as cur:
        cur.executemany("""
            INSERT INTO serving_integration_v1.concept_display_label
                (node_key, original_label, label_ko, method, policy_version)
            VALUES (%s,%s,%s,%s,'display-label-ko-v1')
            ON CONFLICT (node_key) DO UPDATE SET
                original_label=EXCLUDED.original_label,
                label_ko=EXCLUDED.label_ko,
                method=EXCLUDED.method,
                policy_version=EXCLUDED.policy_version,
                updated_at=now()
        """, [
            (r["node_key"], r["original_label"],
             r["label_ko"], r["status"])
            for r in rows
        ])

    actual = {
        k: (original, label)
        for k, original, label in q("""
            SELECT node_key, original_label, label_ko
            FROM service_api_v1.concept_display_label
        """)
    }

    assert all(
        actual.get(r["node_key"]) ==
        (r["original_label"], r["label_ko"])
        for r in rows
    )

print(f"PASS | 표시명 적재={len(rows)}")
