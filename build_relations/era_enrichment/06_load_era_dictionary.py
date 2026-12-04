
import os
import json
import argparse
import hashlib
import importlib

from pathlib import Path
from collections import Counter

import psycopg

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[2]

BASE = (
    ROOT
    / "data/enrichment/era_enrichment"
    / "05_era_dictionary_v1"
)

load_dotenv(ROOT / ".env")

builder = importlib.import_module(
    "build_relations.era_enrichment"
    ".05_build_era_dictionary"
)

VERSION = builder.VERSION


def require(condition, message):

    if not condition:
        raise RuntimeError(message)


def read_json(path):

    return json.loads(
        path.read_text(encoding="utf-8")
    )


def read_jsonl(path):

    with path.open(encoding="utf-8") as f:

        return [
            json.loads(line)
            for line in f
            if line.strip()
        ]


def sha256(path):

    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


# ==================================================
# 1. 입력 파일 및 manifest 검증
# ==================================================

def load_bundle(run_id):

    directory = BASE / run_id

    manifest = read_json(
        directory / "manifest.json"
    )

    require(
        manifest["run_id"] == run_id,
        "Run ID 불일치",
    )

    require(
        manifest["policy_version"] == VERSION,
        "정책 버전 불일치",
    )

    require(
        manifest["status"] == "SUCCESS",
        "완료되지 않은 구축 결과",
    )

    for name, expected in (
        manifest["output_hashes"].items()
    ):

        path = directory / name

        require(
            path.is_file(),
            f"파일 누락: {name}",
        )

        require(
            sha256(path) == expected,
            f"파일 해시 불일치: {name}",
        )

    summary = read_json(
        directory / "summary.json"
    )

    files = {
        "eras": "era_nodes.jsonl",
        "aliases": "era_aliases.jsonl",
        "concepts": "concept_era_links.jsonl",
        "settings": "setting_mapping.jsonl",
        "related": "related_era_candidates.jsonl",
        "changes": "role_changes.jsonl",
        "unresolved": "unresolved_concepts.jsonl",
        "impact": "b03_impact.jsonl",
        "differences": "source_differences.jsonl",
    }

    bundle = {
        key: read_jsonl(directory / name)
        for key, name in files.items()
    }

    expected_counts = {
        "eras": summary["era_count"],
        "aliases": summary["alias_count"],
        "concepts": summary["concept_era_link_count"],
        "settings": summary["setting_input_count"],
        "related": summary["related_era_candidate_count"],
        "changes": summary["role_change_count"],
        "unresolved": summary["unresolved_concept_count"],
        "impact": summary["b03_impact"]["affected_link_count"],
        "differences": summary["source_comparison"]["different_era_sets"],
    }

    for key, expected in expected_counts.items():

        require(
            len(bundle[key]) == expected,
            f"행 수 불일치: {key}",
        )

    require(
        Counter(
            row["proposed_mapping_status"]
            for row in bundle["settings"]
        ) == Counter(summary["setting_mapping_counts"]),
        "시대 매핑 상태 집계 불일치",
    )

    require(
        not bundle["impact"],
        "B03 영향 관계가 존재함",
    )

    require(
        summary["approved_wikidata_qids"] == 0,
        "예상하지 못한 Wikidata 승인 결과",
    )

    print("입력 파일 해시 검증: PASS")
    print("입력 파일 행 수 검증: PASS")

    return manifest, summary, bundle


# ==================================================
# 2. 현재 DB와 구축 시점 비교
# ==================================================

def verify_database_snapshot(
    conn,
    manifest,
):

    queries = {
        "concept_roles_v2": """
            SELECT
                c.concept_id,
                c.concept_label,
                r.search_role

            FROM dictionary_v2.concept c

            JOIN dictionary_v2.concept_role_v2 r
                USING (concept_id)

            ORDER BY c.concept_id
        """,

        "content_concepts": """
            SELECT DISTINCT
                content_id,
                concept_id

            FROM dictionary_v2.content_concept_v1

            ORDER BY content_id, concept_id
        """,

        "active_settings": """
            SELECT
                content_id,
                release_id,
                setting_id,
                run_id,
                original_label,
                normalized_label,
                role,
                evidence_source,
                evidence_quote,
                source_url,
                revision_id,
                validation_status,
                semantic_review_status,
                quote_valid,
                label_in_quote,
                mapping_status,
                era_code AS existing_era_code

            FROM enrichment.active_settings

            ORDER BY setting_id
        """,

        "b03_accepted_links": """
            SELECT
                c.candidate_id,
                c.topic_id,
                c.concept_id

            FROM enrichment.concept_link_decision d

            JOIN enrichment.topic_concept_candidate c
                ON c.candidate_id = d.candidate_id

            WHERE d.policy_id = 3
              AND d.status = 'ACCEPTED'

            ORDER BY c.candidate_id
        """,
    }

    expected = manifest["database_input_hashes"]

    for name, sql in queries.items():

        rows = conn.execute(sql).fetchall()

        require(
            builder.json_hash(rows)
            == expected[name],
            f"구축 이후 DB 변경 감지: {name}",
        )

        print(f"{name}: PASS")

    policy = conn.execute("""
        SELECT
            policy_id,
            role_version,
            selected_parameters

        FROM enrichment.concept_link_policy

        WHERE policy_id = 3
    """).fetchone()

    require(
        builder.json_hash(policy)
        == expected["b03_policy"],
        "B03 정책 변경 감지",
    )

    print("B03 policy: PASS")


