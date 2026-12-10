from build_relations.enrichment_v2.pipeline.incremental.sync_extraction import connect_local
import re
import argparse
import hashlib
import importlib
import json

from collections import Counter
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


BASE = Path(
    "build_relations/enrichment_v2/embedding/incremental"
)

VERSION = "b03-cumulative-incremental-v2"

loader = importlib.import_module(
    "build_relations.enrichment_v2.embedding.07_load_link_candidates"
)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_jsonl(path):
    return [
        json.loads(line)
        for line in path.read_text().splitlines()
        if line.strip()
    ]


def show(label, value):
    print(label, json.dumps(
        value, ensure_ascii=False, default=str
    ))


def one(conn, sql, params=None):
    return conn.execute(sql, params).fetchone()


def stage(conn, topics, rows):
    conn.execute("""
        CREATE TEMP TABLE b03_topics (
            topic_id bigint PRIMARY KEY,
            content_id bigint NOT NULL,
            payload jsonb NOT NULL
        ) ON COMMIT DROP
    """)

    conn.execute("""
        CREATE TEMP TABLE b03_input (
            topic_id bigint,
            concept_id text,
            content_id bigint,
            incremental_status text,
            payload jsonb,
            PRIMARY KEY(topic_id, concept_id)
        ) ON COMMIT DROP
    """)

    with conn.cursor() as cur:
        with cur.copy("COPY b03_topics FROM STDIN") as cp:
            for r in topics:
                cp.write_row((
                    r["topic_id"],
                    r["content_id"],
                    Jsonb(r),
                ))

        with cur.copy("COPY b03_input FROM STDIN") as cp:
            for r in rows:
                cp.write_row((
                    r["topic_id"],
                    r["concept_id"],
                    r["content_id"],
                    r["incremental_status"],
                    Jsonb(r),
                ))

    conn.execute("""
        CREATE TEMP TABLE b03_concepts ON COMMIT DROP AS
        WITH access AS (
            SELECT
                concept_id,
                array_agg(DISTINCT action::text) AS actions
            FROM dictionary_quality_v1.active_access_policy
            GROUP BY concept_id
        )
        SELECT
            n.native_id::text AS concept_id,
            COALESCE(
                m.canonical_concept_id,
                n.native_id::text
            ) AS canonical_id,
            n.display_label AS label,
            n.properties->>'search_role' AS role,
            COALESCE(a.actions, ARRAY[]::text[]) AS actions
        FROM serving_v2.node n
        LEFT JOIN dictionary_quality_v1.identity_mapping m
            ON m.concept_id = n.native_id::text
            AND m.release_id = %s
        LEFT JOIN access a
            ON a.concept_id = n.native_id::text
        WHERE n.node_type::text = 'CONCEPT'
    """, (RELEASE,))

    conn.execute("""
        CREATE UNIQUE INDEX ON b03_concepts(concept_id)
    """)

    conn.execute("""
        CREATE TEMP TABLE b03_old ON COMMIT DROP AS
        SELECT
            d.*,
            c.topic_id,
            c.concept_id,
            COALESCE(
                m.canonical_concept_id,
                c.concept_id
            ) AS canonical_id
        FROM enrichment.concept_link_decision d
        JOIN enrichment.topic_concept_candidate c
            ON c.candidate_id = d.candidate_id
        LEFT JOIN dictionary_quality_v1.identity_mapping m
            ON m.concept_id = c.concept_id
            AND m.release_id = %s
        WHERE d.policy_id = %s

    """, (RELEASE, PARENT_POLICY))

    conn.execute("ANALYZE b03_input")
    conn.execute("ANALYZE b03_topics")
    conn.execute("ANALYZE b03_concepts")
    conn.execute("ANALYZE b03_old")


