import argparse
import csv
import hashlib
import json
from collections import Counter
from pathlib import Path
import os

import psycopg
from psycopg.types.json import Jsonb
from dotenv import load_dotenv


# =====================================================
# 01. 설정
# =====================================================

BASE = Path(__file__).resolve().parent
ROOT = BASE.parents[1]

load_dotenv(ROOT / ".env")

DB_URL = os.environ["DATABASE_URL"]

RUN_ID = "20261128T012655035422Z"

INPUT_DIR = (
    BASE
    / "results"
    / "08_10_concept_selection_v3"
    / RUN_ID
)

RULE_VERSION = "book-concept-reselection-v3"
RELATION_POLICY = "book-relation-final-filter-v2"

SOURCE = "data4library"

EXPECTED = {
    "old_concepts": 19443,
    "new_concepts": 5330,
    "p0_terms": 125,
    "book_links": 188582,
    "new_book_links": 43124,
    "existing_book_links": 145458,
    "book_works": 19242,
    "concept_decisions": 128086,
    "link_decisions": 438819,
    "semantic_relations": 3507,
    "hierarchy_candidates": 180,
    "active_hierarchy_candidates": 161,
    "broad_concepts": 60,
    "movie_links": 112826,
    "tv_links": 12084,
    "old_relations": 40640,
}


# =====================================================
# 02. 공통 함수
# =====================================================

def require(condition, message):

    if not condition:
        raise RuntimeError(message)


def sha256_file(path):

    h = hashlib.sha256()

    with path.open("rb") as f:

        for block in iter(
            lambda: f.read(1024 * 1024), b""
        ):
            h.update(block)

    return h.hexdigest()


def read_csv(name):

    with (INPUT_DIR / name).open(
        encoding="utf-8", newline=""
    ) as f:

        return list(csv.DictReader(f))


def read_json(name):

    return json.loads(
        (INPUT_DIR / name).read_text(
            encoding="utf-8"
        )
    )


def term_id(label):

    # 신규 도서 확장용 결정적 ID.
    # 기존 term ID는 절대로 재생성하지 않는다.

    value = f"book-dictionary-term-v1\x1f{label}"

    return (
        "T_"
        + hashlib.sha256(
            value.encode("utf-8")
        ).hexdigest()[:32]
    )


def concept_id(label):

    value = f"book-dictionary-concept-v1\x1f{label}"

    return (
        "C_"
        + hashlib.sha256(
            value.encode("utf-8")
        ).hexdigest()[:32]
    )


def nullable(value):

    return None if value in ("", None) else value


def integer(value):

    return (
        int(value)
        if nullable(value) is not None
        else None
    )


def scalar(cur, query, params=None):

    cur.execute(query, params)

    return cur.fetchone()[0]


def check_count(cur, query, expected, label):

    actual = scalar(cur, query)

    require(
        actual == expected,
        f"{label}: {actual} != {expected}"
    )

    print(f"{label}: {actual:,} | PASS")


def copy_rows(cur, table, columns, rows):

    column_sql = ", ".join(columns)

    count = 0

    with cur.copy(
        f"COPY {table} ({column_sql}) FROM STDIN"
    ) as copy:

        for row in rows:

            copy.write_row(row)

            count += 1

    print(f"COPY {table}: {count:,}")

    return count


# =====================================================
# 03. 최종 입력 검증
# =====================================================