# ==================================================
# 3. 서비스용 시대 사전 테이블
# ==================================================

DDL = """
CREATE TABLE dictionary_v2.era_build_v1 (
    build_id text PRIMARY KEY,

    policy_version text NOT NULL,

    manifest jsonb NOT NULL,
    summary jsonb NOT NULL,

    role_changes jsonb NOT NULL,
    unresolved_concepts jsonb NOT NULL,

    created_at timestamptz NOT NULL DEFAULT now()
);


CREATE TABLE dictionary_v2.era_node_v1 (
    era_code text PRIMARY KEY,

    canonical_label text NOT NULL,

    era_kind text NOT NULL
        CHECK (
            era_kind IN (
                'PERIOD', 'STATE', 'EVENT'
            )
        ),

    start_year integer,
    end_year_exclusive integer,

    precision text NOT NULL,

    parent_era_code text,

    interval_basis text,

    wikidata_qid text,

    build_id text NOT NULL
        REFERENCES dictionary_v2.era_build_v1(build_id),

    payload jsonb NOT NULL,

    CHECK (
        (
            start_year IS NULL
            AND end_year_exclusive IS NULL
        )
        OR
        (
            start_year IS NOT NULL
            AND end_year_exclusive IS NOT NULL
            AND start_year < end_year_exclusive
        )
    ),

    CHECK (
        parent_era_code IS DISTINCT FROM era_code
    ),

    CHECK (
        precision <> 'PARENT_ONLY'
        OR (
            parent_era_code IS NOT NULL
            AND start_year IS NULL
            AND end_year_exclusive IS NULL
        )
    ),

    FOREIGN KEY (parent_era_code)
        REFERENCES dictionary_v2.era_node_v1(era_code)
        DEFERRABLE INITIALLY DEFERRED
);


CREATE TABLE dictionary_v2.era_alias_v1 (
    normalized_alias text NOT NULL,

    era_code text NOT NULL
        REFERENCES dictionary_v2.era_node_v1(era_code),

    searchable boolean NOT NULL,

    build_id text NOT NULL
        REFERENCES dictionary_v2.era_build_v1(build_id),

    payload jsonb NOT NULL,

    PRIMARY KEY (
        normalized_alias,
        era_code
    )
);


CREATE UNIQUE INDEX uq_era_alias_v1_searchable
    ON dictionary_v2.era_alias_v1(normalized_alias)
    WHERE searchable;


CREATE TABLE dictionary_v2.concept_era_v1 (
    concept_id text PRIMARY KEY
        REFERENCES dictionary_v2.concept(concept_id),

    era_code text NOT NULL
        REFERENCES dictionary_v2.era_node_v1(era_code),

    classification text NOT NULL,

    mapping_status text NOT NULL,

    content_role text NOT NULL
        CHECK (content_role = 'UNSPECIFIED'),

    build_id text NOT NULL
        REFERENCES dictionary_v2.era_build_v1(build_id),

    payload jsonb NOT NULL
);


CREATE INDEX idx_concept_era_v1_code
    ON dictionary_v2.concept_era_v1(era_code);


CREATE TABLE dictionary_v2.era_related_candidate_v1 (
    concept_id text NOT NULL
        REFERENCES dictionary_v2.concept(concept_id),

    era_code text NOT NULL
        REFERENCES dictionary_v2.era_node_v1(era_code),

    relation_type text NOT NULL
        CHECK (relation_type = 'RELATED_PERIOD'),

    build_id text NOT NULL
        REFERENCES dictionary_v2.era_build_v1(build_id),

    payload jsonb NOT NULL,

    PRIMARY KEY (
        concept_id,
        era_code
    )
);


CREATE TABLE enrichment.setting_era_mapping_v1 (
    setting_id bigint PRIMARY KEY
        REFERENCES enrichment.setting_candidate(setting_id),

    content_id bigint NOT NULL,

    release_id bigint NOT NULL,

    run_id bigint NOT NULL,

    era_code text
        REFERENCES dictionary_v2.era_node_v1(era_code),

    mapping_status text NOT NULL
        CHECK (
            mapping_status IN (
                'MAPPED',
                'UNMATCHED',
                'AMBIGUOUS',
                'RELATIVE_TIME',
                'EXCLUDED'
            )
        ),

    content_role text NOT NULL
        CHECK (
            content_role IN ('setting', 'subject')
        ),

    graph_relation_type text
        CHECK (
            graph_relation_type IN (
                'SET_IN',
                'ABOUT_PERIOD',
                'SET_DURING_EVENT',
                'ABOUT_EVENT'
            )
        ),

    mapping_method text,

    mapping_assumption boolean NOT NULL,

    role_filter_eligible boolean NOT NULL,

    build_id text NOT NULL
        REFERENCES dictionary_v2.era_build_v1(build_id),

    payload jsonb NOT NULL,

    CHECK (
        (mapping_status = 'MAPPED')
        =
        (era_code IS NOT NULL)
    ),

    CHECK (
        (mapping_status = 'MAPPED')
        =
        (graph_relation_type IS NOT NULL)
    ),

    CHECK (
        NOT role_filter_eligible
        OR (
            mapping_status = 'MAPPED'
            AND content_role = 'setting'
            AND graph_relation_type = 'SET_IN'
            AND NOT mapping_assumption
        )
    )
);


CREATE INDEX idx_setting_era_v1_content
    ON enrichment.setting_era_mapping_v1(content_id);


CREATE INDEX idx_setting_era_v1_code
    ON enrichment.setting_era_mapping_v1(era_code)
    WHERE mapping_status = 'MAPPED';


CREATE TABLE dictionary_v2.era_source_difference_v1 (
    content_id bigint PRIMARY KEY,

    potential_numeric_disagreement boolean NOT NULL,

    build_id text NOT NULL
        REFERENCES dictionary_v2.era_build_v1(build_id),

    payload jsonb NOT NULL
);
"""


