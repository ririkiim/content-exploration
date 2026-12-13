"""Publish book topic v2 results as extraction releases.

Each work gets a new content_input, extraction_job and SUCCESS extraction_run (one
pipeline_config per v2 run), its validated v2 topics as topic_candidate rows with
their direct evidence, and a content_release that replaces the current one. The
previous release is retired, not deleted (is_current = false, retired_at = now()).
Setting candidates (era) of the previous current run are copied to the new run, so
the work keeps its era links.

This is the path the extraction worker uses, so the incremental pipeline picks the
releases up through export_extraction / sync_extraction like any other extraction.

Usage:
  python -m build_relations.enrichment_book_v2.publish \
      --topics new_topics.json --runs-root book_topic_v2/runs \
      --dsn-env LOCAL_DSN_ENV --expected-db content_exploration --prepare prepared.json
  python -m build_relations.enrichment_book_v2.publish \
      --topics prepared.json --runs-root book_topic_v2/runs \
      --dsn-env TARGET_DSN_ENV --expected-db <db> [--commit] [--report out.json]
The prepare step maps keywords with the local dictionary (the remote database may
not carry dictionary_v2).
Without --commit the transaction is rolled back after all checks (dry run).

Rollback (per publish batch, by release_version):
  python -m build_relations.enrichment_book_v2.publish --rollback \
      --release-version <version> --dsn-env TARGET_DSN_ENV [--commit]
  restores the releases retired by this batch as current and retires the batch.
"""

import argparse
import hashlib
import json
import os
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

INPUT_SCHEMA = "book-topic-v2-input"
PIPELINE_VERSION = "book-topic-v2"
REQUIRE_CONFIGS = False


def sha(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text()) if Path(path).exists() else None


def user_payload(request):
    user = [m for m in request["messages"] if m["role"] == "user"][0]["content"]
    return json.loads(user[user.index("{"):])


def connect(env):
    dsn = os.environ.get(env)
    if not dsn:
        raise SystemExit(f"environment variable {env} is not set")
    return psycopg.connect(dsn, row_factory=dict_row)


def config_body(run_name, request):
    system = [m for m in request["messages"] if m["role"] == "system"][0]["content"]
    params = {"source_run": run_name}
    return params, {
        "pipeline_version": PIPELINE_VERSION,
        "prompt_version": run_name,
        "output_schema_version": "book-topic-v4",
        "provider": "openai-oauth",
        "model_name": request["model"],
        "system_prompt": system,
        "user_prompt_template": "book-input-v4 JSON",
        "parameters": params,
    }


def config_sql(topics, runs_root):
    """INSERT statements for the configs, for a role allowed to write pipeline_config."""
    from psycopg import sql
    lit = lambda v: sql.Literal(v).as_string()
    out = ["BEGIN;"]
    bodies = {}
    for run_name, cid in sorted({(t["v2_source"]["run"], int(t["content_id"])) for t in topics}):
        request = read_json(Path(runs_root) / run_name / str(cid) / "request.json")
        if request is None:  # inherited works use the run's first request
            some = next(p for p in sorted((Path(runs_root) / run_name).iterdir())
                        if (p / "request.json").exists())
            request = read_json(some / "request.json")
        params, body = config_body(run_name, request)
        bodies[sha(body)] = (params, body)
    for digest, (params, body) in sorted(bodies.items()):
        out.append(
            "INSERT INTO enrichment.pipeline_config (pipeline_version, prompt_version, "
            "output_schema_version, provider, model_name, system_prompt, user_prompt_template, "
            "parameters, config_hash) VALUES (" + ", ".join([
                lit(body["pipeline_version"]), lit(body["prompt_version"]),
                lit(body["output_schema_version"]), lit(body["provider"]), lit(body["model_name"]),
                lit(body["system_prompt"]), lit(body["user_prompt_template"]),
                lit(json.dumps(params, ensure_ascii=False)) + "::jsonb", lit(digest),
            ]) + ") ON CONFLICT (config_hash) DO NOTHING;")
    out += ["COMMIT;", ""]
    return "\n".join(out)