def load_inputs():

    manifest = read_json("manifest.json")

    require(
        manifest["status"] == "COMPLETE",
        "08_10 미완료"
    )

    require(
        manifest["rule_version"] == RULE_VERSION,
        "08_10 정책 버전 오류"
    )

    require(
        manifest["relation_policy"] == RELATION_POLICY,
        "관계 선정 정책 불일치"
    )

    require(
        manifest["run_id"] == RUN_ID,
        "RUN_ID 불일치"
    )

    require(
        manifest["database_modified"] is False,
        "입력 DB 변경 상태 오류"
    )

    for name, expected in manifest["artifacts"].items():

        require(
            sha256_file(INPUT_DIR / name) == expected,
            f"입력 파일 해시 불일치: {name}"
        )

    summary = manifest["summary"]

    for field, expected in {

        "final_selected_links": EXPECTED["book_links"],

        "new_concept_links": EXPECTED["new_book_links"],

        "existing_concept_links":
            EXPECTED["existing_book_links"],

        "selected_works": EXPECTED["book_works"],

        "active_new_concepts": EXPECTED["new_concepts"],

        "relations_for_integration":
            EXPECTED["semantic_relations"],

        "p0_selected_terms": EXPECTED["p0_terms"],

        "hierarchy_candidates":
            EXPECTED["hierarchy_candidates"],

        "hierarchy_candidates_active_endpoints":
            EXPECTED["active_hierarchy_candidates"],

        "broad_concepts": EXPECTED["broad_concepts"],

    }.items():

        require(
            summary[field] == expected,
            f"manifest 수치 불일치: {field}"
        )

    print("08_10 v3 manifest 및 해시 검증: PASS")

    decisions = read_csv("concept_decisions.csv")

    book_rows = read_csv("selected_book_concepts.csv")

    relations = read_csv("relations_for_integration.csv")

    relation_plan = read_csv("relation_integration_plan.csv")

    hierarchy = read_csv("hierarchy_candidates.csv")

    broad = read_json("broad_concepts.json")

    require(
        len(decisions) == EXPECTED["concept_decisions"],
        "개념 결정 행 수 오류"
    )

    require(
        len({r["keyword_normalized"] for r in decisions})
        == len(decisions),
        "개념 결정 중복"
    )

    require(
        len(book_rows) == EXPECTED["book_links"],
        "최종 도서 관계 수 오류"
    )

    require(
        len(relations) == EXPECTED["semantic_relations"],
        "신규 의미 관계 수 오류"
    )

    require(
        len(hierarchy) == EXPECTED["hierarchy_candidates"],
        "계층 후보 수 오류"
    )

    require(
        len(broad) == EXPECTED["broad_concepts"],
        "BROAD 개념 수 오류"
    )

    require(
        len({r["node_id"] for r in broad}) == len(broad),
        "BROAD 개념 중복"
    )

    # 전체 관계 결정에서 추출한 결과와
    # 개별 선정 파일이 완전히 일치하는지 확인

    def pair_key(row):

        return tuple(sorted((
            row["concept_a"],
            row["concept_b"],
        )))

    relation_lookup = {
        pair_key(r): r
        for r in relation_plan
    }

    require(
        len(relation_lookup) == len(relation_plan) == 4551,
        "의미 관계 계획 중복 또는 누락"
    )

    expected_relations = {
        key: row
        for key, row in relation_lookup.items()
        if row["selected_for_integration"] == "1"
    }

    actual_relations = {
        pair_key(r): r
        for r in relations
    }

    require(
        actual_relations == expected_relations
        and len(actual_relations) == len(relations),
        "의미 관계 선정 파일 불일치"
    )

    expected_hierarchy = {
        key: row
        for key, row in relation_lookup.items()
        if row["hierarchy_candidate"] == "1"
    }

    actual_hierarchy = {
        pair_key(r): r
        for r in hierarchy
    }

    require(
        actual_hierarchy == expected_hierarchy
        and len(actual_hierarchy) == len(hierarchy),
        "계층 후보 파일 불일치"
    )

    print("의미 관계 및 계층 후보 정합성: PASS")

    # 작품-개념 선택 결과 검증

    selected_keys = set()

    active_new = {}

    rank_by_work = {}

    work_link_counts = Counter()

    type_counts = Counter()

    for r in book_rows:

        require(
            r["decision"] == "SELECTED"
            and r["selected_for_next_stage"] == "1"
            and r["graph_export_eligible"] == "0"
            and r["rule_version"] == RULE_VERSION
            and r["effective_role"] == "TOPIC",
            "도서 관계 상태 오류"
        )

        cid = int(r["content_id"])

        nid = r["node_id"]

        key = (cid, nid)

        require(
            key not in selected_keys,
            "도서 작품-개념 중복"
        )

        selected_keys.add(key)

        work_link_counts[nid] += 1

        type_counts[r["node_type"]] += 1

        rank = int(r["topic_rank"])

        ranks = rank_by_work.setdefault(cid, set())

        require(
            1 <= rank <= 10
            and rank not in ranks,
            "작품별 순위 오류"
        )

        ranks.add(rank)

        require(
            float(r["df_ratio"]) < 0.05,
            "BROAD 개념 선정 오류"
        )

        if r["node_type"] == "BOOK_CANDIDATE":

            previous = active_new.setdefault(
                nid, r["concept_label"]
            )

            require(
                previous == r["concept_label"],
                "신규 개념명 불일치"
            )

    for ranks in rank_by_work.values():

        require(
            ranks == set(range(1, len(ranks) + 1)),
            "작품별 순위 연속성 오류"
        )

    require(
        len(rank_by_work) == EXPECTED["book_works"],
        "연결 작품 수 불일치"
    )

    require(
        len(active_new) == EXPECTED["new_concepts"],
        "활성 신규 개념 수 불일치"
    )

    require(
        type_counts["BOOK_CANDIDATE"]
        == EXPECTED["new_book_links"],
        "신규 작품-개념 수 오류"
    )

    require(
        type_counts["EXISTING"]
        == EXPECTED["existing_book_links"],
        "기존 작품-개념 수 오류"
    )

    decision_lookup = {

        r["candidate_node_id"]: r

        for r in decisions

        if r["candidate_node_id"]
    }

    new_registry = []

    for nid, label in sorted(active_new.items()):

        decision = decision_lookup[nid]

        require(
            decision["target_node_id"] == nid
            and decision["keyword_normalized"] == label
            and decision["selected_for_next_stage"] == "1",
            "신규 개념 결정 불일치"
        )

        require(
            int(decision["selected_work_links"])
            == work_link_counts[nid],
            "신규 개념 작품 연결 수 불일치"
        )

        # 기존 임시 후보 ID 생성 규칙 확인

        expected_candidate = (

            "BOOK_CAND_"

            + hashlib.sha256(
                label.encode("utf-8")
            ).hexdigest()
        )

        require(
            nid == expected_candidate,
            "신규 후보 ID 오류"
        )

        new_registry.append({

            "candidate_node_id": nid,

            "concept_id": concept_id(label),

            "term_id": term_id(label),

            "label": label,

            "decision": decision,
        })

    p0 = [

        r for r in decisions

        if r["concept_decision"]
        == "SELECTED_EXISTING_MAPPING"
    ]

    require(
        len(p0) == EXPECTED["p0_terms"],
        "P0 매핑 수 불일치"
    )

    print("신규 개념·도서 관계·P0 검증: PASS")

    return {

        "manifest": manifest,

        "decisions": decisions,

        "book_rows": book_rows,

        "relations": relations,

        "hierarchy": hierarchy,

        "broad": broad,

        "registry": new_registry,

        "p0": p0,
    }


# =====================================================
# 04. 기존 DB 상태 확인
# =====================================================

def preflight(cur, data):

    require(
        scalar(cur, "SELECT current_database()")
        == "content_exploration",
        "대상 DB 오류"
    )

    # 협력하는 적재 프로세스 간 동시 실행 방지

    cur.execute("""
        SELECT pg_advisory_xact_lock(
            hashtext('book_ingestion.v1')::bigint
        )
    """)

    require(
        scalar(
            cur,
            """
            SELECT to_regclass(
                'dictionary_v2.book_dictionary_release_v1'
            ) IS NULL
            """
        ),
        "이미 08_11 적재 테이블이 존재합니다. "
        "기존 적재 상태를 먼저 확인하세요."
    )

    check_count(
        cur,
        "SELECT count(*) FROM dictionary_v2.concept",
        EXPECTED["old_concepts"],
        "기존 개념"
    )

    check_count(
        cur,
        """
        SELECT count(*)
        FROM dictionary_v2.concept
        WHERE concept_status = 'SEED'
        """,
        EXPECTED["old_concepts"],
        "기존 SEED 개념"
    )

    check_count(
        cur,
        "SELECT count(*) FROM dictionary_v2.term",
        EXPECTED["old_concepts"],
        "기존 term"
    )

    check_count(
        cur,
        "SELECT count(*) FROM dictionary_v2.term_concept",
        EXPECTED["old_concepts"],
        "기존 term 매핑"
    )

    check_count(
        cur,
        "SELECT count(*) FROM dictionary_v2.concept_role_v3",
        EXPECTED["old_concepts"],
        "기존 역할"
    )

    check_count(
        cur,
        "SELECT count(*) FROM dictionary_v2.concept_relation_v3",
        EXPECTED["old_relations"],
        "기존 의미 관계"
    )

    check_count(
        cur,
        "SELECT count(*) FROM dictionary_v2.content_concept_v1",
        EXPECTED["movie_links"] + EXPECTED["tv_links"],
        "기존 작품-개념"
    )

    cur.execute("""
        SELECT
            content_type,
            count(*)
        FROM dictionary_v2.v_content_concept_catalogue_v1
        GROUP BY content_type
    """)

    before = dict(cur.fetchall())

    require(
        before.get("movie") == EXPECTED["movie_links"]
        and before.get("tv") == EXPECTED["tv_links"]
        and before.get("book") == 181904,
        "기존 통합 VIEW 상태 오류"
    )

    print("적재 전 통합 VIEW:", before)

    # 기존 ID 및 표현 조회

    cur.execute("""
        SELECT term_id, normalized_term
        FROM dictionary_v2.term
    """)

    old_terms = dict(cur.fetchall())

    old_labels = set(old_terms.values())

    cur.execute("""
        SELECT c.concept_id, r.search_role
        FROM dictionary_v2.concept c
        JOIN dictionary_v2.concept_role_v3 r
            USING (concept_id)
    """)

    old_roles = dict(cur.fetchall())

    node_to_concept = {

        nid: nid

        for nid in old_roles
    }

    new_term_ids = set()
    new_concept_ids = set()
    new_labels = set()

    for r in data["registry"]:

        tid = r["term_id"]
        cid = r["concept_id"]
        label = r["label"]

        require(
            label not in old_labels
            and label not in new_labels,
            f"신규 term 표현 충돌: {label}"
        )

        require(
            tid not in old_terms
            and tid not in new_term_ids,
            f"신규 term ID 충돌: {tid}"
        )

        require(
            cid not in old_roles
            and cid not in new_concept_ids,
            f"신규 concept ID 충돌: {cid}"
        )

        new_term_ids.add(tid)
        new_concept_ids.add(cid)
        new_labels.add(label)

        node_to_concept[
            r["candidate_node_id"]
        ] = cid

    for r in data["p0"]:

        label = r["keyword_normalized"]

        tid = term_id(label)

        target = r["target_node_id"]

        require(
            old_roles.get(target) == "TOPIC",
            f"P0 기존 역할 불일치: {label}"
        )

        require(
            label not in old_labels
            and label not in new_labels,
            f"P0 표현 충돌: {label}"
        )

        require(
            tid not in old_terms
            and tid not in new_term_ids,
            f"P0 term ID 충돌: {tid}"
        )

        new_term_ids.add(tid)
        new_labels.add(label)

    # P0 매핑이 실제 08_7 근거와 일치하는지 검증

    cur.execute("""
        SELECT
            keyword_normalized,
            candidate_concept_ids,
            role_hint
        FROM dictionary_v2.book_term_expansion_role_v1
        WHERE processing_queue =
            'EXISTING_MAPPING_CANDIDATE'
          AND role_rule_version =
            'book-expansion-role-v1'
    """)

    p0_db = {

        label: (ids, role)

        for label, ids, role in cur
    }

    for r in data["p0"]:

        label = r["keyword_normalized"]

        require(
            label in p0_db,
            f"P0 근거 없음: {label}"
        )

        ids, role = p0_db[label]

        require(
            list(ids or []) == [r["target_node_id"]]
            and role == "TOPIC",
            f"P0 매핑 근거 변경: {label}"
        )

    # 기존 의미 관계 서비스 규모 기록

    before_general = scalar(
        cur,
        """
        SELECT count(*)
        FROM dictionary_v2.concept_relation_service_v1
        WHERE general_traversal_eligible
        """
    )

    print("기존 ID 및 P0 충돌 검사: PASS")

    return node_to_concept, before_general