# ==================================================
# 4. 조회용 VIEW
# ==================================================

VIEWS = """
CREATE VIEW dictionary_v2.content_era_from_keyword_v1 AS

SELECT
    cc.content_id,
    cc.content_type,
    cc.concept_id,

    m.era_code,

    e.canonical_label,
    e.era_kind,

    e.start_year,
    e.end_year_exclusive,

    e.precision,
    e.parent_era_code,

    'KEYWORD'::text AS evidence_source,

    'UNSPECIFIED'::text AS content_role,

    m.mapping_status,

    m.build_id

FROM dictionary_v2.content_concept_v1 cc

JOIN dictionary_v2.concept_era_v1 m
    USING (concept_id)

JOIN dictionary_v2.era_node_v1 e
    USING (era_code);


CREATE VIEW enrichment.active_era_mappings_v1 AS

SELECT
    s.content_id,
    s.release_id,
    s.setting_id,
    s.run_id,

    s.original_label,
    s.normalized_label,

    s.role,

    s.evidence_source,
    s.evidence_quote,

    s.source_url,
    s.revision_id,

    s.validation_status,
    s.semantic_review_status,

    s.quote_valid,
    s.label_in_quote,

    m.era_code,

    e.canonical_label,
    e.era_kind,

    e.start_year,
    e.end_year_exclusive,

    e.precision,
    e.parent_era_code,

    m.mapping_status,
    m.mapping_method,
    m.mapping_assumption,

    m.graph_relation_type,
    m.role_filter_eligible,

    m.build_id

FROM enrichment.active_settings s

JOIN enrichment.setting_era_mapping_v1 m
    ON m.setting_id = s.setting_id

   AND m.content_id = s.content_id
   AND m.release_id = s.release_id
   AND m.run_id = s.run_id

LEFT JOIN dictionary_v2.era_node_v1 e
    ON e.era_code = m.era_code;
"""


# ==================================================
# 5. 데이터 적재
# ==================================================

