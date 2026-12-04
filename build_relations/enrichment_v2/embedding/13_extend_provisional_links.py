
import os
import json
import math
import hashlib
import argparse
import importlib

from pathlib import Path
from collections import Counter, defaultdict

import psycopg

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


ROOT = Path(__file__).resolve().parents[3]

TOPIC_ROOT = (
    ROOT
    / "data/enrichment/enrichment_v2/embeddings/topics"
)

OLD_SNAPSHOT = "20261126T112015675981Z"
DEFAULT_SNAPSHOT = "20261127T073335048680Z"

PARENT_POLICY_ID = 2
OLD_RUN_ID = 1

PIPELINE_VERSION = "topic-concept-rule-extension-v1"

EXPECTED_OLD_TOPICS = 1905
EXPECTED_OLD_ACCEPTED = 778

ACCEPTED_METHODS = {"EXACT", "NORMALIZED"}


# ==================================================
# 1. 기존 모듈 재사용
# ==================================================

enrich = importlib.import_module(
    "build_relations.enrichment_v2.embedding"
    ".04_enrich_concept_candidates"
)

loader = importlib.import_module(
    "build_relations.enrichment_v2.embedding"
    ".07_load_link_candidates"
)

normalize_text = enrich.normalize_text


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def sha256_file(path):
    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


def json_hash(value):
    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()


def pair_key(row):
    return (
        int(row["topic_id"]),
        row["concept_id"],
    )


def atomic_json(path, value):

    temp = path.with_suffix(
        path.suffix + ".tmp"
    )

    with temp.open("w", encoding="utf-8") as f:

        json.dump(
            value,
            f,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        )

        f.flush()
        os.fsync(f.fileno())

    os.replace(temp, path)


# ==================================================
# 2. 고정 토픽 스냅샷 로드
# ==================================================

def load_snapshot(snapshot_id):

    base = TOPIC_ROOT / snapshot_id

    topics_path = base / "topics.json"
    metadata_path = base / "metadata.json"

    metadata = json.loads(
        metadata_path.read_text(
            encoding="utf-8"
        )
    )

    topics = json.loads(
        topics_path.read_text(
            encoding="utf-8"
        )
    )

    topics_hash = sha256_file(topics_path)

    require(
        topics_hash == metadata["input_sha256"],
        "토픽 스냅샷 해시 불일치",
    )

    topic_ids = {
        int(row["topic_id"])
        for row in topics
    }

    require(
        len(topic_ids) == len(topics),
        "중복 토픽 ID 발견",
    )

    manifest = {
        "snapshot_id": snapshot_id,

        "topics_sha256": topics_hash,

        "metadata_sha256": sha256_file(
            metadata_path
        ),

        "topic_count": len(topics),
    }

    return topics, topic_ids, manifest


# ==================================================
# 3. 기존 B03 정책 확인
# ==================================================

def load_parent_policy(conn):

    parent = conn.execute("""
        SELECT *
        FROM enrichment.concept_link_policy
        WHERE policy_id = %s
    """, (PARENT_POLICY_ID,)).fetchone()

    require(
        parent is not None,
        "기존 B03 정책 없음",
    )

    require(
        parent["policy_stage"] == "PROVISIONAL",
        "기존 정책 상태 불일치",
    )

    require(
        parent["role_version"] == "v2",
        "개념 역할 버전 불일치",
    )

    params = parent["selected_parameters"]

    require(
        set(params["accepted_methods"])
        == ACCEPTED_METHODS,
        "기존 채택 규칙 불일치",
    )

    require(
        params["evidence_run_id"] == OLD_RUN_ID,
        "기존 evidence run 불일치",
    )

    run = conn.execute("""
        SELECT snapshot_id
        FROM enrichment.concept_link_run
        WHERE run_id = %s
    """, (OLD_RUN_ID,)).fetchone()

    require(
        run is not None
        and run["snapshot_id"] == OLD_SNAPSHOT,
        "기존 Run 스냅샷 불일치",
    )

    rows = conn.execute("""
        SELECT
            c.topic_id,
            c.concept_id

        FROM enrichment.concept_link_decision d

        JOIN enrichment.topic_concept_candidate c
          ON c.candidate_id = d.candidate_id

        WHERE d.policy_id = %s
          AND d.evidence_run_id = %s
          AND d.status = 'ACCEPTED'
          AND d.rule_id = 'R2'
    """, (
        PARENT_POLICY_ID,
        OLD_RUN_ID,
    )).fetchall()

    accepted = {
        pair_key(row)
        for row in rows
    }

    require(
        len(accepted) == EXPECTED_OLD_ACCEPTED,
        "기존 채택 관계 수 불일치",
    )

    return parent, accepted