# =====================================================
# 05. 도서 전용 테이블 생성
# =====================================================

DDL = """
CREATE TABLE dictionary_v2.book_dictionary_release_v1 (

    run_id text PRIMARY KEY,

    rule_version text NOT NULL,

    relation_policy text NOT NULL,

    manifest_sha256 text NOT NULL,

    manifest jsonb NOT NULL,

    created_at timestamptz NOT NULL DEFAULT now()
);


CREATE TABLE dictionary_v2.book_concept_registry_v1 (

    concept_id text PRIMARY KEY
        REFERENCES dictionary_v2.concept(concept_id),

    candidate_node_id text NOT NULL UNIQUE,

    term_id text NOT NULL UNIQUE
        REFERENCES dictionary_v2.term(term_id),

    source text NOT NULL,

    search_role text NOT NULL
        CHECK (search_role = 'TOPIC'),

    original_role_hint text NOT NULL,

    role_status text NOT NULL
        CHECK (role_status = 'PROVISIONAL'),

    short_term_risk boolean NOT NULL,

    selected_work_links bigint NOT NULL
        CHECK (selected_work_links > 0),

    rule_version text NOT NULL,

    run_id text NOT NULL
        REFERENCES dictionary_v2.book_dictionary_release_v1(run_id),

    evidence jsonb NOT NULL,

    created_at timestamptz NOT NULL DEFAULT now()
);


CREATE TABLE dictionary_v2.book_term_mapping_v1 (

    term_id text PRIMARY KEY
        REFERENCES dictionary_v2.term(term_id),

    concept_id text NOT NULL
        REFERENCES dictionary_v2.concept(concept_id),

    source text NOT NULL,

    mapping_method text NOT NULL,

    mapping_status text NOT NULL
        CHECK (mapping_status = 'PROVISIONAL'),

    rule_version text NOT NULL,

    run_id text NOT NULL
        REFERENCES dictionary_v2.book_dictionary_release_v1(run_id),

    evidence jsonb NOT NULL
);


CREATE TABLE dictionary_v2.book_concept_candidate_audit_v1 (

    keyword_normalized text PRIMARY KEY,

    decision text NOT NULL,

    rule_version text NOT NULL,

    run_id text NOT NULL,

    payload jsonb NOT NULL
);


CREATE TABLE dictionary_v2.book_concept_link_audit_v1 (

    content_id bigint NOT NULL
        REFERENCES public.content(content_id),

    node_id text NOT NULL,

    decision text NOT NULL,

    rule_version text NOT NULL,

    run_id text NOT NULL,

    payload jsonb NOT NULL,

    PRIMARY KEY (content_id, node_id)
);


CREATE TABLE dictionary_v2.book_content_concept_v3 (

    content_id bigint NOT NULL
        REFERENCES public.content(content_id),

    concept_id text NOT NULL
        REFERENCES dictionary_v2.concept(concept_id),

    source text NOT NULL,

    relation_status text NOT NULL
        CHECK (relation_status = 'PROVISIONAL'),

    source_weight numeric,

    isbn_count bigint NOT NULL
        CHECK (isbn_count >= 0),

    keyword_count bigint NOT NULL
        CHECK (keyword_count > 0),

    document_frequency bigint NOT NULL,

    df_ratio numeric NOT NULL
        CHECK (df_ratio >= 0 AND df_ratio < 0.05),

    topic_rank bigint NOT NULL
        CHECK (topic_rank BETWEEN 1 AND 10),

    general_traversal_eligible boolean NOT NULL,

    setting_filter_eligible boolean NOT NULL,

    keyword_rule_version text NOT NULL,

    rule_version text NOT NULL,

    run_id text NOT NULL
        REFERENCES dictionary_v2.book_dictionary_release_v1(run_id),

    evidence jsonb NOT NULL,

    PRIMARY KEY (content_id, concept_id),

    UNIQUE (content_id, topic_rank)
);


CREATE INDEX idx_book_cc_v3_concept
    ON dictionary_v2.book_content_concept_v3(
        concept_id,
        content_id
    );


CREATE TABLE dictionary_v2.book_concept_relation_v1 (

    concept_a text COLLATE "C" NOT NULL
        REFERENCES dictionary_v2.concept(concept_id),

    concept_b text COLLATE "C" NOT NULL
        REFERENCES dictionary_v2.concept(concept_id),

    relation_type text NOT NULL
        CHECK (relation_type = 'RELATED_CO_TOPIC'),

    relation_status text NOT NULL
        CHECK (relation_status = 'PROVISIONAL'),

    weight numeric NOT NULL
        CHECK (weight > 0 AND weight <= 1),

    max_similarity double precision NOT NULL,

    mutual_rank integer,

    co_occurrence_works bigint NOT NULL
        CHECK (co_occurrence_works >= 2),

    dice double precision NOT NULL,

    lift double precision NOT NULL
        CHECK (lift >= 2),

    overlap_coefficient double precision NOT NULL,

    ce_score_mean double precision NOT NULL,

    source text NOT NULL,

    general_traversal_eligible boolean NOT NULL,

    rule_version text NOT NULL,

    run_id text NOT NULL
        REFERENCES dictionary_v2.book_dictionary_release_v1(run_id),

    evidence jsonb NOT NULL,

    created_at timestamptz NOT NULL DEFAULT now(),

    PRIMARY KEY (concept_a, concept_b),

    CHECK (concept_a < concept_b)
);


CREATE INDEX idx_book_relation_v1_b
    ON dictionary_v2.book_concept_relation_v1(concept_b);


CREATE TABLE dictionary_v2.book_hierarchy_candidate_v1 (

    narrower_node_id text NOT NULL,

    broader_node_id text NOT NULL,

    narrower_concept_id text
        REFERENCES dictionary_v2.concept(concept_id),

    broader_concept_id text
        REFERENCES dictionary_v2.concept(concept_id),

    relation_type text NOT NULL
        CHECK (relation_type = 'BROADER'),

    relation_status text NOT NULL
        CHECK (relation_status = 'PROVISIONAL'),

    endpoints_active boolean NOT NULL,

    relation_accepted boolean NOT NULL DEFAULT false
        CHECK (NOT relation_accepted),

    graph_export_eligible boolean NOT NULL DEFAULT false
        CHECK (NOT graph_export_eligible),

    source text NOT NULL,

    rule_version text NOT NULL,

    run_id text NOT NULL
        REFERENCES dictionary_v2.book_dictionary_release_v1(run_id),

    evidence jsonb NOT NULL,

    PRIMARY KEY (
        narrower_node_id,
        broader_node_id
    ),

    CHECK (narrower_node_id <> broader_node_id),

    CHECK (
        endpoints_active = (
            narrower_concept_id IS NOT NULL
            AND broader_concept_id IS NOT NULL
        )
    )
);


CREATE TABLE dictionary_v2.book_broad_concept_v1 (

    concept_id text PRIMARY KEY
        REFERENCES dictionary_v2.concept(concept_id),

    book_df bigint NOT NULL,

    df_ratio numeric NOT NULL
        CHECK (df_ratio >= 0.05),

    general_traversal_eligible boolean NOT NULL
        CHECK (NOT general_traversal_eligible),

    rule_version text NOT NULL,

    run_id text NOT NULL
        REFERENCES dictionary_v2.book_dictionary_release_v1(run_id),

    evidence jsonb NOT NULL
);
"""