def preflight(conn):
    print("\n=== B03 적재 전 검증 ===")

    dictionary = one(conn, """
        SELECT
            count(*) AS total,
            count(*) FILTER (
                WHERE role = 'TOPIC'
            ) AS searchable
        FROM b03_concepts
        WHERE concept_id = canonical_id
    """)

    show("대표 개념 사전:", dictionary)

    require(
        dictionary["total"] == SOURCE["dictionary_concepts"],
        "대표 개념 사전 규모 불일치"
    )

    old_counts = {
        r["status"]: r["n"]
        for r in conn.execute("""
            SELECT status, count(*) AS n
            FROM b03_old
            GROUP BY status
        """)
    }

    show("기존 판정:", old_counts)

    require(
        old_counts.get("ACCEPTED", 0) == SOURCE["old_accepted_raw"],
        "기존 정책 판정 수 불일치"
    )

    checks = one(conn, """
        SELECT
            count(*) FILTER (
                WHERE c.concept_id IS NULL
            ) AS missing_concept,
            count(*) FILTER (
                WHERE c.canonical_id IS DISTINCT FROM i.concept_id
            ) AS noncanonical,
            count(*) FILTER (
                WHERE c.role IS DISTINCT FROM 'TOPIC'
            ) AS non_topic,
            count(*) FILTER (
                WHERE i.incremental_status = 'NEW_ACCEPTED'
                AND 'BLOCK' = ANY(c.actions)
            ) AS accepted_block,
            count(*) FILTER (
                WHERE i.incremental_status = 'NEW_ACCEPTED'
                AND 'EXPLICIT_ONLY' = ANY(c.actions)
            ) AS accepted_explicit,
            count(*) FILTER (
                WHERE i.incremental_status = 'BLOCKED'
                AND NOT ('BLOCK' = ANY(c.actions))
            ) AS blocked_mismatch,
            count(*) FILTER (
                WHERE i.incremental_status = 'EXPLICIT_ONLY'
                AND (
                    NOT ('EXPLICIT_ONLY' = ANY(c.actions))
                    OR 'BLOCK' = ANY(c.actions)
                )
            ) AS explicit_mismatch,
            count(*) FILTER (
                WHERE t.topic_id IS NULL
                    OR t.content_id <> i.content_id
            ) AS invalid_snapshot_topic
        FROM b03_input i
        LEFT JOIN b03_concepts c
            ON c.concept_id = i.concept_id
        LEFT JOIN b03_topics t
            ON t.topic_id = i.topic_id
    """)

    show("정합성 오류:", checks)

    require(
        all(v == 0 for v in checks.values()),
        "사전 정합성 검증 실패"
    )

    overlap = one(conn, """
        SELECT
            count(*) AS total,
            count(*) FILTER (
                WHERE o.status = 'ACCEPTED'
            ) AS accepted,
            count(*) FILTER (
                WHERE o.status = 'HELD'
            ) AS held
        FROM b03_input i
        JOIN b03_old o
            ON o.topic_id = i.topic_id
            AND o.canonical_id = i.concept_id
    """)

    show("기존 판정과 중복:", overlap)

    require(
        overlap["total"] == 0,
        "기존 판정과 신규 후보 충돌"
    )

    print("\n=== 신규 승인 허브 개념 TOP 20 ===")

    hubs = conn.execute("""
        SELECT
            i.concept_id,
            c.label,
            count(*) AS relations,
            count(DISTINCT i.topic_id) AS topics,
            count(DISTINCT i.content_id) AS contents
        FROM b03_input i
        JOIN b03_concepts c
            ON c.concept_id = i.concept_id
        WHERE i.incremental_status = 'NEW_ACCEPTED'
        GROUP BY i.concept_id, c.label
        ORDER BY topics DESC, i.concept_id
        LIMIT 20
    """).fetchall()

    for r in hubs:
        print(
            r["label"],
            "| topics:", r["topics"],
            "| contents:", r["contents"]
        )

    short_labels = one(conn, """
        SELECT
            count(*) FILTER (
                WHERE i.incremental_status = 'NEW_ACCEPTED'
            ) AS approved,
            count(*) FILTER (
                WHERE i.incremental_status = 'NEW_ACCEPTED'
                    AND char_length(trim(c.label)) BETWEEN 1 AND 2
            ) AS short_labels,
            count(*) FILTER (
                WHERE i.incremental_status = 'EXPLICIT_ONLY'
            ) AS explicit_only,
            count(*) FILTER (
                WHERE i.incremental_status = 'BLOCKED'
            ) AS blocked
        FROM b03_input i
        JOIN b03_concepts c
            ON c.concept_id = i.concept_id
    """)

    short_labels["short_pct"] = round(
        100 * short_labels["short_labels"]
        / max(short_labels["approved"], 1), 2
    )

    show("\n라벨 및 제한 관계:", short_labels)

    print("\n=== 매체별 B03 커버리지 ===")

    coverage = conn.execute("""
        WITH content_types AS (
            SELECT
                native_id::text AS content_id,
                max(node_subtype::text) AS subtype
            FROM serving_v2.node
            WHERE node_type::text = 'CONTENT'
            GROUP BY native_id::text
        ),
        media_raw AS (
            SELECT
                t.topic_id,
                t.content_id,
                upper(COALESCE(
                    t.payload->>'content_type',
                    t.payload->>'media_type',
                    t.payload->>'content_kind',
                    c.subtype,
                    'UNKNOWN'
                )) AS media
            FROM b03_topics t
            LEFT JOIN content_types c
                ON c.content_id = t.content_id::text
        ),
        media AS (
            SELECT
                topic_id,
                content_id,
                CASE
                    WHEN media IN ('TV', 'DRAMA', 'TV_SHOW',
                                   'TV_SERIES', 'SERIES')
                        THEN 'DRAMA'
                    ELSE media
                END AS media
            FROM media_raw
        ),
        before_topics AS (
            SELECT DISTINCT o.topic_id
            FROM b03_old o
            JOIN b03_concepts c
                ON c.concept_id = o.canonical_id
            WHERE o.status = 'ACCEPTED'
                AND c.role = 'TOPIC'
                AND NOT (
                    c.actions && ARRAY['BLOCK', 'EXPLICIT_ONLY']
                )
        ),
        after_topics AS (
            SELECT topic_id FROM before_topics
            UNION
            SELECT topic_id
            FROM b03_input
            WHERE incremental_status = 'NEW_ACCEPTED'
        )
        SELECT
            m.media,
            count(*) AS topics,
            count(DISTINCT m.content_id) AS contents,
            count(b.topic_id) AS before_topics,
            count(a.topic_id) AS after_topics,
            count(DISTINCT m.content_id) FILTER (
                WHERE b.topic_id IS NOT NULL
            ) AS before_contents,
            count(DISTINCT m.content_id) FILTER (
                WHERE a.topic_id IS NOT NULL
            ) AS after_contents
        FROM media m
        LEFT JOIN before_topics b
            ON b.topic_id = m.topic_id
        LEFT JOIN after_topics a
            ON a.topic_id = m.topic_id
        GROUP BY m.media
        ORDER BY m.media
    """).fetchall()

    for r in coverage:
        r["before_topic_pct"] = round(
            100 * r["before_topics"] / r["topics"], 2
        )
        r["after_topic_pct"] = round(
            100 * r["after_topics"] / r["topics"], 2
        )
        r["before_content_pct"] = round(
            100 * r["before_contents"] / r["contents"], 2
        )
        r["after_content_pct"] = round(
            100 * r["after_contents"] / r["contents"], 2
        )
        show(r["media"], r)

    require(
        sum(r["topics"] for r in coverage) == SOURCE["topics"],
        "스냅샷 매체 분포 불일치"
    )

    return dictionary, {
        "preflight_checks": checks,
        "overlap": overlap,
        "hub_watchlist": hubs,
        "short_labels": short_labels,
        "coverage": coverage,
    }