def get_config(cur, run_name, request, cache):
    if run_name in cache:
        return cache[run_name]
    params, body = config_body(run_name, request)
    digest = sha(body)
    cur.execute("SELECT config_id FROM enrichment.pipeline_config WHERE config_hash = %s", (digest,))
    row = cur.fetchone()
    if not row and REQUIRE_CONFIGS:
        raise SystemExit(f"pipeline_config missing for {run_name}: apply --config-sql output first")
    if not row:
        cur.execute("""
            INSERT INTO enrichment.pipeline_config (
                pipeline_version, prompt_version, output_schema_version, provider,
                model_name, system_prompt, user_prompt_template, parameters, config_hash)
            VALUES (%(pipeline_version)s, %(prompt_version)s, %(output_schema_version)s,
                    %(provider)s, %(model_name)s, %(system_prompt)s,
                    %(user_prompt_template)s, %(parameters)s, %(config_hash)s)
            RETURNING config_id
        """, {**body, "parameters": Jsonb(params), "config_hash": digest})
        row = cur.fetchone()
    cache[run_name] = row["config_id"]
    return row["config_id"]


def publish_work(cur, content_id, topics, runs_root, release_version, configs, now):
    run_name = topics[0]["v2_source"]["run"]
    work_dir = Path(runs_root) / run_name / str(content_id)
    request = read_json(work_dir / "request.json")
    response = read_json(work_dir / "response.json")
    inherited = request is None
    if inherited:
        # Group sibling: inherits the representative's topics; use the run's
        # config from any other work of the same run.
        some = next(p for p in sorted((Path(runs_root) / run_name).iterdir())
                    if (p / "request.json").exists())
        config_request = read_json(some / "request.json")
        payload = {"inherited_topics": True, "source_run": run_name, "content_id": content_id}
    else:
        config_request = request
        payload = user_payload(request)
    config_id = get_config(cur, run_name, config_request, configs)

    cur.execute("SELECT content_id FROM enrichment.lock_content(%s)", (content_id,))
    if cur.fetchone() is None:
        raise ValueError(f"unknown content {content_id}")

    chars = topics[0].get("file_release_input") or {}
    input_hash = sha(payload)
    cur.execute("""
        INSERT INTO enrichment.content_input (
            content_id, input_schema_version, input_hash, input_payload, source_snapshot,
            audit_payload, description_chars, wiki_chars, toc_chars)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (content_id, input_schema_version, input_hash) DO NOTHING
    """, (content_id, INPUT_SCHEMA, input_hash, Jsonb(payload),
          Jsonb({"source_run": run_name, "inherited": inherited}),
          Jsonb(read_json(work_dir / "input_audit.json") or {}),
          int(chars.get("description_chars") or 0), int(chars.get("wiki_chars") or 0),
          int(chars.get("toc_chars") or 0)))
    cur.execute("""
        SELECT input_id FROM enrichment.content_input
        WHERE content_id = %s AND input_schema_version = %s AND input_hash = %s
    """, (content_id, INPUT_SCHEMA, input_hash))
    input_id = cur.fetchone()["input_id"]

    cur.execute("""
        INSERT INTO enrichment.extraction_job (input_id, config_id, status, attempt_count, max_attempts)
        VALUES (%s, %s, 'SUCCESS', 1, 1)
        ON CONFLICT (input_id, config_id) DO NOTHING
        RETURNING job_id
    """, (input_id, config_id))
    row = cur.fetchone()
    if row is None:
        raise RuntimeError(f"job already exists for content {content_id}: already published?")
    job_id = row["job_id"]

    parsed = response if isinstance(response, dict) else {"content_id": content_id, "topics": [], "inherited": True}
    raw_path = None
    if not inherited:
        attempts = sorted(work_dir.glob("attempt_*/response_raw.txt"))
        raw_path = attempts[-1] if attempts else None
    raw = raw_path.read_text() if raw_path else json.dumps(parsed, ensure_ascii=False)
    cur.execute("""
        INSERT INTO enrichment.extraction_run (
            job_id, attempt_no, status, response_model, request_payload, raw_response,
            parsed_response, elapsed_seconds, started_at, completed_at)
        VALUES (%s, 1, 'SUCCESS', %s, %s, %s, %s, 0, %s, %s)
        RETURNING run_id
    """, (job_id, config_request["model"], Jsonb(request) if request else None, raw,
          Jsonb(parsed), now, now))
    run_id = cur.fetchone()["run_id"]

    n_topics = 0
    evidence_rows = []
    for index, t in enumerate(sorted(topics, key=lambda x: int(x["topic_id"]))):
        raw_topic = {
            "book_topic_v2": True,
            "v2_topic_id": int(t["topic_id"]),
            "v2_source": t["v2_source"],
            "facet": t.get("facet"),
            "salience": t.get("salience"),
            "concept_support": t.get("concept_support") or [],
            "source_keyword_indexes": [k["keyword_index"] for k in t.get("source_keywords") or []],
        }
        anchors = [{
            "original_name": a.get("original_name") or a.get("normalized_name"),
            "normalized_name": a.get("normalized_name") or a.get("original_name"),
            "mapping_status": "PENDING",
            "relation_status": "PROPOSED",
        } for a in t.get("anchor_concepts") or []]
        cur.execute("""
            INSERT INTO enrichment.topic_candidate (
                run_id, run_status, topic_index, original_name, normalized_name, topic_type,
                context_text, source_keywords, anchor_concepts, evidence_level, confidence,
                validation_status, semantic_review_status, review_flags, exclusion_reasons, raw_topic)
            VALUES (%s, 'SUCCESS', %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    'PASSED', %s, '[]', '[]', %s)
            RETURNING topic_id
        """, (run_id, index, t["original_name"], t["normalized_name"], t["topic_type"],
              t.get("context_text"), Jsonb(t["_source_keywords_v1"]), Jsonb(anchors),
              t.get("evidence_level"), t.get("confidence"),
              t.get("semantic_review_status") or "NOT_REVIEWED", Jsonb(raw_topic)))
        topic_id = cur.fetchone()["topic_id"]
        n_topics += 1
        for e in t.get("file_evidence") or []:
            if not e.get("quote_valid") or not (e.get("quote") or "").strip():
                continue
            evidence_rows.append((topic_id, f"book-topic-v2:{e['source_type']}:{e.get('evidence_id', 0)}",
                                  e["source_type"], e.get("role") or "direct", e["quote"],
                                  bool(e.get("exact_quote")), bool(e.get("quote_valid"))))

    if evidence_rows:
        cur.executemany("""
            INSERT INTO enrichment.candidate_evidence (
                topic_id, source_id, source_type, source_role, evidence_quote,
                exact_quote, quote_valid, validation_flags)
            VALUES (%s, %s, %s, %s, %s, %s, %s, '[]')
        """, evidence_rows)
    n_evidence = len(evidence_rows)

    cur.execute("""
        SELECT release_id, run_id FROM enrichment.content_release
        WHERE content_id = %s AND is_current FOR UPDATE
    """, (content_id,))
    current = cur.fetchone()
    n_settings = 0
    if current:
        cur.execute("""
            INSERT INTO enrichment.setting_candidate (
                run_id, run_status, setting_index, original_label, normalized_label, role,
                evidence_source, evidence_quote, source_url, revision_id, label_in_quote,
                quote_valid, quote_start, quote_end, validation_status, semantic_review_status,
                review_flags, exclusion_reasons, raw_setting, era_code, mapping_status,
                mapping_note, mapped_at)
            SELECT %s, 'SUCCESS', setting_index, original_label, normalized_label, role,
                evidence_source, evidence_quote, source_url, revision_id, label_in_quote,
                quote_valid, quote_start, quote_end, validation_status, semantic_review_status,
                review_flags, exclusion_reasons,
                raw_setting || jsonb_build_object('copied_from_run', run_id),
                era_code, mapping_status, mapping_note, mapped_at
            FROM enrichment.setting_candidate WHERE run_id = %s
        """, (run_id, current["run_id"]))
        n_settings = cur.rowcount
        cur.execute("""
            UPDATE enrichment.content_release SET is_current = false, retired_at = %s
            WHERE release_id = %s
        """, (now, current["release_id"]))
    cur.execute("""
        INSERT INTO enrichment.content_release (
            content_id, input_id, job_id, run_id, release_version, published_at)
        VALUES (%s, %s, %s, %s, %s, %s)
        RETURNING release_id
    """, (content_id, input_id, job_id, run_id, release_version, now))
    return {
        "release_id": cur.fetchone()["release_id"],
        "replaced_release_id": current["release_id"] if current else None,
        "topics": n_topics, "evidence": n_evidence, "settings_copied": n_settings,
        "inherited": inherited,
    }