# =====================================================
# 06. 공통 term / concept / mapping 적재
# =====================================================

def insert_dictionary(cur, data):

    cur.execute(DDL)

    cur.execute("""
        INSERT INTO dictionary_v2.book_dictionary_release_v1 (
            run_id,
            rule_version,
            relation_policy,
            manifest_sha256,
            manifest
        )
        VALUES (%s, %s, %s, %s, %s)
    """, (

        RUN_ID,

        RULE_VERSION,

        RELATION_POLICY,

        sha256_file(INPUT_DIR / "manifest.json"),

        Jsonb(data["manifest"]),
    ))

    registry = data["registry"]

    p0 = data["p0"]

    new_terms = [

        (r["term_id"], r["label"])

        for r in registry
    ]

    new_terms.extend(

        (
            term_id(r["keyword_normalized"]),
            r["keyword_normalized"],
        )

        for r in p0
    )

    copy_rows(

        cur,

        "dictionary_v2.term",

        (
            "term_id",
            "normalized_term",
        ),

        new_terms,
    )

    copy_rows(

        cur,

        "dictionary_v2.concept",

        (
            "concept_id",
            "concept_label",
            "concept_type",
            "concept_status",
            "seed_term_id",
        ),

        (
            (
                r["concept_id"],
                r["label"],
                "UNCLASSIFIED",
                "CANDIDATE",
                r["term_id"],
            )

            for r in registry
        ),
    )

    mappings = [

        (
            r["term_id"],
            r["concept_id"],
            "BOOK_EXPANSION_1TO1",
            "PROVISIONAL",
        )

        for r in registry
    ]

    mappings.extend(

        (
            term_id(r["keyword_normalized"]),
            r["target_node_id"],
            "BOOK_COMPACT_MAPPING",
            "PROVISIONAL",
        )

        for r in p0
    )

    copy_rows(

        cur,

        "dictionary_v2.term_concept",

        (
            "term_id",
            "concept_id",
            "mapping_method",
            "mapping_status",
        ),

        mappings,
    )

    # 신규 concept 출처 및 역할 근거

    copy_rows(

        cur,

        "dictionary_v2.book_concept_registry_v1",

        (
            "concept_id",
            "candidate_node_id",
            "term_id",
            "source",
            "search_role",
            "original_role_hint",
            "role_status",
            "short_term_risk",
            "selected_work_links",
            "rule_version",
            "run_id",
            "evidence",
        ),

        (
            (
                r["concept_id"],
                r["candidate_node_id"],
                r["term_id"],
                SOURCE,
                "TOPIC",
                r["decision"]["original_role_hint"],
                "PROVISIONAL",
                len(r["label"].strip()) == 1,
                int(
                    r["decision"]["selected_work_links"]
                ),
                RULE_VERSION,
                RUN_ID,
                Jsonb(r["decision"]),
            )

            for r in registry
        ),
    )

    mapping_evidence = [

        (
            r["term_id"],
            r["concept_id"],
            SOURCE,
            "BOOK_EXPANSION_1TO1",
            "PROVISIONAL",
            RULE_VERSION,
            RUN_ID,
            Jsonb(r["decision"]),
        )

        for r in registry
    ]

    mapping_evidence.extend(

        (
            term_id(r["keyword_normalized"]),
            r["target_node_id"],
            SOURCE,
            "BOOK_COMPACT_MAPPING",
            "PROVISIONAL",
            RULE_VERSION,
            RUN_ID,
            Jsonb(r),
        )

        for r in p0
    )

    copy_rows(

        cur,

        "dictionary_v2.book_term_mapping_v1",

        (
            "term_id",
            "concept_id",
            "source",
            "mapping_method",
            "mapping_status",
            "rule_version",
            "run_id",
            "evidence",
        ),

        mapping_evidence,
    )


# =====================================================
# 07. 전체 선정 및 보류 근거 적재
# =====================================================