# ==================================================
# 4. 사전 및 DF 조회
#
# 기존 04와 동일한 검색 인덱스를 구성하되
# 하나의 DB 트랜잭션에서 조회
# ==================================================

def load_dictionary(conn):

    concepts = conn.execute("""
        SELECT
            c.concept_id,
            c.concept_label,
            r.search_role

        FROM dictionary_v2.concept c

        JOIN dictionary_v2.concept_role_v2 r
          ON c.concept_id = r.concept_id

        ORDER BY c.concept_id
    """).fetchall()

    terms = conn.execute("""
        SELECT
            t.term_id,
            t.normalized_term,
            tc.concept_id,
            tc.mapping_method,
            tc.mapping_status

        FROM dictionary_v2.term t

        JOIN dictionary_v2.term_concept tc
          ON t.term_id = tc.term_id

        ORDER BY
            t.term_id,
            tc.concept_id,
            tc.mapping_method,
            tc.mapping_status
    """).fetchall()

    content_rows = conn.execute("""
        SELECT DISTINCT
            content_id,
            concept_id

        FROM dictionary_v2.content_concept_v1

        ORDER BY content_id, concept_id
    """).fetchall()

    concept_map = {
        row["concept_id"]: {
            "label": row["concept_label"],
            "role": row["search_role"],
        }
        for row in concepts
    }

    exact_index = defaultdict(set)
    normalized_index = defaultdict(set)
    term_map = defaultdict(set)

    for row in concepts:

        cid = row["concept_id"]
        label = row["concept_label"]

        exact_index[label.strip()].add(cid)

        normalized_index[
            normalize_text(label)
        ].add(cid)

    for row in terms:

        if (
            row["mapping_method"],
            row["mapping_status"],
        ) != (
            "SEED_1TO1",
            "PROVISIONAL",
        ):
            continue

        cid = row["concept_id"]
        label = row["normalized_term"]

        term_map[row["term_id"]].add(cid)

        exact_index[label.strip()].add(cid)

        normalized_index[
            normalize_text(label)
        ].add(cid)

    df = Counter()

    content_ids = set()

    own_concepts = defaultdict(set)

    for row in content_rows:

        cid = row["concept_id"]
        content_id = row["content_id"]

        content_ids.add(content_id)

        df[cid] += 1

        own_concepts[content_id].add(cid)

    require(
        bool(content_ids),
        "개념 사전의 작품 연결 없음",
    )

    dictionary_hash = json_hash({
        "concepts": concepts,
        "terms": terms,
        "content_concepts": content_rows,
    })

    dictionary = (
        concept_map,
        exact_index,
        normalized_index,
        term_map,
        df,
        len(content_ids),
        own_concepts,
    )

    return dictionary, dictionary_hash


# ==================================================
# 5. 기존 규칙으로 후보 생성
# ==================================================

def generate_candidates(topics, dictionary):

    # RRF 후보를 비워서 전달
    #
    # 기존 04의 SOURCE_KEYWORD,
    # EXACT, NORMALIZED 규칙만 실행한다.
    #
    # 임베딩 및 Wikidata 검색 없음.

    rows, conflicts = enrich.merge_candidates(
        topics,
        [],
        *dictionary,
    )

    merged = {}

    for row in rows:

        key = pair_key(row)

        require(
            key not in merged,
            f"중복 후보: {key}",
        )

        methods = set(row["methods"])

        require(
            methods <= {
                "EXACT",
                "NORMALIZED",
                "SOURCE_KEYWORD",
            },
            "예상하지 않은 후보 발견 방식",
        )

        row["methods"] = sorted(methods)
        row["wiki_evidence"] = []

        if methods & ACCEPTED_METHODS:

            row["decision_status"] = "ACCEPTED"
            row["decision_rule"] = "R2"

            row["decision_reason"] = (
                "EXACT_OR_NORMALIZED_PROVISIONAL"
            )

        else:

            require(
                "SOURCE_KEYWORD" in methods,
                "분류 불가능한 후보",
            )

            row["decision_status"] = "HELD"
            row["decision_rule"] = "R1"

            row["decision_reason"] = (
                "SOURCE_KEYWORD_WITHOUT_EXACT_MATCH"
            )

        merged[key] = row

    return merged, conflicts