def bulk_publish(cur, works, runs_root, release_version, configs, now):
    """Set-based publish: a few statements in total instead of ~20 per work.

    The rows are staged with COPY into temporary tables and moved with
    INSERT ... SELECT, so the cost does not grow with network round trips.
    """
    w_rows, t_rows, e_rows = [], [], []
    for content_id, topics in sorted(works.items()):
        run_name = topics[0]["v2_source"]["run"]
        work_dir = Path(runs_root) / run_name / str(content_id)
        request = read_json(work_dir / "request.json")
        response = read_json(work_dir / "response.json")
        inherited = request is None
        if inherited:
            some = next(p for p in sorted((Path(runs_root) / run_name).iterdir())
                        if (p / "request.json").exists())
            config_request = read_json(some / "request.json")
            payload = {"inherited_topics": True, "source_run": run_name, "content_id": content_id}
        else:
            config_request = request
            payload = user_payload(request)
        config_id = get_config(cur, run_name, config_request, configs)
        chars = topics[0].get("file_release_input") or {}
        parsed = response if isinstance(response, dict) else {"content_id": content_id, "topics": [], "inherited": True}
        raw_path = None
        if not inherited:
            attempts = sorted(work_dir.glob("attempt_*/response_raw.txt"))
            raw_path = attempts[-1] if attempts else None
        raw = raw_path.read_text() if raw_path else json.dumps(parsed, ensure_ascii=False)
        w_rows.append((
            content_id, sha(payload), json.dumps(payload, ensure_ascii=False),
            json.dumps({"source_run": run_name, "inherited": inherited}),
            json.dumps(read_json(work_dir / "input_audit.json") or {}, ensure_ascii=False),
            int(chars.get("description_chars") or 0), int(chars.get("wiki_chars") or 0),
            int(chars.get("toc_chars") or 0), config_id, config_request["model"],
            json.dumps(request, ensure_ascii=False) if request else None, raw,
            json.dumps(parsed, ensure_ascii=False), inherited,
        ))
        for index, t in enumerate(sorted(topics, key=lambda x: int(x["topic_id"]))):
            raw_topic = {
                "book_topic_v2": True,
                "v2_topic_id": int(t["topic_id"]),
                "v2_source": t["v2_source"],
                "facet": t.get("facet"),
                "salience": t.get("salience"),
                "concept_support": t.get("concept_support") or [],
                "source_keyword_indexes": [k["keyword_index"] for k in t.get("source_keywords") or []],
            }
            anchors = [{
                "original_name": a.get("original_name") or a.get("normalized_name"),
                "normalized_name": a.get("normalized_name") or a.get("original_name"),
                "mapping_status": "PENDING",
                "relation_status": "PROPOSED",
            } for a in t.get("anchor_concepts") or []]
            t_rows.append((
                content_id, index, t["original_name"], t["normalized_name"], t["topic_type"],
                t.get("context_text"), json.dumps(t["_source_keywords_v1"], ensure_ascii=False),
                json.dumps(anchors, ensure_ascii=False), t.get("evidence_level"), t.get("confidence"),
                t.get("semantic_review_status") or "NOT_REVIEWED",
                json.dumps(raw_topic, ensure_ascii=False),
            ))
            for e in t.get("file_evidence") or []:
                if not e.get("quote_valid") or not (e.get("quote") or "").strip():
                    continue
                e_rows.append((
                    content_id, index, f"book-topic-v2:{e['source_type']}:{e.get('evidence_id', 0)}",
                    e["source_type"], e.get("role") or "direct", e["quote"],
                    bool(e.get("exact_quote")), bool(e.get("quote_valid")),
                ))

    cur.execute("""
        CREATE TEMP TABLE pw (
            content_id bigint PRIMARY KEY, input_hash text, input_payload jsonb,
            source_snapshot jsonb, audit_payload jsonb, description_chars int, wiki_chars int,
            toc_chars int, config_id bigint, model text, request jsonb, raw text,
            parsed jsonb, inherited boolean) ON COMMIT DROP;
        CREATE TEMP TABLE pt (
            content_id bigint, topic_index int, original_name text, normalized_name text,
            topic_type text, context_text text, source_keywords jsonb, anchor_concepts jsonb,
            evidence_level text, confidence text, semantic_review_status text, raw_topic jsonb,
            PRIMARY KEY (content_id, topic_index)) ON COMMIT DROP;
        CREATE TEMP TABLE pe (
            content_id bigint, topic_index int, source_id text, source_type text,
            source_role text, evidence_quote text, exact_quote boolean, quote_valid boolean) ON COMMIT DROP;
    """)
    for table, rows in (("pw", w_rows), ("pt", t_rows), ("pe", e_rows)):
        with cur.copy(f"COPY {table} FROM STDIN") as copy:
            for r in rows:
                copy.write_row(r)

    cur.execute("SELECT count(*) AS n FROM pw, LATERAL enrichment.lock_content(pw.content_id) l")
    cur.execute("""
        INSERT INTO enrichment.content_input (
            content_id, input_schema_version, input_hash, input_payload, source_snapshot,
            audit_payload, description_chars, wiki_chars, toc_chars)
        SELECT content_id, %s, input_hash, input_payload, source_snapshot, audit_payload,
               description_chars, wiki_chars, toc_chars
        FROM pw
        ON CONFLICT (content_id, input_schema_version, input_hash) DO NOTHING
    """, (INPUT_SCHEMA,))
    cur.execute("""
        CREATE TEMP TABLE pm ON COMMIT DROP AS
        SELECT pw.content_id, i.input_id, pw.config_id,
               NULL::bigint AS job_id, NULL::bigint AS run_id,
               NULL::bigint AS old_release_id, NULL::bigint AS old_run_id,
               NULL::bigint AS release_id
        FROM pw JOIN enrichment.content_input i
          ON i.content_id = pw.content_id AND i.input_schema_version = %s
         AND i.input_hash = pw.input_hash
    """, (INPUT_SCHEMA,))
    cur.execute("""
        WITH ins AS (
            INSERT INTO enrichment.extraction_job (input_id, config_id, status, attempt_count, max_attempts)
            SELECT input_id, config_id, 'SUCCESS', 1, 1 FROM pm
            ON CONFLICT (input_id, config_id) DO NOTHING
            RETURNING job_id, input_id)
        UPDATE pm SET job_id = ins.job_id FROM ins WHERE ins.input_id = pm.input_id
    """)
    cur.execute("SELECT count(*) AS n FROM pm WHERE job_id IS NULL")
    if cur.fetchone()["n"]:
        raise RuntimeError("extraction_job already exists for some works: already published?")
    cur.execute("""
        WITH ins AS (
            INSERT INTO enrichment.extraction_run (
                job_id, attempt_no, status, response_model, request_payload, raw_response,
                parsed_response, elapsed_seconds, started_at, completed_at)
            SELECT pm.job_id, 1, 'SUCCESS', pw.model, pw.request, pw.raw, pw.parsed, 0, %s, %s
            FROM pm JOIN pw USING (content_id)
            RETURNING run_id, job_id)
        UPDATE pm SET run_id = ins.run_id FROM ins WHERE ins.job_id = pm.job_id
    """, (now, now))
    cur.execute("""
        CREATE TEMP TABLE ptm ON COMMIT DROP AS SELECT NULL::bigint AS topic_id,
            NULL::bigint AS run_id, NULL::int AS topic_index LIMIT 0
    """)
    cur.execute("""
        WITH ins AS (
            INSERT INTO enrichment.topic_candidate (
                run_id, run_status, topic_index, original_name, normalized_name, topic_type,
                context_text, source_keywords, anchor_concepts, evidence_level, confidence,
                validation_status, semantic_review_status, review_flags, exclusion_reasons, raw_topic)
            SELECT pm.run_id, 'SUCCESS', pt.topic_index, pt.original_name, pt.normalized_name,
                   pt.topic_type, pt.context_text, pt.source_keywords, pt.anchor_concepts,
                   pt.evidence_level, pt.confidence, 'PASSED', pt.semantic_review_status,
                   '[]', '[]', pt.raw_topic
            FROM pt JOIN pm USING (content_id)
            RETURNING topic_id, run_id, topic_index)
        INSERT INTO ptm SELECT topic_id, run_id, topic_index FROM ins
    """)
    cur.execute("""
        INSERT INTO enrichment.candidate_evidence (
            topic_id, source_id, source_type, source_role, evidence_quote,
            exact_quote, quote_valid, validation_flags)
        SELECT ptm.topic_id, pe.source_id, pe.source_type, pe.source_role, pe.evidence_quote,
               pe.exact_quote, pe.quote_valid, '[]'
        FROM pe JOIN pm USING (content_id)
        JOIN ptm ON ptm.run_id = pm.run_id AND ptm.topic_index = pe.topic_index
    """)
    cur.execute("""
        UPDATE pm SET old_release_id = r.release_id, old_run_id = r.run_id
        FROM enrichment.content_release r
        WHERE r.content_id = pm.content_id AND r.is_current
    """)
    cur.execute("""
        INSERT INTO enrichment.setting_candidate (
            run_id, run_status, setting_index, original_label, normalized_label, role,
            evidence_source, evidence_quote, source_url, revision_id, label_in_quote,
            quote_valid, quote_start, quote_end, validation_status, semantic_review_status,
            review_flags, exclusion_reasons, raw_setting, era_code, mapping_status,
            mapping_note, mapped_at)
        SELECT pm.run_id, 'SUCCESS', s.setting_index, s.original_label, s.normalized_label, s.role,
            s.evidence_source, s.evidence_quote, s.source_url, s.revision_id, s.label_in_quote,
            s.quote_valid, s.quote_start, s.quote_end, s.validation_status, s.semantic_review_status,
            s.review_flags, s.exclusion_reasons,
            s.raw_setting || jsonb_build_object('copied_from_run', s.run_id),
            s.era_code, s.mapping_status, s.mapping_note, s.mapped_at
        FROM pm JOIN enrichment.setting_candidate s ON s.run_id = pm.old_run_id
    """)
    settings = cur.rowcount
    cur.execute("""
        UPDATE enrichment.content_release r SET is_current = false, retired_at = %s
        FROM pm WHERE r.release_id = pm.old_release_id
    """, (now,))
    cur.execute("""
        WITH ins AS (
            INSERT INTO enrichment.content_release (
                content_id, input_id, job_id, run_id, release_version, published_at)
            SELECT content_id, input_id, job_id, run_id, %s, %s FROM pm
            RETURNING release_id, content_id)
        UPDATE pm SET release_id = ins.release_id FROM ins WHERE ins.content_id = pm.content_id
    """, (release_version, now))
    cur.execute("""
        SELECT pm.content_id, pm.release_id, pm.old_release_id, pw.inherited,
               (SELECT count(*) FROM ptm WHERE ptm.run_id = pm.run_id) AS topics,
               (SELECT count(*) FROM enrichment.candidate_evidence e JOIN ptm USING (topic_id)
                 WHERE ptm.run_id = pm.run_id) AS evidence
        FROM pm JOIN pw USING (content_id)
    """)
    results = {r["content_id"]: {
        "release_id": r["release_id"], "replaced_release_id": r["old_release_id"],
        "topics": r["topics"], "evidence": r["evidence"], "settings_copied": 0,
        "inherited": r["inherited"]} for r in cur.fetchall()}
    if results:
        next(iter(results.values()))["settings_copied"] = settings
    assert len(results) == len(works), (len(results), len(works))
    assert sum(r["topics"] for r in results.values()) == len(t_rows)
    assert sum(r["evidence"] for r in results.values()) == len(e_rows)
    return results