def insert_audit(cur, data):

    copy_rows(

        cur,

        "dictionary_v2.book_concept_candidate_audit_v1",

        (
            "keyword_normalized",
            "decision",
            "rule_version",
            "run_id",
            "payload",
        ),

        (
            (
                r["keyword_normalized"],
                r["concept_decision"],
                RULE_VERSION,
                RUN_ID,
                Jsonb(r),
            )

            for r in data["decisions"]
        ),
    )

    # 큰 CSV는 한 행씩 읽으며 COPY

    def link_rows():

        with (
            INPUT_DIR / "book_concept_decisions.csv"
        ).open(
            encoding="utf-8", newline=""
        ) as f:

            for r in csv.DictReader(f):

                require(
                    r["rule_version"] == RULE_VERSION,
                    "작품 관계 근거 버전 오류"
                )

                yield (

                    int(r["content_id"]),

                    r["node_id"],

                    r["decision"],

                    RULE_VERSION,

                    RUN_ID,

                    Jsonb(r),
                )

    count = copy_rows(

        cur,

        "dictionary_v2.book_concept_link_audit_v1",

        (
            "content_id",
            "node_id",
            "decision",
            "rule_version",
            "run_id",
            "payload",
        ),

        link_rows(),
    )

    require(
        count == EXPECTED["link_decisions"],
        "전체 작품 관계 결정 행 수 오류"
    )


# =====================================================
# 08. 최종 도서-개념 관계 적재
# =====================================================

def insert_book_links(cur, data, node_to_concept):

    broad_ids = {
        r["node_id"] for r in data["broad"]
    }

    def rows():

        for r in data["book_rows"]:

            nid = r["node_id"]

            require(
                nid in node_to_concept
                and nid not in broad_ids,
                "최종 작품 관계 끝점 오류"
            )

            cid = node_to_concept[nid]

            keyword_ids = json.loads(
                r["keyword_ids"]
            )

            isbns = json.loads(
                r["source_isbns"]
            )

            require(
                len(set(keyword_ids))
                == int(r["keyword_count"]),
                "키워드 근거 수 불일치"
            )

            require(
                len(set(isbns))
                == int(r["isbn_count"]),
                "ISBN 근거 수 불일치"
            )

            yield (

                int(r["content_id"]),

                cid,

                SOURCE,

                "PROVISIONAL",

                nullable(r["source_weight"]),

                int(r["isbn_count"]),

                int(r["keyword_count"]),

                int(r["document_frequency"]),

                r["df_ratio"],

                int(r["topic_rank"]),

                True,

                False,

                "book-keyword-filter-v2",

                RULE_VERSION,

                RUN_ID,

                Jsonb(r),
            )

    copy_rows(

        cur,

        "dictionary_v2.book_content_concept_v3",

        (
            "content_id",
            "concept_id",
            "source",
            "relation_status",
            "source_weight",
            "isbn_count",
            "keyword_count",
            "document_frequency",
            "df_ratio",
            "topic_rank",
            "general_traversal_eligible",
            "setting_filter_eligible",
            "keyword_rule_version",
            "rule_version",
            "run_id",
            "evidence",
        ),

        rows(),
    )


# =====================================================
# 09. 신규 의미 관계 및 계층 후보 적재
# =====================================================

def insert_relations(cur, data, node_to_concept):

    broad_ids = {
        r["node_id"] for r in data["broad"]
    }

    def semantic_rows():

        for r in data["relations"]:

            a = r["concept_a"]
            b = r["concept_b"]

            require(
                a in node_to_concept
                and b in node_to_concept,
                "신규 의미 관계 끝점 없음"
            )

            require(
                a not in broad_ids
                and b not in broad_ids,
                "BROAD 관계 적재 위험"
            )

            require(
                r["proposed_relation_type"]
                == "RELATED_CO_TOPIC"
                and r["selected_for_integration"] == "1"
                and r["relation_accepted"] == "0"
                and r["graph_export_eligible"] == "0",
                "신규 의미 관계 상태 오류"
            )

            require(
                r["node_type_a"] == "BOOK_CANDIDATE"
                or r["node_type_b"] == "BOOK_CANDIDATE",
                "기존-기존 관계 중복 위험"
            )

            cid_a, cid_b = sorted((

                node_to_concept[a],

                node_to_concept[b],
            ))

            require(
                cid_a != cid_b,
                "신규 의미 자기 연결"
            )

            yield (

                cid_a,

                cid_b,

                "RELATED_CO_TOPIC",

                "PROVISIONAL",

                r["proposed_weight"],

                float(r["max_similarity"]),

                integer(r["mutual_rank"]),

                int(r["co_occurrence_works"]),

                float(r["dice"]),

                float(r["lift"]),

                float(r["overlap_coefficient"]),

                float(r["ce_score_mean"]),

                SOURCE,

                True,

                RELATION_POLICY,

                RUN_ID,

                Jsonb(r),
            )

    copy_rows(

        cur,

        "dictionary_v2.book_concept_relation_v1",

        (
            "concept_a",
            "concept_b",
            "relation_type",
            "relation_status",
            "weight",
            "max_similarity",
            "mutual_rank",
            "co_occurrence_works",
            "dice",
            "lift",
            "overlap_coefficient",
            "ce_score_mean",
            "source",
            "general_traversal_eligible",
            "rule_version",
            "run_id",
            "evidence",
        ),

        semantic_rows(),
    )

    def hierarchy_rows():

        active_count = 0

        for r in data["hierarchy"]:

            narrower = r["narrower_node_id"]

            broader = r["broader_node_id"]

            narrow_cid = node_to_concept.get(
                narrower
            )

            broad_cid = node_to_concept.get(
                broader
            )

            active = (
                narrow_cid is not None
                and broad_cid is not None
            )

            require(
                active
                == (r["hierarchy_endpoints_active"] == "1"),
                "계층 관계 활성 끝점 불일치"
            )

            require(
                r["hierarchy_candidate_type"] == "BROADER"
                and r["hierarchy_relation_accepted"] == "0"
                and r["hierarchy_graph_export_eligible"] == "0",
                "계층 관계 상태 오류"
            )

            active_count += int(active)

            yield (

                narrower,

                broader,

                narrow_cid,

                broad_cid,

                "BROADER",

                "PROVISIONAL",

                active,

                False,

                False,

                SOURCE,

                RELATION_POLICY,

                RUN_ID,

                Jsonb(r),
            )

        require(
            active_count
            == EXPECTED["active_hierarchy_candidates"],
            "활성 계층 후보 수 불일치"
        )

    copy_rows(

        cur,

        "dictionary_v2.book_hierarchy_candidate_v1",

        (
            "narrower_node_id",
            "broader_node_id",
            "narrower_concept_id",
            "broader_concept_id",
            "relation_type",
            "relation_status",
            "endpoints_active",
            "relation_accepted",
            "graph_export_eligible",
            "source",
            "rule_version",
            "run_id",
            "evidence",
        ),

        hierarchy_rows(),
    )

    copy_rows(

        cur,

        "dictionary_v2.book_broad_concept_v1",

        (
            "concept_id",
            "book_df",
            "df_ratio",
            "general_traversal_eligible",
            "rule_version",
            "run_id",
            "evidence",
        ),

        (
            (
                node_to_concept[r["node_id"]],
                int(r["book_df"]),
                str(r["df_ratio"]),
                False,
                RULE_VERSION,
                RUN_ID,
                Jsonb(r),
            )

            for r in data["broad"]
        ),
    )