# ==================================================
# 6. 기존 채택 결과 재현 검증
# ==================================================

def verify_old_connections(
    merged,
    old_topic_ids,
    old_accepted,
):

    reproduced = {
        key

        for key, row in merged.items()

        if key[0] in old_topic_ids
        and row["decision_status"] == "ACCEPTED"
    }

    missing = old_accepted - reproduced

    unexpected = reproduced - old_accepted

    print("\n=== 기존 B03 재현 검증 ===")

    print("기존 채택:", len(old_accepted))
    print("재현 채택:", len(reproduced))
    print("누락:", len(missing))
    print("예상 외 추가:", len(unexpected))

    if missing or unexpected:

        print(
            "누락 예시:",
            sorted(missing)[:10],
        )

        print(
            "추가 예시:",
            sorted(unexpected)[:10],
        )

        raise RuntimeError(
            "기존 B03 관계가 정확히 재현되지 않음"
        )

    print("기존 778개 채택 집합: PASS")


# ==================================================
# 7. 결과 집계
# ==================================================

def summarize(
    topics,
    merged,
    conflicts,
    old_topic_ids,
):

    rows = list(merged.values())

    accepted = [
        row for row in rows
        if row["decision_status"] == "ACCEPTED"
    ]

    linked_topics = {
        row["topic_id"]
        for row in accepted
    }

    linked_contents = {
        row["content_id"]
        for row in accepted
    }

    new_accepted = [
        row for row in accepted

        if row["topic_id"] not in old_topic_ids
    ]

    return {
        "purpose": "B03_RULE_EXTENSION",

        "pipeline_version": PIPELINE_VERSION,

        "topic_count": len(topics),

        "content_count": len({
            row["content_id"]
            for row in topics
        }),

        "old_topic_count": len(old_topic_ids),

        "new_topic_count": (
            len(topics) - len(old_topic_ids)
        ),

        "candidate_count": len(rows),

        "method_counts": dict(Counter(
            method
            for row in rows
            for method in row["methods"]
        )),

        "decision_counts": dict(Counter(
            row["decision_status"]
            for row in rows
        )),

        "old_accepted_count": (
            len(accepted) - len(new_accepted)
        ),

        "new_accepted_count": len(new_accepted),

        "total_accepted_count": len(accepted),

        "linked_topics": len(linked_topics),

        "linked_contents": len(linked_contents),

        "topic_coverage": (
            len(linked_topics) / max(len(topics), 1)
        ),

        "accepted_existing_content_concepts": sum(
            row["already_in_content"]
            for row in accepted
        ),

        "accepted_new_content_concepts": sum(
            not row["already_in_content"]
            for row in accepted
        ),

        "conflict_count": len(conflicts),

        "conflict_types": dict(Counter(
            row["type"] for row in conflicts
        )),

        "old_accepted_set_verified": True,

        "semantic_search_executed": False,
        "wikidata_search_executed": False,
        "llm_api_called": False,
        "human_review_completed": False,

        "service_activated": False,
        "automatic_concept_merge": False,
        "db_changed": False,
    }


# ==================================================
# 8. 신규 실행 이력 등록
# ==================================================

def register_run(
    conn,
    snapshot_id,
    manifest,
    topics,
    merged,
    dictionary,
):

    concepts = dictionary[0]

    params = {
        "role_version": "v2",

        "accepted_methods": sorted(
            ACCEPTED_METHODS
        ),

        "candidate_methods": [
            "EXACT",
            "NORMALIZED",
            "SOURCE_KEYWORD",
        ],

        "idf_corpus_size": dictionary[5],

        "parent_policy_id": PARENT_POLICY_ID,
        "parent_evidence_run_id": OLD_RUN_ID,

        "semantic_search_executed": False,
        "wikidata_search_executed": False,
        "automatic_concept_merge": False,
        "published": False,
    }

    run_key = json_hash({
        "snapshot": snapshot_id,
        "pipeline_version": PIPELINE_VERSION,
        "manifest": manifest,
        "parameters": params,
    })

    row = conn.execute("""
        SELECT run_id

        FROM enrichment.concept_link_run

        WHERE run_key = %s
    """, (run_key,)).fetchone()

    if row:

        return row["run_id"], run_key, False

    row = conn.execute("""
        INSERT INTO enrichment.concept_link_run (

            run_key,
            snapshot_id,
            pipeline_version,
            embedding_model,
            role_version,

            dictionary_concept_count,
            searchable_concept_count,

            topic_count,
            candidate_count,

            input_manifest,
            parameters
        )

        VALUES (
            %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s
        )

        RETURNING run_id
    """, (
        run_key,
        snapshot_id,
        PIPELINE_VERSION,
        "NONE_RULE_BASED",
        "v2",

        len(concepts),

        sum(
            row["role"] == "TOPIC"
            for row in concepts.values()
        ),

        len(topics),
        len(merged),

        Jsonb(manifest),
        Jsonb(params),

    )).fetchone()

    return row["run_id"], run_key, True