def register_run(conn, key, manifest, dictionary):
    params = {
        "parent_policy_id": PARENT_POLICY,
        "parent_evidence_run_ids": PARENT_RUNS,
        "dictionary_release": RELEASE,
        "snapshot_id": SNAPSHOT,
        "candidate_methods": [
            "EXACT", "NORMALIZED", "SOURCE_KEYWORD"
        ],
        "accepted_methods": ["EXACT", "NORMALIZED"],
        "semantic_search_executed": False,
        "wikidata_search_executed": False,
        "llm_executed": False,
        "published": False,
        "automatic_concept_merge": False,
    }

    r = one(conn, """
        INSERT INTO enrichment.concept_link_run (
            run_key, snapshot_id, pipeline_version,
            embedding_model, role_version,
            dictionary_concept_count,
            searchable_concept_count,
            topic_count, candidate_count,
            input_manifest, parameters
        )
        VALUES (
            %s, %s, %s, 'NONE_RULE_BASED', 'v2',
            %s, %s, %s, %s, %s, %s
        )
        ON CONFLICT (run_key) DO NOTHING
        RETURNING run_id
    """, (
        key, SNAPSHOT, VERSION,
        dictionary["total"], dictionary["searchable"],
        SOURCE["topics"], manifest["candidate_count"],
        Jsonb(manifest), Jsonb(params)
    ))

    if r:
        return r["run_id"], True

    r = one(conn, """
        SELECT run_id, input_manifest, parameters
        FROM enrichment.concept_link_run
        WHERE run_key = %s
    """, (key,))

    require(
        r["input_manifest"] == manifest
        and r["parameters"] == params,
        "기존 Run Manifest 불일치"
    )

    return r["run_id"], False