# =====================================================
# 10. 통합 역할 및 서비스 VIEW
#
# 기존 역할·관계 테이블은 수정하지 않는다.
# =====================================================

VIEW_SQL = """
CREATE VIEW dictionary_v2.v_concept_role_catalogue_v1 AS

SELECT
    concept_id,
    search_role,
    role_basis,
    matched_rule,
    rule_version,
    short_term_risk,
    created_at

FROM dictionary_v2.concept_role_v3

UNION ALL

SELECT
    concept_id,
    search_role,
    evidence->>'concept_decision' AS role_basis,
    'BOOK_EXPANSION'::text AS matched_rule,
    rule_version,
    short_term_risk,
    created_at

FROM dictionary_v2.book_concept_registry_v1;


-- -----------------------------------------------------
-- 기존 08_4 도서 서비스 VIEW 교체
-- 컬럼 이름 및 순서, 타입은 기존과 동일
-- -----------------------------------------------------

CREATE OR REPLACE VIEW
    dictionary_v2.book_concept_service_v1 AS

SELECT

    s.content_id,

    s.concept_id,

    c.content_type,

    k.concept_label,

    k.concept_type,

    r.search_role,

    r.short_term_risk,

    s.source,

    s.relation_status,

    s.source_weight,

    s.isbn_count,

    s.keyword_count,

    s.document_frequency,

    s.df_ratio,

    s.topic_rank,

    s.general_traversal_eligible,

    s.setting_filter_eligible,

    s.keyword_rule_version,

    s.rule_version

FROM dictionary_v2.book_content_concept_v3 s

JOIN public.content c
    USING (content_id)

JOIN dictionary_v2.concept k
    USING (concept_id)

JOIN dictionary_v2.v_concept_role_catalogue_v1 r
    USING (concept_id)

WHERE c.content_type = 'book'

  AND c.merge_status = 'ACTIVE'

  AND k.concept_status IN ('SEED', 'CANDIDATE')

  AND r.search_role = 'TOPIC'

  AND s.rule_version = 'book-concept-reselection-v3'

  AND s.general_traversal_eligible

  AND NOT s.setting_filter_eligible

  AND s.topic_rank BETWEEN 1 AND 10

  AND s.df_ratio < 0.05;


-- -----------------------------------------------------
-- 기존 영화·드라마 + 최종 도서 통합 VIEW
-- -----------------------------------------------------

CREATE OR REPLACE VIEW
    dictionary_v2.v_content_concept_catalogue_v1 AS

SELECT

    cc.content_id,

    cc.concept_id,

    c.content_type,

    k.concept_label,

    k.concept_type,

    r.search_role,

    r.short_term_risk,

    'keyword_dictionary'::text AS source,

    'PROVISIONAL'::text AS relation_status,

    'content_concept_v1'::text AS source_layer,

    NULL::numeric AS source_weight,

    NULL::bigint AS isbn_count,

    NULL::bigint AS document_frequency,

    NULL::numeric AS df_ratio,

    NULL::bigint AS topic_rank,

    r.search_role = 'TOPIC'
        AS general_traversal_eligible,

    false AS setting_filter_eligible

FROM dictionary_v2.content_concept_v1 cc

JOIN public.content c
    USING (content_id)

JOIN dictionary_v2.concept k
    USING (concept_id)

JOIN dictionary_v2.concept_role_v3 r
    USING (concept_id)

WHERE c.content_type IN ('movie', 'tv')

  AND c.merge_status = 'ACTIVE'

UNION ALL

SELECT

    b.content_id,

    b.concept_id,

    b.content_type,

    b.concept_label,

    b.concept_type,

    b.search_role,

    b.short_term_risk,

    b.source,

    b.relation_status,

    'book_content_concept_v3'::text AS source_layer,

    b.source_weight,

    b.isbn_count,

    b.document_frequency,

    b.df_ratio,

    b.topic_rank,

    b.general_traversal_eligible,

    b.setting_filter_eligible

FROM dictionary_v2.book_concept_service_v1 b;


-- -----------------------------------------------------
-- 기존 의미 관계 정책 + 신규 도서 관계
--
-- v1은 변경하지 않고 v2 통합 VIEW를 새로 생성
-- -----------------------------------------------------

CREATE VIEW dictionary_v2.concept_relation_service_v2 AS

SELECT

    r.*,

    'concept_relation_v3'::text AS source_layer,

    'keyword_dictionary'::text AS source,

    'PROVISIONAL'::text AS relation_status

FROM dictionary_v2.concept_relation_service_v1 r

UNION ALL

SELECT

    b.concept_a,

    b.concept_b,

    'BOOK_CO_TOPIC'::text AS rule_id,

    b.weight,

    b.max_similarity,

    false AS has_cross,

    b.mutual_rank,

    ra.search_role AS role_a,

    rb.search_role AS role_b,

    'TOPIC_TOPIC'::text AS role_group,

    'GENERAL'::text AS usage_scope,

    (
        COALESCE(ra.short_term_risk, false)
        OR COALESCE(rb.short_term_risk, false)
    ) AS short_term_risk,

    b.relation_type,

    b.rule_version,

    b.created_at,

    0::bigint AS wikidata_evidence_count,

    ARRAY[]::text[] AS wikidata_shared_qids,

    'NONE'::text AS wikidata_support_status,

    NULL::text AS temporal_relation,

    false AS block_direct_temporal_hop,

    false AS temporal_traversal_eligible,

    b.general_traversal_eligible,

    'book_concept_relation_v1'::text AS source_layer,

    b.source,

    b.relation_status

FROM dictionary_v2.book_concept_relation_v1 b

JOIN dictionary_v2.v_concept_role_catalogue_v1 ra
    ON ra.concept_id = b.concept_a

JOIN dictionary_v2.v_concept_role_catalogue_v1 rb
    ON rb.concept_id = b.concept_b

WHERE ra.search_role = 'TOPIC'

  AND rb.search_role = 'TOPIC'

  AND b.general_traversal_eligible

  AND NOT EXISTS (

      SELECT 1

      FROM dictionary_v2.book_broad_concept_v1 x

      WHERE x.concept_id IN (
          b.concept_a,
          b.concept_b
      )
  );
"""


# =====================================================
# 11. 최종 정합성 검증
# =====================================================