def load_rows(
    conn,
    manifest,
    summary,
    bundle,
):

    build_id = manifest["run_id"]

    conn.execute("""
        INSERT INTO dictionary_v2.era_build_v1 (
            build_id,
            policy_version,
            manifest,
            summary,
            role_changes,
            unresolved_concepts
        )
        VALUES (%s, %s, %s, %s, %s, %s)
    """, (
        build_id,
        VERSION,
        Jsonb(manifest),
        Jsonb(summary),
        Jsonb(bundle["changes"]),
        Jsonb(bundle["unresolved"]),
    ))

    def insert_many(
        table,
        columns,
        rows,
        fields=None,
    ):

        fields = fields or columns

        names = ", ".join(
            [*columns, "build_id", "payload"]
        )

        placeholders = ", ".join(
            ["%s"] * (len(columns) + 2)
        )

        sql = (
            f"INSERT INTO {table} "
            f"({names}) "
            f"VALUES ({placeholders})"
        )

        values = [
            (
                *[row[field] for field in fields],
                build_id,
                Jsonb(row),
            )
            for row in rows
        ]

        if values:

            with conn.cursor() as cur:

                cur.executemany(
                    sql,
                    values,
                )

        print(
            table,
            "| inserted:",
            len(values),
        )

    insert_many(
        "dictionary_v2.era_node_v1",

        [
            "era_code",
            "canonical_label",
            "era_kind",
            "start_year",
            "end_year_exclusive",
            "precision",
            "parent_era_code",
            "interval_basis",
            "wikidata_qid",
        ],

        bundle["eras"],
    )

    insert_many(
        "dictionary_v2.era_alias_v1",

        [
            "normalized_alias",
            "era_code",
            "searchable",
        ],

        bundle["aliases"],
    )

    insert_many(
        "dictionary_v2.concept_era_v1",

        [
            "concept_id",
            "era_code",
            "classification",
            "mapping_status",
            "content_role",
        ],

        bundle["concepts"],
    )

    insert_many(
        "dictionary_v2.era_related_candidate_v1",

        [
            "concept_id",
            "era_code",
            "relation_type",
        ],

        bundle["related"],
    )

    insert_many(
        "enrichment.setting_era_mapping_v1",

        [
            "setting_id",
            "content_id",
            "release_id",
            "run_id",
            "era_code",
            "mapping_status",
            "content_role",
            "graph_relation_type",
            "mapping_method",
            "mapping_assumption",
            "role_filter_eligible",
        ],

        bundle["settings"],

        fields=[
            "setting_id",
            "content_id",
            "release_id",
            "run_id",
            "proposed_era_code",
            "proposed_mapping_status",
            "content_role",
            "graph_relation_type",
            "mapping_method",
            "mapping_assumption",
            "role_filter_eligible",
        ],
    )

    insert_many(
        "dictionary_v2.era_source_difference_v1",

        [
            "content_id",
            "potential_numeric_disagreement",
        ],

        bundle["differences"],
    )


# ==================================================
# 6. 적재 검증
# ==================================================