def keyword_mapping(cur, topics, runs_root):
    """Map v2 keyword indexes to the released source_keywords format."""
    import re
    import unicodedata

    def norm(s):
        return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", s or "").casefold()).strip()

    by_text, concepts = defaultdict(set), defaultdict(set)
    cur.execute("""
        SELECT t.term_id, t.normalized_term, tc.concept_id
        FROM dictionary_v2.term t JOIN dictionary_v2.term_concept tc ON tc.term_id = t.term_id
        WHERE tc.mapping_method = 'SEED_1TO1' AND tc.mapping_status = 'PROVISIONAL'
    """)
    for r in cur.fetchall():
        by_text[norm(r["normalized_term"])].add(r["term_id"])
        concepts[r["term_id"]].add(r["concept_id"])
    cache, hit, total = {}, 0, 0
    for t in topics:
        key = (t["v2_source"]["run"], int(t["content_id"]))
        if key not in cache:
            request = read_json(Path(runs_root) / key[0] / str(key[1]) / "request.json")
            cache[key] = {int(k["id"]): k["keyword"] for k in user_payload(request).get("source_keywords", [])} if request else {}
        out = []
        for k in t.get("source_keywords") or []:
            total += 1
            text = cache[key].get(int(k["keyword_index"]))
            terms = sorted(by_text.get(norm(text), ())) if text else []
            hit += bool(terms)
            out += [{
                "label": text, "term_id": term, "keyword_id": int(k["keyword_index"]),
                "sources": ["book_topic_v2"], "mapping_status": "SNAPSHOT",
                "concept_ids_at_extraction": sorted(concepts[term]),
            } for term in terms]
        t["_source_keywords_v1"] = out
    return {"keywords": total, "keywords_mapped": hit}