def register_policy(conn, run_id, key, report):
    parent = one(conn, """
        SELECT rules, selection_criteria, selected_parameters
        FROM enrichment.concept_link_policy
        WHERE policy_id = %s
    """, (PARENT_POLICY,))

    require(parent is not None, "부모 정책 없음")

    params = dict(parent["selected_parameters"] or {})

    params.update({
        "parent_policy_id": PARENT_POLICY,
        "incremental_evidence_run_id": run_id,
        "dictionary_release": RELEASE,
        "snapshot_id": SNAPSHOT,
        "cumulative_policy": True,
        "inherit_parent_evidence_runs": True,
        "accepted_methods": ["EXACT", "NORMALIZED"],
        "explicit_only_decision": "ACCEPTED",
        "blocked_decision": "REJECTED",
        "b03_scoring_enabled": False,
    })

    version = f"{VERSION}-{key[:16]}"

    r = one(conn, """
        INSERT INTO enrichment.concept_link_policy (
            policy_version, policy_stage,
            parent_policy_id, role_version,
            rules, selection_criteria,
            selected_parameters, evaluation_summary
        )
        VALUES (
            %s, 'PROVISIONAL', %s, 'v2',
            %s, %s, %s, %s
        )
        ON CONFLICT (policy_version) DO NOTHING
        RETURNING policy_id
    """, (
        version, PARENT_POLICY,
        Jsonb(parent["rules"]),
        Jsonb(parent["selection_criteria"]),
        Jsonb(params),
        Jsonb({
            **report,
            "validation_type": "RULE_REPRODUCTION",
            "quality_evaluation_completed": False,
            "llm_quality_review_deferred": True,
        })
    ))

    if r:
        return r["policy_id"], True

    r = one(conn, """
        SELECT policy_id, parent_policy_id, selected_parameters
        FROM enrichment.concept_link_policy
        WHERE policy_version = %s
    """, (version,))

    require(
        r["parent_policy_id"] == PARENT_POLICY
        and r["selected_parameters"] == params,
        "기존 증분 정책 불일치"
    )

    return r["policy_id"], False