# ==================================================
# 9. 후보 및 근거 적재
# ==================================================

def register_evidence(
    conn,
    run_id,
    merged,
    created,
):

    with conn.cursor() as cur:

        if created:

            candidate_ids = (
                loader.insert_candidates(
                    cur,
                    run_id,
                    merged,
                )
            )

            evidence = loader.build_evidence_rows(
                run_id,
                merged,
                candidate_ids,
            )

            loader.insert_evidence(
                cur,
                evidence,
            )

        # 기존 07의 적재 정합성 검증 재사용

        loader.verify_run(
            cur,
            run_id,
            merged,
        )

    rows = conn.execute("""
        SELECT DISTINCT

            c.candidate_id,
            c.topic_id,
            c.concept_id

        FROM enrichment.topic_concept_candidate c

        JOIN enrichment.topic_concept_evidence e
          ON e.candidate_id = c.candidate_id

        WHERE e.run_id = %s
    """, (run_id,)).fetchall()

    candidate_ids = {
        pair_key(row): row["candidate_id"]
        for row in rows
    }

    require(
        set(candidate_ids) == set(merged),
        "적재 후보 집합 불일치",
    )

    return candidate_ids


# ==================================================
# 10. 신규 잠정 정책 등록
# ==================================================

def register_policy(
    conn,
    parent,
    run_id,
    run_key,
    snapshot_id,
    summary,
):

    version = (
        "topic-concept-policy-r2-extension-v1-"
        + run_key[:16]
    )

    params = dict(
        parent["selected_parameters"]
    )

    params.update({
        "evidence_run_id": run_id,

        "extension_scope": "EXACT_NORMALIZED",

        "parent_evidence_run_id": OLD_RUN_ID,

        "semantic_search_executed": False,
        "wikidata_search_executed": False,
        "human_review_completed": False,
        "automatic_concept_merge": False,

        "dictionary_context": {

            "snapshot_id": snapshot_id,

            "evidence_run_id": run_id,
            "role_version": "v2",

            "df_source": (
                "CURRENT_DICTIONARY_SNAPSHOT"
            ),

            "recalculate_df_after_catalog_expansion":
                True,
        },
    })

    criteria = dict(
        parent["selection_criteria"]
    )

    criteria.update({
        "production_activation": False,
        "provisional_policy": True,

        "extension_scope": (
            "RULE_BASED_CANDIDATES_ONLY"
        ),

        "previous_semantic_decisions_preserved":
            True,
    })

    existing = conn.execute("""
        SELECT
            policy_id,
            parent_policy_id,
            selected_parameters

        FROM enrichment.concept_link_policy

        WHERE policy_version = %s
    """, (version,)).fetchone()

    if existing:

        require(
            existing["parent_policy_id"]
            == PARENT_POLICY_ID,
            "기존 확장 정책의 상위 정책 불일치",
        )

        require(
            existing["selected_parameters"]
            == params,
            "기존 확장 정책의 파라미터 불일치",
        )

        return existing["policy_id"], version

    row = conn.execute("""
        INSERT INTO enrichment.concept_link_policy (

            policy_version,
            policy_stage,
            parent_policy_id,
            role_version,

            rules,
            selection_criteria,
            selected_parameters,
            evaluation_summary
        )

        VALUES (
            %s, %s, %s, %s,
            %s, %s, %s, %s
        )

        RETURNING policy_id
    """, (
        version,
        "PROVISIONAL",
        PARENT_POLICY_ID,
        "v2",

        Jsonb(parent["rules"]),
        Jsonb(criteria),
        Jsonb(params),

        Jsonb({
            **summary,
            "validation_type": (
                "RULE_REPRODUCTION"
            ),
            "quality_evaluation_completed": False,
        }),

    )).fetchone()

    return row["policy_id"], version


