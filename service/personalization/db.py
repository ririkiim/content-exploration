"""Resolve the integrated database explicitly; never fall back to legacy DB."""
import os
from pathlib import Path
from dotenv import load_dotenv
from psycopg.conninfo import make_conninfo, conninfo_to_dict

def database_url(explicit=None):
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    name = os.getenv("INTEGRATED_DATABASE_NAME")
    if not name:
        raise RuntimeError("INTEGRATED_DATABASE_NAME is required")
    url = explicit or os.getenv("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is required")
    params = conninfo_to_dict(url)
    if explicit and params.get("dbname") != name:
        raise ValueError("Explicit connection must target INTEGRATED_DATABASE_NAME")
    overrides = {"dbname": name, "connect_timeout": 8, "options": "-c search_path=public -c statement_timeout=30000"}
    if params.get("host") == "localhost":
        overrides["host"] = "127.0.0.1"
    return make_conninfo(url, **overrides)

def canonical_map(conn, ids):
    ids = sorted({i for i in ids if i is not None})
    if not ids:
        return {}
    rows = conn.execute("""SELECT e.entity_id, COALESCE(e.canonical_entity_id,e.entity_id) AS root_id,
        r.entity_id AS found_root, r.canonical_entity_id AS root_parent,
        e.entity_type, r.entity_type AS root_type
        FROM service_api_v1.structured_entity e LEFT JOIN service_api_v1.structured_entity r
        ON r.entity_id=COALESCE(e.canonical_entity_id,e.entity_id)
        WHERE e.entity_id=ANY(%s)""", (ids,)).fetchall()
    result = {}
    for row in rows:
        if row['found_root'] is None or row['root_parent'] is not None or row['entity_type'] != row['root_type']:
            raise ValueError("Invalid canonical entity mapping")
        result[row['entity_id']] = row['root_id']
    if set(result) != set(ids):
        raise ValueError("Unknown entity ID")
    return result

def normalize_events(conn, events):
    mapping = canonical_map(conn, [e.get(k) for e in events for k in ('entity_id','selected_entity_id')])
    return [{**e, **{k: mapping[e[k]] for k in ('entity_id','selected_entity_id') if e.get(k) is not None}} for e in events]