def register_evidence(conn, run_id, merged, created):
    with conn.cursor() as cur:
        if created:
            candidate_ids = loader.insert_candidates(
                cur, run_id, merged
            )

            evidence = loader.build_evidence_rows(
                run_id, merged, candidate_ids
            )

            loader.insert_evidence(cur, evidence)

        loader.verify_run(cur, run_id, merged)

    candidate_ids = {
        (r["topic_id"], r["concept_id"]): r["candidate_id"]
        for r in conn.execute("""
            SELECT DISTINCT
                c.candidate_id, c.topic_id, c.concept_id
            FROM enrichment.topic_concept_candidate c
            JOIN enrichment.topic_concept_evidence e
                ON e.candidate_id = c.candidate_id
            WHERE e.run_id = %s
        """, (run_id,))
    }

    require(
        set(candidate_ids) == set(merged),
        "신규 Run 후보 집합 불일치"
    )

    return candidate_ids


def register_decisions(
    conn, policy_id, run_id, merged, candidate_ids, created
):
    columns = """
        candidate_id, evidence_run_id,
        status, rule_id, reason,
        representative_candidate_id, decision_payload
    """

    conn.execute(f"""
        CREATE TEMP TABLE b03_expected ON COMMIT DROP AS
        SELECT {columns}
        FROM b03_old
    """)

    with conn.cursor() as cur:
        with cur.copy("""
            COPY b03_expected (
                candidate_id, evidence_run_id,
                status, rule_id, reason,
                representative_candidate_id, decision_payload
            ) FROM STDIN
        """) as cp:
            for key, r in merged.items():
                state = r["incremental_status"]
                status = r["decision_status"]
                reason = r["decision_reason"]

                if state == "EXPLICIT_ONLY":
                    status = "ACCEPTED"
                    reason = "ACCESS_EXPLICIT_ONLY"

                elif state == "BLOCKED":
                    status = "REJECTED"
                    reason = "ACCESS_BLOCKED"

                payload = {
                    "incremental_status": state,
                    "original_decision_status": r["decision_status"],
                    "original_decision_rule": r["decision_rule"],
                    "original_decision_reason": r["decision_reason"],
                    "methods": r["methods"],
                    "snapshot_id": SNAPSHOT,
                    "dictionary_release": RELEASE,
                    "already_in_content": r["already_in_content"],
                }

                cp.write_row((
                    candidate_ids[key],
                    run_id,
                    status,
                    r["decision_rule"],
                    reason,
                    None,
                    Jsonb(payload),
                ))

    conn.execute("""
        CREATE UNIQUE INDEX ON b03_expected(candidate_id)
    """)

    if created:
        conn.execute(f"""
            INSERT INTO enrichment.concept_link_decision (
                policy_id, {columns}
            )
            SELECT %s, {columns}
            FROM b03_expected
        """, (policy_id,))

    diff = one(conn, f"""
        WITH actual AS (
            SELECT {columns}
            FROM enrichment.concept_link_decision
            WHERE policy_id = %s
        ),
        diff AS (
            (SELECT * FROM b03_expected
             EXCEPT SELECT * FROM actual)
            UNION ALL
            (SELECT * FROM actual
             EXCEPT SELECT * FROM b03_expected)
        )
        SELECT count(*) AS n FROM diff
    """, (policy_id,))

    require(diff["n"] == 0, "통합 판정 집합 불일치")