def rollback(cur, version, now):
    cur.execute("""
        SELECT r.release_id, r.content_id FROM enrichment.content_release r
        WHERE r.release_version = %s AND r.is_current
    """, (version,))
    batch = cur.fetchall()
    restored = 0
    for r in batch:
        cur.execute("SELECT content_id FROM enrichment.lock_content(%s)", (r["content_id"],))
        cur.execute("""
            UPDATE enrichment.content_release SET is_current = false, retired_at = %s
            WHERE release_id = %s
        """, (now, r["release_id"]))
        cur.execute("""
            SELECT release_id FROM enrichment.content_release
            WHERE content_id = %s AND release_id <> %s AND release_version <> %s
            ORDER BY retired_at DESC NULLS LAST, release_id DESC LIMIT 1
        """, (r["content_id"], r["release_id"], version))
        prev = cur.fetchone()
        if prev:
            cur.execute("""
                UPDATE enrichment.content_release SET is_current = true, retired_at = NULL
                WHERE release_id = %s
            """, (prev["release_id"],))
            restored += 1
    return {"retired": len(batch), "restored_previous": restored}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--topics", type=Path)
    parser.add_argument("--runs-root", type=Path)
    parser.add_argument("--release-version", default="book-topic-v2")
    parser.add_argument("--dsn-env", required=True)
    parser.add_argument("--expected-db", required=True)
    parser.add_argument("--rollback", action="store_true")
    parser.add_argument("--commit", action="store_true")
    parser.add_argument("--report", type=Path)
    parser.add_argument("--require-configs", action="store_true",
                        help="fail instead of inserting pipeline_config (role without that privilege)")
    parser.add_argument("--config-sql", type=Path,
                        help="write pipeline_config INSERT SQL for the runs in --topics and exit")
    parser.add_argument("--backup", type=Path,
                        help="write the target works' content_release rows here before publishing")
    parser.add_argument("--prepare", type=Path,
                        help="map keywords with this database's dictionary, write the topics here, no writes")
    args = parser.parse_args()

    global REQUIRE_CONFIGS
    REQUIRE_CONFIGS = args.require_configs
    if args.config_sql:
        args.config_sql.write_text(config_sql(json.loads(args.topics.read_text()), args.runs_root))
        print("config SQL:", args.config_sql)
        return

    now = datetime.now(timezone.utc)
    with connect(args.dsn_env) as conn, conn.cursor() as cur:
        cur.execute("SELECT current_database() AS db")
        db = cur.fetchone()["db"]
        if db != args.expected_db:
            raise SystemExit(f"connected to {db}, expected {args.expected_db}")
        cur.execute("SET LOCAL lock_timeout = '5s'")
        cur.execute("SELECT pg_advisory_xact_lock(hashtextextended('enrichment.book_topic_v2.publish', 0))")

        if args.rollback:
            report = {"rollback": rollback(cur, args.release_version, now)}
        else:
            topics = json.loads(args.topics.read_text())
            cur.execute("SELECT count(*) AS n FROM enrichment.content_release WHERE release_version = %s",
                        (args.release_version,))
            if cur.fetchone()["n"]:
                raise SystemExit(f"release_version {args.release_version} already published")
            if args.prepare:
                mapping = keyword_mapping(cur, topics, args.runs_root)
                args.prepare.write_text(json.dumps(topics, ensure_ascii=False))
                conn.rollback()
                print(json.dumps({"prepared": str(args.prepare), **mapping}, indent=2))
                return
            if not all("_source_keywords_v1" in t for t in topics):
                raise SystemExit("topics are not prepared: run with --prepare first")
            mapping = {"keywords_mapped": sum(len(t["_source_keywords_v1"]) > 0 for t in topics)}
            works = defaultdict(list)
            for t in topics:
                works[int(t["content_id"])].append(t)
            # Non-representative editions are not enrichment targets; they keep
            # their current release and are excluded downstream anyway.
            cur.execute("""
                SELECT x AS content_id FROM unnest(%s::bigint[]) x
                WHERE NOT content_policy_v1.is_eligible(x, 'enrichment')
            """, (sorted(works),))
            skipped = sorted(r["content_id"] for r in cur.fetchall())
            for cid in skipped:
                works.pop(cid)
            if args.backup:
                # Rows this publish changes: the current releases of the target works.
                cur.execute("""
                    SELECT to_jsonb(r) AS row FROM enrichment.content_release r
                    WHERE r.content_id = ANY(%s) ORDER BY release_id
                """, (sorted(works),))
                args.backup.write_text("".join(
                    json.dumps(r["row"], ensure_ascii=False, default=str) + "\n" for r in cur.fetchall()))
            configs, results = {}, {}
            results = bulk_publish(cur, works, args.runs_root, args.release_version, configs, now)

            # Same rule as enrichment.active_topics, on base tables (the worker
            # login may not read the view).
            cur.execute("""
                SELECT count(*) AS topics, count(DISTINCT cr.content_id) AS works
                FROM enrichment.content_release cr
                JOIN enrichment.extraction_run r ON r.run_id = cr.run_id AND r.status = 'SUCCESS'
                JOIN enrichment.topic_candidate t ON t.run_id = r.run_id
                WHERE cr.release_version = %s AND cr.is_current
                  AND t.validation_status = 'PASSED'
                  AND t.semantic_review_status <> ALL (ARRAY['HELD', 'REJECTED'])
                  AND EXISTS (
                      SELECT 1 FROM enrichment.candidate_evidence e
                      WHERE e.topic_id = t.topic_id AND e.source_role = 'direct'
                        AND e.exact_quote AND e.quote_valid)
            """, (args.release_version,))
            active = cur.fetchone()
            report = {
                "release_version": args.release_version,
                "works": len(works),
                "skipped_not_eligible": len(skipped),
                "replaced": sum(r["replaced_release_id"] is not None for r in results.values()),
                "new_works": sum(r["replaced_release_id"] is None for r in results.values()),
                "inherited_works": sum(r["inherited"] for r in results.values()),
                "topics": sum(r["topics"] for r in results.values()),
                "evidence": sum(r["evidence"] for r in results.values()),
                "settings_copied": sum(r["settings_copied"] for r in results.values()),
                "active_topics": active["topics"],
                "active_works": active["works"],
                "configs": configs,
                **mapping,
            }
            expected = sum(len(ts) for ts in works.values())
            if active["topics"] != expected:
                raise RuntimeError(f"active topic mismatch: {active['topics']} != {expected}")
            if args.report:
                args.report.write_text(json.dumps(
                    {"report": report, "works": {str(k): v for k, v in results.items()}},
                    ensure_ascii=False, indent=1))
        report["database"] = db
        report["committed"] = args.commit
        if args.commit:
            conn.commit()
        else:
            conn.rollback()
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