def validate(cur, before_general):

    print("\n=== 사전 통합 정합성 검증 ===")

    checks = [

        (
            "dictionary_v2.concept",
            24773,
        ),

        (
            "dictionary_v2.term",
            24898,
        ),

        (
            "dictionary_v2.term_concept",
            24898,
        ),

        (
            "dictionary_v2.book_concept_registry_v1",
            5330,
        ),

        (
            "dictionary_v2.book_term_mapping_v1",
            5455,
        ),

        (
            "dictionary_v2.book_concept_candidate_audit_v1",
            128086,
        ),

        (
            "dictionary_v2.book_concept_link_audit_v1",
            438819,
        ),

        (
            "dictionary_v2.book_content_concept_v3",
            188582,
        ),

        (
            "dictionary_v2.book_concept_relation_v1",
            3507,
        ),

        (
            "dictionary_v2.book_hierarchy_candidate_v1",
            180,
        ),

        (
            "dictionary_v2.book_broad_concept_v1",
            60,
        ),

        (
            "dictionary_v2.concept_role_v3",
            19443,
        ),

        (
            "dictionary_v2.v_concept_role_catalogue_v1",
            24773,
        ),

        (
            "dictionary_v2.concept_relation_v3",
            40640,
        ),

        (
            "dictionary_v2.content_concept_v1",
            124910,
        ),

        (
            "dictionary_v2.book_concept_service_v1",
            188582,
        ),

        (
            "dictionary_v2.v_content_concept_catalogue_v1",
            313492,
        ),

        (
            "dictionary_v2.concept_relation_service_v2",
            44147,
        ),
    ]

    for table, expected in checks:

        check_count(
            cur,
            f"SELECT count(*) FROM {table}",
            expected,
            table,
        )

    check_count(
        cur,
        """
        SELECT count(*)
        FROM dictionary_v2.concept
        WHERE concept_status = 'SEED'
        """,
        19443,
        "기존 SEED 보존"
    )

    check_count(
        cur,
        """
        SELECT count(*)
        FROM dictionary_v2.concept
        WHERE concept_status = 'CANDIDATE'
        """,
        5330,
        "신규 CANDIDATE"
    )

    check_count(
        cur,
        """
        SELECT count(*)
        FROM dictionary_v2.book_concept_selection_v2
        WHERE decision = 'SELECTED'
          AND rule_version = 'book-concept-selection-v2'
        """,
        181904,
        "기존 도서 선정 이력 보존"
    )

    check_count(
        cur,
        """
        SELECT count(*)
        FROM dictionary_v2.book_hierarchy_candidate_v1
        WHERE endpoints_active
        """,
        161,
        "활성 BROADER 후보"
    )

    check_count(
        cur,
        """
        SELECT count(*)
        FROM dictionary_v2.book_hierarchy_candidate_v1
        WHERE graph_export_eligible
           OR relation_accepted
        """,
        0,
        "BROADER 자동 확정 및 노출 없음"
    )

    check_count(
        cur,
        """
        SELECT count(DISTINCT content_id)
        FROM dictionary_v2.book_content_concept_v3
        """,
        19242,
        "연결된 도서"
    )

    check_count(
        cur,
        """
        SELECT count(*)
        FROM dictionary_v2.book_content_concept_v3 b
        JOIN dictionary_v2.book_concept_registry_v1 r
            USING (concept_id)
        """,
        43124,
        "신규 개념 도서 연결"
    )

    check_count(
        cur,
        """
        SELECT count(*)
        FROM dictionary_v2.book_content_concept_v3 b
        JOIN dictionary_v2.concept c USING (concept_id)
        WHERE c.concept_status = 'SEED'
        """,
        145458,
        "기존 개념 도서 연결"
    )

    check_count(
        cur,
        """
        SELECT count(*)
        FROM dictionary_v2.book_content_concept_v3 b
        JOIN public.content c USING (content_id)
        WHERE c.content_type <> 'book'
           OR c.merge_status <> 'ACTIVE'
        """,
        0,
        "비활성 및 타매체 관계 없음"
    )

    check_count(
        cur,
        """
        SELECT count(*)
        FROM dictionary_v2.book_content_concept_v3 b
        JOIN dictionary_v2.book_broad_concept_v1 x
            USING (concept_id)
        """,
        0,
        "BROAD 작품 연결 차단"
    )

    check_count(
        cur,
        """
        SELECT count(*)
        FROM dictionary_v2.book_concept_relation_v1 r
        WHERE EXISTS (

            SELECT 1
            FROM dictionary_v2.book_broad_concept_v1 b
            WHERE b.concept_id IN (
                r.concept_a,
                r.concept_b
            )
        )
        """,
        0,
        "신규 BROAD 의미 관계 차단"
    )

    # 작품별 최대 10개, 순위 연속성

    check_count(
        cur,
        """
        SELECT count(*)
        FROM (

            SELECT content_id

            FROM dictionary_v2.book_content_concept_v3

            GROUP BY content_id

            HAVING count(*) > 10

                OR min(topic_rank) <> 1

                OR max(topic_rank) <> count(*)

        ) bad
        """,
        0,
        "작품별 Top-10 정합성"
    )

    # term이 다중 개념에 매핑되지 않았는지 확인

    check_count(
        cur,
        """
        SELECT count(*)
        FROM (

            SELECT term_id

            FROM dictionary_v2.term_concept

            GROUP BY term_id

            HAVING count(*) <> 1

        ) bad
        """,
        0,
        "term 매핑 중복 없음"
    )

    # 신규 개념에 실제 작품 연결이 존재하는지

    check_count(
        cur,
        """
        SELECT count(*)
        FROM dictionary_v2.book_concept_registry_v1 r
        LEFT JOIN (

            SELECT concept_id, count(*) AS actual_links

            FROM dictionary_v2.book_content_concept_v3

            GROUP BY concept_id

        ) b USING (concept_id)

        WHERE COALESCE(b.actual_links, 0)
            <> r.selected_work_links
        """,
        0,
        "신규 개념별 작품 수 일치"
    )

    # 최종 선정 파일과 전체 결정 파일 일치

    check_count(
        cur,
        """
        SELECT count(*)

        FROM dictionary_v2.book_content_concept_v3 b

        LEFT JOIN dictionary_v2.book_concept_link_audit_v1 a

            ON a.content_id = b.content_id

           AND a.node_id = b.evidence->>'node_id'

        WHERE a.content_id IS NULL

           OR a.decision <> 'SELECTED'

           OR a.payload <> b.evidence
        """,
        0,
        "선정 파일 및 전체 결정 파일 일치"
    )

    check_count(
        cur,
        """
        SELECT count(*)
        FROM dictionary_v2.book_concept_link_audit_v1
        WHERE decision = 'SELECTED'
        """,
        188582,
        "전체 결정 파일 선정 수 일치"
    )

    # 원본 키워드 근거 및 작품 소유 관계 검증

    check_count(
        cur,
        """
        SELECT count(*)

        FROM dictionary_v2.book_content_concept_v3 b

        CROSS JOIN LATERAL jsonb_array_elements_text(
            (b.evidence->>'keyword_ids')::jsonb
        ) AS k(keyword_id)

        LEFT JOIN public.content_keyword ck

            ON ck.keyword_id = k.keyword_id::bigint

           AND ck.content_id = b.content_id

           AND ck.source_name = 'data4library'

        LEFT JOIN
            dictionary_v2.book_keyword_expansion_decision_v1 d

            ON d.keyword_id = k.keyword_id::bigint

           AND d.content_id = b.content_id

           AND d.decision = 'KEEP_CANDIDATE'

           AND d.expansion_rule_version =
               'book-expansion-decision-v1'

        WHERE ck.keyword_id IS NULL

           OR d.keyword_id IS NULL
        """,
        0,
        "원본 키워드 근거 정합성"
    )

    # 기존 및 신규 의미 관계 중복

    check_count(
        cur,
        """
        SELECT count(*)
        FROM (

            SELECT
                LEAST(concept_a, concept_b),
                GREATEST(concept_a, concept_b)

            FROM dictionary_v2.concept_relation_service_v2

            GROUP BY 1, 2

            HAVING count(*) > 1

        ) bad
        """,
        0,
        "통합 의미 관계 중복 없음"
    )

    check_count(
        cur,
        """
        SELECT count(*)
        FROM dictionary_v2.concept_relation_service_v1
        WHERE general_traversal_eligible
        """,
        before_general,
        "기존 의미 관계 서비스 정책 보존"
    )

    check_count(
        cur,
        """
        SELECT count(*)
        FROM dictionary_v2.concept_relation_service_v2
        WHERE general_traversal_eligible
        """,
        before_general + 3507,
        "통합 일반 의미 관계"
    )

    # 매체별 작품-개념 연결 수

    cur.execute("""
        SELECT
            content_type,
            count(*),
            count(DISTINCT content_id),
            count(DISTINCT concept_id)

        FROM dictionary_v2.v_content_concept_catalogue_v1

        GROUP BY content_type

        ORDER BY content_type
    """)

    print("\n=== 매체별 통합 작품-개념 관계 ===")

    media_counts = {}

    for media, links, works, concepts in cur:

        media_counts[media] = links

        print(

            f"{media:8s} | "

            f"links={links:,} | "

            f"works={works:,} | "

            f"concepts={concepts:,}"
        )

    require(
        media_counts == {
            "movie": 112826,
            "tv": 12084,
            "book": 188582,
        },
        "매체별 관계 수 불일치"
    )

    # 영화·드라마 원본 작품 관계와 VIEW 비교

    check_count(
        cur,
        """
        SELECT count(*)
        FROM (

            SELECT content_id, concept_id

            FROM dictionary_v2.content_concept_v1

            EXCEPT

            SELECT content_id, concept_id

            FROM dictionary_v2.v_content_concept_catalogue_v1

            WHERE content_type IN ('movie', 'tv')

        ) missing
        """,
        0,
        "영화·드라마 개별 관계 보존"
    )

    # 기존 관계와 신규 관계 출처 구분

    cur.execute("""
        SELECT

            source_layer,

            relation_status,

            count(*),

            count(*) FILTER (
                WHERE general_traversal_eligible
            )

        FROM dictionary_v2.concept_relation_service_v2

        GROUP BY 1, 2

        ORDER BY 1, 2
    """)

    print("\n=== 의미 관계 출처별 통합 결과 ===")

    for row in cur:

        print(row)

    # 대표 신규 의미 관계 확인

    cur.execute("""
        SELECT

            a.concept_label,

            b.concept_label,

            r.relation_type,

            r.co_occurrence_works,

            r.relation_status

        FROM dictionary_v2.book_concept_relation_v1 r

        JOIN dictionary_v2.concept a
            ON a.concept_id = r.concept_a

        JOIN dictionary_v2.concept b
            ON b.concept_id = r.concept_b

        WHERE

            (
                a.concept_label = '전체주의'
                AND b.concept_label = '독재'
            )

            OR

            (
                b.concept_label = '전체주의'
                AND a.concept_label = '독재'
            )

            OR

            (
                a.concept_label = '스토아철학'
                AND b.concept_label = '철학'
            )

            OR

            (
                b.concept_label = '스토아철학'
                AND a.concept_label = '철학'
            )

            OR

            (
                a.concept_label = '양자컴퓨터'
                AND b.concept_label = '양자역학'
            )

            OR

            (
                b.concept_label = '양자컴퓨터'
                AND a.concept_label = '양자역학'
            )
    """)

    probes = cur.fetchall()

    require(
        len(probes) == 3,
        "대표 의미 관계 누락"
    )

    print("\n=== 대표 신규 의미 관계 ===")

    for row in probes:

        print(row)

    print("\n전체 통합 정합성 검증: PASS")