def validate(conn, policy_id, run_id):
    print("\n=== 적재 결과 검증 ===")

    counts = {
        r["status"]: r["n"]
        for r in conn.execute("""
            SELECT status, count(*) AS n
            FROM enrichment.concept_link_decision
            WHERE policy_id = %s
            GROUP BY status
        """, (policy_id,))
    }

    show("통합 정책:", counts)

    expected = {
        r["status"]: r["n"]
        for r in conn.execute("""
            SELECT status,count(*) AS n
            FROM b03_expected
            GROUP BY status
        """)
    }

    require(counts == expected, "최종 판정 수 불일치")

    for r in conn.execute("""
        SELECT evidence_run_id, status, count(*) AS n
        FROM enrichment.concept_link_decision
        WHERE policy_id = %s
        GROUP BY evidence_run_id, status
        ORDER BY evidence_run_id, status
    """, (policy_id,)):
        show("Evidence lineage:", r)

    missing = one(conn, """
        SELECT count(*) AS n
        FROM enrichment.concept_link_decision d
        WHERE d.policy_id = %s
            AND NOT EXISTS (
                SELECT 1
                FROM enrichment.topic_concept_evidence e
                WHERE e.candidate_id = d.candidate_id
                    AND e.run_id = d.evidence_run_id
            )
    """, (policy_id,))

    require(missing["n"] == 0, "근거 없는 판정 존재")

    print("MISSING_EVIDENCE:", missing["n"])
    print("RUN_ID:", run_id)
    print("POLICY_ID:", policy_id)