# ==================================================
# 11. 후보별 결정 적재 및 검증
# ==================================================

def register_decisions(
    conn,
    policy_id,
    run_id,
    merged,
    candidate_ids,
):

    expected = {}

    values = []

    for key, row in sorted(merged.items()):

        candidate_id = candidate_ids[key]

        payload = {
            "policy_status": "PROVISIONAL",

            "evidence_run_id": run_id,

            "methods": row["methods"],

            "semantic_tiers": [],

            "concept_df": row["content_df"],

            "evidence_df_values": [
                row["content_df"]
            ],

            "evidence_count": len(
                row["methods"]
            ),

            "human_review_completed": False,

            "automatic_concept_merge": False,
        }

        values.append((
            candidate_id,
            policy_id,
            run_id,
            row["decision_status"],
            row["decision_rule"],
            row["decision_reason"],
            Jsonb(payload),
        ))

        expected[candidate_id] = (
            run_id,
            row["decision_status"],
            row["decision_rule"],
            row["decision_reason"],
            payload,
        )

    with conn.cursor() as cur:

        cur.executemany("""
            INSERT INTO enrichment.concept_link_decision (

                candidate_id,
                policy_id,
                evidence_run_id,

                status,
                rule_id,
                reason,
                decision_payload
            )

            VALUES (
                %s, %s, %s,
                %s, %s, %s, %s
            )

            ON CONFLICT (
                candidate_id,
                policy_id
            ) DO NOTHING
        """, values)

    rows = conn.execute("""
        SELECT
            candidate_id,
            evidence_run_id,
            status,
            rule_id,
            reason,
            decision_payload

        FROM enrichment.concept_link_decision

        WHERE policy_id = %s
    """, (policy_id,)).fetchall()

    actual = {
        row["candidate_id"]: (
            row["evidence_run_id"],
            row["status"],
            row["rule_id"],
            row["reason"],
            row["decision_payload"],
        )
        for row in rows
    }

    require(
        len(rows) == len(expected)
        and actual == expected,
        "후보별 결정 적재 결과 불일치",
    )


# ==================================================
# 12. 결과 저장
# ==================================================

def save_outputs(
    snapshot_id,
    run_key,
    merged,
    conflicts,
    summary,
    manifest,
):

    output = (
        TOPIC_ROOT
        / snapshot_id
        / "concept_rule_extension_v1"
        / run_key[:16]
    )

    output.mkdir(
        parents=True,
        exist_ok=True,
    )

    rows = [
        row
        for _, row in sorted(merged.items())
    ]

    accepted = [
        row for row in rows

        if row["decision_status"] == "ACCEPTED"
    ]

    files = {
        "candidates.json": rows,
        "accepted_links.json": accepted,
        "conflicts.json": conflicts,
        "summary.json": summary,
    }

    for name, payload in files.items():

        atomic_json(
            output / name,
            payload,
        )

    manifest = {
        **manifest,

        "output_hashes": {
            name: sha256_file(output / name)
            for name in files
        },

        "status": "SUCCESS",
    }

    atomic_json(
        output / "manifest.json",
        manifest,
    )

    return output