# =====================================================
# 12. 전체 실행
# =====================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--commit",
        action="store_true",
        help="실제 PostgreSQL 반영",
    )

    args = parser.parse_args()

    data = load_inputs()

    print(
        "\n실행 모드:",
        "COMMIT" if args.commit else "DRY_RUN"
    )

    conn = psycopg.connect(DB_URL)

    try:

        with conn.cursor() as cur:

            cur.execute("""
                SET TRANSACTION
                    ISOLATION LEVEL REPEATABLE READ
            """)

            node_to_concept, before_general = (

                preflight(cur, data)
            )

            print("\n=== 공통 사전 적재 ===")

            insert_dictionary(cur, data)

            print("\n=== 결정 및 보류 근거 적재 ===")

            insert_audit(cur, data)

            print("\n=== 작품-개념 관계 적재 ===")

            insert_book_links(
                cur,
                data,
                node_to_concept,
            )

            print("\n=== 의미 관계 적재 ===")

            insert_relations(
                cur,
                data,
                node_to_concept,
            )

            print("\n=== 통합 서비스 VIEW 생성 ===")

            cur.execute(VIEW_SQL)

            validate(
                cur,
                before_general,
            )

            cur.execute("""
                ANALYZE dictionary_v2.term;
                ANALYZE dictionary_v2.concept;
                ANALYZE dictionary_v2.term_concept;
                ANALYZE dictionary_v2.book_content_concept_v3;
                ANALYZE dictionary_v2.book_concept_relation_v1;
                ANALYZE dictionary_v2.book_concept_link_audit_v1;
            """)

        if args.commit:

            conn.commit()

            print("\n=== STEP 08_11 COMMIT 완료 ===")

            print("PostgreSQL 변경: YES")

        else:

            conn.rollback()

            print("\n=== STEP 08_11 DRY RUN 완료 ===")

            print("ROLLBACK 완료")

            print("PostgreSQL 변경: NO")

    except BaseException:

        conn.rollback()

        print("\n오류 발생: 전체 트랜잭션 ROLLBACK")

        raise

    finally:

        conn.close()


if __name__ == "__main__":

    main()