def main():
    global SNAPSHOT, RELEASE, PARENT_POLICY, PARENT_RUNS
    global OUT, TOPIC_HASH, DICT_HASH, EXPECTED, SOURCE

    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--commit", action="store_true")
    args = parser.parse_args()

    SNAPSHOT = args.snapshot
    OUT = BASE / "results" / SNAPSHOT

    SOURCE = json.loads((OUT / "manifest.json").read_text())

    require(SOURCE["snapshot_id"] == SNAPSHOT, "Snapshot mismatch")

    RELEASE = SOURCE["dictionary_release"]
    PARENT_POLICY = SOURCE["parent_policy_id"]
    PARENT_RUNS = SOURCE["parent_evidence_run_ids"]
    TOPIC_HASH = SOURCE["topic_hash"]
    DICT_HASH = SOURCE["dictionary_hash"]

    EXPECTED = {
        k: v for k,v in SOURCE["candidate_counts"].items()
        if k in {"NEW_ACCEPTED", "HELD", "BLOCKED", "EXPLICIT_ONLY"}
    }

    files = [
        "manifest.json",
        "topics.jsonl",
        "candidates.jsonl",
        "conflicts.jsonl",
        "processing.jsonl",
    ]

    hashes = {name: sha256(OUT / name) for name in files}

    source = json.loads(
        (OUT / "manifest.json").read_text()
    )

    source_text = json.dumps(source, ensure_ascii=False)

    require(
        SNAPSHOT in source_text,
        "원본 Snapshot ID 불일치"
    )

    require(
        TOPIC_HASH in source_text
        or hashes["topics.jsonl"] == TOPIC_HASH,
        "Topic Hash 불일치"
    )

    require(
        DICT_HASH in source_text,
        "Dictionary Hash 불일치"
    )

    topics = read_jsonl(OUT / "topics.jsonl")
    rows = read_jsonl(OUT / "candidates.jsonl")
    processing = read_jsonl(OUT / "processing.jsonl")

    actual_hash = hashlib.sha256(
        json.dumps(
            topics, ensure_ascii=False,
            sort_keys=True, default=str
        ).encode()
    ).hexdigest()

    require(actual_hash == TOPIC_HASH, "Topic hash mismatch")
    require(len(processing) == len(topics), "Processing count mismatch")

    require(len(topics) == SOURCE["topics"], "토픽 수 불일치")
    require(len(rows) == sum(EXPECTED.values()), "후보 수 불일치")
    require(
        Counter(r["incremental_status"] for r in rows)
        == EXPECTED,
        "후보 판정 분포 불일치"
    )

    merged = {
        (r["topic_id"], r["concept_id"]): r
        for r in rows
    }

    require(len(merged) == len(rows), "후보 중복")

    manifest = {
        "snapshot_id": SNAPSHOT,
        "dictionary_release": RELEASE,
        "topic_hash": TOPIC_HASH,
        "dictionary_hash": DICT_HASH,
        "parent_policy_id": PARENT_POLICY,
        "parent_evidence_run_ids": PARENT_RUNS,
        "source_manifest": source,
        "input_sha256": hashes,
        "loader_sha256": sha256(Path(loader.__file__)),
        "script_sha256": sha256(Path(__file__)),
        "processing_count": len(processing),
        "candidate_count": len(rows),
    }

    key = hashlib.sha256(
        json.dumps({
            "version": VERSION,
            "manifest": manifest,
        }, sort_keys=True).encode()
    ).hexdigest()

    print("=== B03 Snapshot ===")
    print("Snapshot:", SNAPSHOT)
    print("Dictionary:", RELEASE)
    print("Topics:", len(topics))
    print("Candidates:", len(rows))
    print("Processing records:", len(processing))

    print(
        "Source manifest includes release:",
        RELEASE in source_text
    )

    print("Mode:", "COMMIT" if args.commit else "DRY RUN")

    with connect_local() as conn:
        conn.row_factory = dict_row
        conn.execute(
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
        )
        conn.execute(
            "SET LOCAL max_parallel_workers_per_gather = 0"
        )
        conn.execute("SET LOCAL work_mem = '64MB'")
        conn.execute("SET LOCAL statement_timeout = '180s'")
        conn.execute("SET LOCAL lock_timeout = '10s'")

        conn.execute("""
            SELECT pg_advisory_xact_lock(
                hashtext('kontext-b03-incremental')
            )
        """)

        releases = conn.execute("""
            SELECT DISTINCT release_id
            FROM dictionary_quality_v1.active_mapping
        """).fetchall()

        require(
            {r["release_id"] for r in releases} == {RELEASE},
            "Dictionary release changed"
        )

        definition = one(conn, """
            SELECT pg_get_viewdef(
                'serving_v1.topic_concept'::regclass,true
            ) AS definition
        """)["definition"]

        policies = set(map(int, re.findall(
            r"\bd\.policy_id\s*=\s*(\d+)", definition
        )))

        require(policies == {PARENT_POLICY}, "Service parent changed")

        stage(conn, topics, rows)

        current_runs = [
            r["evidence_run_id"]
            for r in conn.execute("""
                SELECT DISTINCT evidence_run_id
                FROM b03_old ORDER BY 1
            """)
        ]

        require(current_runs == PARENT_RUNS, "Parent runs changed")

        diff = one(conn, """
            SELECT count(*) AS n
            FROM content_policy_v1.relation_topics t
            FULL JOIN b03_topics s USING(topic_id)
            WHERE to_jsonb(t) IS DISTINCT FROM s.payload
        """)

        require(diff["n"] == 0, "Current topic snapshot changed")

        dictionary, report = preflight(conn)

        run_id, run_created = register_run(
            conn, key, manifest, dictionary
        )

        candidate_ids = register_evidence(
            conn, run_id, merged, run_created
        )

        policy_id, policy_created = register_policy(
            conn, run_id, key, report
        )

        require(
            run_created == policy_created,
            "Run/Policy 생성 상태 불일치"
        )

        register_decisions(
            conn, policy_id, run_id,
            merged, candidate_ids, policy_created
        )

        validate(conn, policy_id, run_id)

        print("RUN_CREATED:", run_created)
        print("POLICY_CREATED:", policy_created)
        print("LLM_CALLS: 0")
        print("WIKIDATA_CALLS: 0")
        print("EMBEDDING_CALLS: 0")
        print("SERVICE_VIEW_CHANGED: false")
        print("ACTIVE_POLICY_CHANGED: false")

        if args.commit:
            conn.commit()
            print("\n=== COMMIT 완료 ===")
        else:
            conn.rollback()
            print("\n=== DRY RUN PASS / ROLLBACK 완료 ===")


if __name__ == "__main__":
    main()