# ==================================================
# 13. MAIN
# ==================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--snapshot",
        default=DEFAULT_SNAPSHOT,
    )

    parser.add_argument(
        "--run",
        action="store_true",
    )

    args = parser.parse_args()

    topics, topic_ids, snapshot_manifest = (
        load_snapshot(args.snapshot)
    )

    old_topics, old_topic_ids, old_manifest = (
        load_snapshot(OLD_SNAPSHOT)
    )

    require(
        len(old_topics) == EXPECTED_OLD_TOPICS,
        "기존 토픽 수 불일치",
    )

    require(
        old_topic_ids <= topic_ids,
        "기존 토픽 일부가 새 스냅샷에 없음",
    )

    require(
        bool(
            os.environ.get("ENRICHMENT_DB_DSN")
        ),
        "ENRICHMENT_DB_DSN 없음",
    )

    with psycopg.connect(
        os.environ["ENRICHMENT_DB_DSN"],
        row_factory=dict_row,
    ) as conn:

        isolation = (
            "SET TRANSACTION ISOLATION LEVEL "
            "REPEATABLE READ"
        )

        if not args.run:
            isolation += " READ ONLY"

        conn.execute(isolation)

        conn.execute(
            "SET LOCAL lock_timeout = '5s'"
        )

        if args.run:

            conn.execute("""
                SELECT pg_advisory_xact_lock(
                    3210806
                )
            """)

        parent, old_accepted = (
            load_parent_policy(conn)
        )

        # 현재 활성 release 및 사전 참조 검증

        with conn.cursor() as cur:

            db_topics, db_concepts, existing = (
                loader.load_database_context(
                    cur,
                    topics,
                )
            )

        dictionary, dictionary_hash = (
            load_dictionary(conn)
        )

        require(
            set(dictionary[0]) == set(db_concepts),
            "개념 역할 누락 또는 개념 집합 불일치",
        )

        merged, conflicts = generate_candidates(
            topics,
            dictionary,
        )

        verify_old_connections(
            merged,
            old_topic_ids,
            old_accepted,
        )

        summary = summarize(
            topics,
            merged,
            conflicts,
            old_topic_ids,
        )

        print("\n=== B03 확장 결과 ===")

        print(json.dumps(
            summary,
            ensure_ascii=False,
            indent=2,
        ))

        print("\n=== 신규 채택 예시 ===")

        samples = [
            row
            for row in merged.values()

            if row["decision_status"] == "ACCEPTED"

            and row["topic_id"] not in old_topic_ids
        ]

        for row in samples[:20]:

            print(
                row["topic_name"],
                "->",
                row["concept_label"],
                "|",
                "+".join(row["methods"]),
            )

        if not args.run:

            print("\n[DRY RUN]")
            print("DB 변경 없음")
            print("모델 및 API 호출 없음")
            print("실제 적재: --run")

            return

        manifest = {
            "snapshot": snapshot_manifest,
            "previous_snapshot": old_manifest,

            "dictionary_sha256": dictionary_hash,

            "parent_policy_id": PARENT_POLICY_ID,
            "parent_run_id": OLD_RUN_ID,

            "candidate_sha256": json_hash([
                row
                for _, row in sorted(
                    merged.items()
                )
            ]),

            "conflicts_sha256": json_hash(
                conflicts
            ),

            "script_sha256": sha256_file(
                Path(__file__)
            ),

            "enrich_script_sha256": sha256_file(
                Path(enrich.__file__)
            ),

            "loader_script_sha256": sha256_file(
                Path(loader.__file__)
            ),
        }

        run_id, run_key, created = register_run(
            conn,
            args.snapshot,
            manifest,
            topics,
            merged,
            dictionary,
        )

        candidate_ids = register_evidence(
            conn,
            run_id,
            merged,
            created,
        )

        policy_id, policy_version = (
            register_policy(
                conn,
                parent,
                run_id,
                run_key,
                args.snapshot,
                summary,
            )
        )

        register_decisions(
            conn,
            policy_id,
            run_id,
            merged,
            candidate_ids,
        )

        # 기존 778개 관계가 변경되지 않았는지 재확인

        _, current_old_accepted = (
            load_parent_policy(conn)
        )

        require(
            current_old_accepted == old_accepted,
            "기존 정책의 채택 관계 변경 감지",
        )

        conn.commit()

    summary.update({
        "run_id": run_id,
        "policy_id": policy_id,
        "policy_version": policy_version,

        "snapshot_id": args.snapshot,

        "run_created": created,

        "db_changed": True,

        "service_activated": False,
    })

    output = save_outputs(
        args.snapshot,
        run_key,
        merged,
        conflicts,
        summary,
        manifest,
    )

    print("\n=== B03 확장 적재 완료 ===")

    print("Run ID:", run_id)
    print("Policy ID:", policy_id)
    print("Policy Version:", policy_version)

    print(
        "기존 채택:",
        summary["old_accepted_count"],
    )

    print(
        "신규 채택:",
        summary["new_accepted_count"],
    )

    print(
        "최종 채택:",
        summary["total_accepted_count"],
    )

    print("저장:", output)

    print("DB COMMIT 완료")
    print("기존 정책 보존")
    print("서비스 활성 정책 변경 없음")
    print("LLM 및 모델 호출 없음")


if __name__ == "__main__":
    main()