def verify_loaded(
    conn,
    summary,
    bundle,
):

    table_counts = {
        "dictionary_v2.era_build_v1": 1,

        "dictionary_v2.era_node_v1":
            len(bundle["eras"]),

        "dictionary_v2.era_alias_v1":
            len(bundle["aliases"]),

        "dictionary_v2.concept_era_v1":
            len(bundle["concepts"]),

        "dictionary_v2.era_related_candidate_v1":
            len(bundle["related"]),

        "enrichment.setting_era_mapping_v1":
            len(bundle["settings"]),

        "dictionary_v2.era_source_difference_v1":
            len(bundle["differences"]),
    }

    print("\n=== 테이블별 검증 ===")

    for table, expected in table_counts.items():

        actual = conn.execute(
            f"SELECT COUNT(*) AS n FROM {table}"
        ).fetchone()["n"]

        require(
            actual == expected,
            f"적재 행 수 불일치: {table}",
        )

        print(
            table,
            "|",
            actual,
            "| PASS",
        )

    # 지연된 FK 제약도 COMMIT 전에 검사

    conn.execute(
        "SET CONSTRAINTS ALL IMMEDIATE"
    )

    active = conn.execute("""
        SELECT
            mapping_status,
            COUNT(*) AS n

        FROM enrichment.active_era_mappings_v1

        GROUP BY mapping_status
    """).fetchall()

    actual = {
        row["mapping_status"]: row["n"]
        for row in active
    }

    require(
        actual == summary["setting_mapping_counts"],
        "활성 시대 매핑 집계 불일치",
    )

    print("\n=== 활성 시대 매핑 ===")

    print(json.dumps(
        actual,
        ensure_ascii=False,
        indent=2,
    ))

    keyword_contents = conn.execute("""
        SELECT
            COUNT(DISTINCT content_id) AS n

        FROM dictionary_v2.content_era_from_keyword_v1
    """).fetchone()["n"]

    require(
        keyword_contents
        == summary["source_comparison"]["keyword_era_contents"],
        "키워드 시대 연결 작품 수 불일치",
    )

    mapped_contents = conn.execute("""
        SELECT
            COUNT(DISTINCT content_id) AS n

        FROM enrichment.active_era_mappings_v1

        WHERE mapping_status = 'MAPPED'
    """).fetchone()["n"]

    require(
        mapped_contents
        == summary["mapped_content_count"],
        "LLM 시대 연결 작품 수 불일치",
    )

    relations = conn.execute("""
        SELECT
            graph_relation_type,
            COUNT(*) AS n

        FROM enrichment.active_era_mappings_v1

        WHERE mapping_status = 'MAPPED'

        GROUP BY graph_relation_type

        ORDER BY graph_relation_type
    """).fetchall()

    relation_counts = {
        row["graph_relation_type"]: row["n"]
        for row in relations
    }

    require(
        relation_counts
        == summary["graph_relation_counts"],
        "관계 유형 집계 불일치",
    )

    print("\n=== 그래프 관계 유형 ===")

    print(json.dumps(
        relation_counts,
        ensure_ascii=False,
        indent=2,
    ))

    background = conn.execute("""
        SELECT COUNT(*) AS n

        FROM enrichment.active_era_mappings_v1

        WHERE role_filter_eligible
    """).fetchone()["n"]

    require(
        background
        == summary["background_filter_candidate_count"],
        "배경 필터 후보 수 불일치",
    )

    print(
        "\n키워드 시대 연결 작품:",
        keyword_contents,
    )

    print(
        "LLM 시대 연결 작품:",
        mapped_contents,
    )

    print(
        "배경 필터 후보:",
        background,
    )

    print("시대 사전 적재 검증: PASS")


# ==================================================
# 7. MAIN
# ==================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--run-id",
        required=True,
    )

    parser.add_argument(
        "--run",
        action="store_true",
    )

    args = parser.parse_args()

    manifest, summary, bundle = (
        load_bundle(args.run_id)
    )

    dsn = (
        os.getenv("ENRICHMENT_DB_DSN")
        or os.getenv("DATABASE_URL")
    )

    require(
        bool(dsn),
        "DB 연결 환경변수 없음",
    )

    with psycopg.connect(
        dsn,
        row_factory=dict_row,
    ) as conn:

        conn.execute(
            "SET TRANSACTION ISOLATION LEVEL "
            "REPEATABLE READ"
        )

        db = conn.execute("""
            SELECT current_database() AS name
        """).fetchone()["name"]

        require(
            db == "content_exploration",
            f"대상 DB 확인 필요: {db}",
        )

        locked = conn.execute("""
            SELECT pg_try_advisory_xact_lock(
                hashtext('era_dictionary_v1_load')
            ) AS locked
        """).fetchone()["locked"]

        require(
            locked,
            "다른 시대 사전 적재 작업 실행 중",
        )

        print("\n=== 기존 DB 스냅샷 검증 ===")

        verify_database_snapshot(
            conn,
            manifest,
        )

        existing = conn.execute("""
            SELECT to_regclass(
                'dictionary_v2.era_build_v1'
            ) AS existing
        """).fetchone()["existing"]

        require(
            existing is None,
            "시대 사전 적재 이력 테이블이 이미 존재함. "
            "기존 결과를 확인할 것.",
        )

        print("\n=== 시대 사전 테이블 생성 ===")

        conn.execute(DDL)

        print("\n=== 시대 사전 데이터 적재 ===")

        load_rows(
            conn,
            manifest,
            summary,
            bundle,
        )

        conn.execute(VIEWS)

        verify_loaded(
            conn,
            summary,
            bundle,
        )

        # 적재 전후 기존 사전 및 B03 일치 여부

        print("\n=== 기존 데이터 보존 검증 ===")

        verify_database_snapshot(
            conn,
            manifest,
        )

        if args.run:

            conn.commit()

            print("\n[COMMIT 완료]")
            print("시대 사전 DB 적재 완료")

        else:

            conn.rollback()

            print("\n[DRY RUN 완료]")
            print("전체 DDL 및 INSERT ROLLBACK")
            print("영구 DB 변경 없음")

    print("기존 개념 역할 v2 보존")
    print("B03 기존 정책 보존")
    print("기존 setting_candidate 보존")
    print("LLM 및 Wikidata API 호출 없음")
    print("서비스 활성화 없음")


if __name__ == "__main__":
    main()
