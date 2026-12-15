# Manage the topic_quality_v1 feature store: init, migrate, load, validate and activate runs.

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

import pandas as pd
import psycopg
from psycopg.types.json import Jsonb

HERE = Path(__file__).resolve().parent
from paths import TOPIC_PRIORITY_DIR
from topic_priority import build_features as bf
from topic_priority.make_sql import CORPUS_COLS

REAL = "topic_quality_v1"
V2_TABLES = {"policy_version", "active_policy", "feature_run", "corpus_snapshot", "corpus_anchor_stats",
             "feature_row", "feature_run_member", "current_corpus"}
V0_TABLES = {"policy_version", "active_policy", "topic_features", "load_log"}
# 검증: 모든 행에서 값이 있어야 하는 열
REQUIRED_COLS = """topic_id content_id content_type release_id input_hash topic_content_hash aux_hash work_meta_hash
work_topic_set_hash feature_version source_snapshot_id topic_type evidence_level confidence semantic_review_status
b04_toc_hold n_evidence n_evidence_sources n_evidence_desc n_evidence_wiki n_evidence_toc n_evidence_sentences
single_sentence_evidence toc_only n_evidence_invalid n_anchors n_source_keywords b03_accepted_n b03_held_n
b03_rejected_n n_serving_edges n_primary n_expansion n_quality_gate_passed n_inbound_edges n_topics_in_work
centroid_cos has_embedding desc_chars toc_chars wiki_chars""".split()


def connect(autocommit=True):  # 쓰기는 모두 명시적 conn.transaction() 블록 안에서
    conn = psycopg.connect(bf.load_dsn("DATABASE_URL"), application_name="topic_quality_v1_store",
                           autocommit=autocommit)
    i = conn.info
    if i.host not in ("localhost", "127.0.0.1", "::1") or int(i.port) != 5433 or i.dbname != "content_exploration":
        sys.exit(f"[stop] 로컬 대상이 아닙니다 (host={i.host!r}, port={i.port}, db={i.dbname!r})")
    return conn


def tables(conn, schema):
    with conn.cursor() as cur:
        cur.execute("SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = %s AND c.relkind = 'r'", (schema,))
        return {r[0] for r in cur.fetchall()}


def schema_exists(conn, schema):
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (schema,))
        return cur.fetchone() is not None


def require_v2(conn, schema):
    t = tables(conn, schema)
    if not V2_TABLES <= t:
        sys.exit(f"[stop] {schema} 가 v2 구조가 아닙니다: {sorted(t)}")


def py(v):
    if v is None or v is pd.NA:
        return None
    if isinstance(v, float) and v != v:
        return None
    if isinstance(v, list):
        return [py(x) for x in v]
    return v.item() if hasattr(v, "item") else v


# ------------------------------------------------------------------ init / migrate / drop

def cmd_init(a):
    conn = connect(autocommit=True)
    if schema_exists(conn, a.schema):
        sys.exit(f"[stop] {a.schema} 가 이미 있습니다. init 은 새 스키마에만 씁니다.")
    conn.execute((HERE / "sql/schema_v2.sql.tmpl").read_text().format(schema=a.schema))
    print(f"[init] {a.schema} v2 생성")


def cmd_migrate(a):
    conn = connect(autocommit=True)
    t = tables(conn, REAL)
    if a.apply:
        if t != V0_TABLES:
            sys.exit(f"[stop] {REAL} 가 v0 구조가 아니라 이전하지 않습니다: {sorted(t)}")
        conn.execute((HERE / f"sql/migrate_{a.apply}_run_registry.sql").read_text())
        print(f"[migrate] {REAL} v0 → v2, 기존 행은 topic_features_v0 로 보존")
    else:
        conn.execute((HERE / f"sql/rollback_{a.rollback}_run_registry.sql").read_text())
        print(f"[rollback] {REAL} v2 → v0")
    print(sorted(tables(conn, REAL)))


def cmd_drop(a):
    if not a.schema.endswith("_scratch"):
        sys.exit("[stop] drop 은 이름이 _scratch 로 끝나는 시험용 스키마에만 씁니다.")
    conn = connect(autocommit=True)
    conn.execute(f"DROP SCHEMA IF EXISTS {a.schema} CASCADE")
    print(f"[drop] {a.schema}")


# ------------------------------------------------------------------ load

def cmd_load(a):
    man = json.loads(a.manifest.read_text())
    run_dir = a.manifest.parent
    F = bf.read_pq(run_dir / "topic_features.parquet")
    csid = man["corpus_snapshot_id"]
    cdir = Path(man.get("corpus_stats_dir") or (TOPIC_PRIORITY_DIR / "corpus_stats")) / csid
    cjson = json.loads((cdir / "corpus_stats.json").read_text())
    A = pd.read_parquet(cdir / "anchor_df.parquet")
    conn = connect()
    require_v2(conn, a.schema)
    s = a.schema
    tcols = [c for c in F.columns if c not in CORPUS_COLS]
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(
            f"INSERT INTO {s}.feature_run (run_id, run_kind, feature_version, corpus_snapshot_id, source_snapshot_id, "
            f"manifest_sha256, content_sha256, n_rows) VALUES (%s, 'topic_features', %s, %s, %s, %s, %s, %s) "
            f"ON CONFLICT (run_id) DO NOTHING",
            (man["run_id"], man["feature_version"], csid, man["source_snapshot_id"],
             hashlib.sha256(a.manifest.read_bytes()).hexdigest(), man["content_sha256"]["topic_features"], len(F)))
        run_new = cur.rowcount
        cur.execute(
            f"INSERT INTO {s}.corpus_snapshot (corpus_snapshot_id, corpus_stats_version, n_works, n_topics, "
            f"n_anchor_keys, anchor_table_sha256) VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (csid, man.get("corpus_stats_version", "cs-v1"), cjson["n_works"], cjson["n_topics"],
             cjson["n_anchor_keys"], cjson["anchor_table_sha256"]))
        corpus_new = cur.rowcount
        if corpus_new:
            cur.executemany(
                f"INSERT INTO {s}.corpus_anchor_stats VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                [(csid, k, int(d), float(i)) for k, d, i in zip(A["anchor_key"], A["work_df"], A["idf"])])
        cur.execute(f"SELECT count(*) FROM {s}.feature_row")
        before = cur.fetchone()[0]
        cur.executemany(
            f"INSERT INTO {s}.feature_row ({', '.join(tcols)}, first_run_id) "
            f"VALUES ({', '.join(['%s'] * (len(tcols) + 1))}) "
            f"ON CONFLICT (topic_id, feature_version, input_hash) DO NOTHING",
            [[py(v) for v in rec] + [man["run_id"]] for rec in F[tcols].astype(object).itertuples(index=False, name=None)])
        cur.execute(f"SELECT count(*) FROM {s}.feature_row")
        inserted = cur.fetchone()[0] - before
        cur.execute(f"SELECT validation_status FROM {s}.feature_run WHERE run_id = %s", (man["run_id"],))
        run_status = cur.fetchone()[0]
        members = 0
        if run_status == "PENDING":   # 검증이 끝난 run 의 구성원은 트리거가 막는다. 다시 적재하면 건너뛴다
            cur.execute(f"SELECT count(*) FROM {s}.feature_run_member")
            mb = cur.fetchone()[0]
            cur.executemany(
                f"INSERT INTO {s}.feature_run_member VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                [(man["run_id"], int(t), v, h) for t, v, h in zip(F["topic_id"], F["feature_version"], F["input_hash"])])
            cur.execute(f"SELECT count(*) FROM {s}.feature_run_member")
            members = cur.fetchone()[0] - mb
        if a.set_current_corpus:
            cur.execute(f"INSERT INTO {s}.current_corpus (corpus_kind, corpus_snapshot_id) VALUES ('topics', %s) "
                        f"ON CONFLICT (corpus_kind) DO UPDATE SET corpus_snapshot_id = EXCLUDED.corpus_snapshot_id, "
                        f"set_at = now()", (csid,))
    out = {"schema": s, "run_id": man["run_id"], "run_registered": bool(run_new),
           "corpus_snapshot_new": bool(corpus_new), "feature_rows_inserted": inserted, "member_rows_inserted": members,
           "run_status_at_load": run_status,
           "rows_in_file": len(F)}
    print(json.dumps(out, ensure_ascii=False))
    return out


# ------------------------------------------------------------------ validate

def cmd_validate(a):
    conn = connect()
    require_v2(conn, a.schema)
    s = a.schema
    expected = {int(t["topic_id"]) for t in json.loads(a.expected_topics.read_text())}
    with conn.cursor() as cur:
        cur.execute(f"SELECT run_kind, n_rows, content_sha256, corpus_snapshot_id FROM {s}.feature_run WHERE run_id = %s",
                    (a.run_id,))
        row = cur.fetchone()
        if not row:
            sys.exit(f"[stop] run {a.run_id} 없음")
        kind, n_rows, content_sha, csid = row
        cur.execute(f"SELECT topic_id FROM {s}.feature_run_member WHERE run_id = %s", (a.run_id,))
        got = [r[0] for r in cur.fetchall()]
        null_sql = ", ".join(f"count(*) FILTER (WHERE {c} IS NULL)" for c in REQUIRED_COLS)
        cur.execute(f"SELECT {null_sql} FROM {s}.topic_features_by_run WHERE run_id = %s", (a.run_id,))
        nulls = {c: n for c, n in zip(REQUIRED_COLS, cur.fetchone()) if n}
        cur.execute(f"SELECT count(*) FILTER (WHERE n_anchors > 0 AND (anchor_df IS NULL OR "
                    f"cardinality(anchor_df) <> n_anchors)) FROM {s}.topic_features_by_run WHERE run_id = %s",
                    (a.run_id,))
        anchor_gap = cur.fetchone()[0]
    conn.rollback()
    checks = {
        "row_count_matches_file": len(got) == n_rows,
        "no_duplicate_topic_id": len(got) == len(set(got)),
        "topic_set_equals_expected": set(got) == expected,
        "required_columns_non_null": not nulls,
        "corpus_stats_cover_all_anchors": anchor_gap == 0,
    }
    report = {"checks": checks, "n_members": len(got), "n_expected": len(expected),
              "missing_vs_expected": len(expected - set(got)), "extra_vs_expected": len(set(got) - expected),
              "null_counts": nulls, "anchor_gap_topics": anchor_gap,
              "expected_topics": str(a.expected_topics),
              "expected_topics_sha256": hashlib.sha256(a.expected_topics.read_bytes()).hexdigest()}
    status = "PASS" if all(checks.values()) else "FAIL"
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(f"UPDATE {s}.feature_run SET validation_status = %s, validation_report = %s, validated_at = now() "
                    f"WHERE run_id = %s", (status, Jsonb(report), a.run_id))
    print(json.dumps({"run_id": a.run_id, "status": status, **report}, ensure_ascii=False))
    return status


# ------------------------------------------------------------------ activate / status

def cmd_activate(a):
    conn = connect()
    require_v2(conn, a.schema)
    try:
        with conn.transaction(), conn.cursor() as cur:
            cur.execute(f"SELECT {a.schema}.activate_run(%s, %s)", (a.kind, a.run_id))
            prev = cur.fetchone()[0]
        print(f"[activate] {a.kind}: {prev} → {a.run_id}")
        return True
    except psycopg.errors.RaiseException as e:
        print(f"[refused] {str(e).splitlines()[0]}")
        return False


def cmd_status(a):
    conn = connect()
    with conn.cursor() as cur:
        cur.execute(f"SELECT run_id, run_kind, corpus_snapshot_id, validation_status, is_active, is_stale "
                    f"FROM {a.schema}.feature_run_status ORDER BY created_at")
        for r in cur.fetchall():
            print(r)
        cur.execute(f"SELECT policy_kind, policy_version, run_id, activated_at FROM {a.schema}.active_policy")
        print("active:", cur.fetchall())


def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init"); p.add_argument("--schema", required=True)
    p = sub.add_parser("migrate"); g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--apply"); g.add_argument("--rollback")
    p = sub.add_parser("drop"); p.add_argument("--schema", required=True)
    p = sub.add_parser("load"); p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--schema", default=REAL); p.add_argument("--set-current-corpus", action="store_true")
    p = sub.add_parser("validate"); p.add_argument("--run-id", required=True); p.add_argument("--schema", default=REAL)
    p.add_argument("--expected-topics", type=Path, default=bf.DEFAULTS["topics"])
    p = sub.add_parser("activate"); p.add_argument("--run-id", required=True); p.add_argument("--schema", default=REAL)
    p.add_argument("--kind", default="topic_features")
    p = sub.add_parser("status"); p.add_argument("--schema", default=REAL)
    a = ap.parse_args(argv)
    return {"init": cmd_init, "migrate": cmd_migrate, "drop": cmd_drop, "load": cmd_load,
            "validate": cmd_validate, "activate": cmd_activate, "status": cmd_status}[a.cmd](a)


if __name__ == "__main__":
    main()
