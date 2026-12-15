
import os
import re
import json
import argparse
import hashlib
import unicodedata

from pathlib import Path
from collections import Counter

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from dotenv import load_dotenv

from build_relations.wikidata_v2.entity_backfill import (
    restore_missing_entities,
)


ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / "data/wikidata_v2/processed/graph_seed_v1"
VERSION = "wikidata-graph-seed-v1"

load_dotenv(ROOT / ".env")


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def normalize(value):
    return " ".join(
        unicodedata.normalize("NFKC", value)
        .casefold().split()
    )


def read_jsonl(name):
    with (BASE / name).open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def load_bundle():
    summary = json.loads(
        (BASE / "summary.json").read_text(encoding="utf-8")
    )

    require(summary["rule_version"] == VERSION, "버전 불일치")

    for name, expected in summary["output_sha256"].items():
        actual = hashlib.sha256(
            (BASE / name).read_bytes()
        ).hexdigest()

        require(actual == expected, f"해시 불일치: {name}")

    mappings = read_jsonl("concept_qid_candidates.jsonl")
    pairs = read_jsonl("same_as_candidates.jsonl")
    inventory = read_jsonl("p31_rule_inventory.jsonl")

    require(len(mappings) == 182, "매핑 수 불일치")
    require(len(pairs) == 91, "관계 후보 수 불일치")
    require(len(inventory) == 5071, "P31 목록 수 불일치")

    require(
        summary["accepted_mapping_count"] == 0
        and summary["accepted_relation_count"] == 0,
        "이미 확정된 관계가 포함됨"
    )

    print("입력 파일 검증: PASS")

    return summary, mappings, pairs


DDL = """
CREATE TABLE dictionary_v2.wikidata_graph_seed_build_v1 (
    rule_version text PRIMARY KEY,
    summary jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE dictionary_v2.wikidata_graph_seed_pair_v1 (
    concept_a text NOT NULL,
    concept_b text NOT NULL,
    qid text NOT NULL,
    relation_candidate text,
    evidence_registered boolean NOT NULL,
    rule_version text NOT NULL
        REFERENCES dictionary_v2.wikidata_graph_seed_build_v1,
    payload jsonb NOT NULL,

    PRIMARY KEY (concept_a, concept_b, qid),
    CHECK (concept_a < concept_b),

    FOREIGN KEY (concept_a, qid)
        REFERENCES dictionary_v2.wikidata_concept_mapping,

    FOREIGN KEY (concept_b, qid)
        REFERENCES dictionary_v2.wikidata_concept_mapping
);
"""


def prepare_rows(conn, mappings, pairs):
    mapping_index = {}

    for row in mappings:
        key = (row["concept_id"], row["qid"])

        require(key not in mapping_index, f"매핑 중복: {key}")

        require(
            row["mapping_accepted"] is False
            and row["status"] == "CANDIDATE_ONLY",
            f"매핑 상태 오류: {key}"
        )

        require(
            re.fullmatch(r"Q[1-9][0-9]*", row["qid"]),
            f"QID 형식 오류: {key}"
        )

        mapping_index[key] = row

    concept_ids = sorted({key[0] for key in mapping_index})
    qids = sorted({key[1] for key in mapping_index})

    concepts = conn.execute("""
        SELECT concept_id, concept_label
        FROM dictionary_v2.concept
        WHERE concept_id = ANY(%s)
    """, (concept_ids,)).fetchall()

    concept_map = {
        r["concept_id"]: r["concept_label"]
        for r in concepts
    }

    existing_qids = {
        r["qid"]
        for r in conn.execute("""
            SELECT qid
            FROM dictionary_v2.wikidata_entity
            WHERE qid = ANY(%s)
        """, (qids,)).fetchall()
    }

    require(
        set(concept_ids) == set(concept_map),
        "개념 누락"
    )

    missing_qids = set(qids) - existing_qids

    if missing_qids:
        restore_missing_entities(
            conn,
            missing_qids,
            mappings
        )

    existing_qids = {
        r["qid"]
        for r in conn.execute("""
            SELECT qid
            FROM dictionary_v2.wikidata_entity
            WHERE qid = ANY(%s)
        """, (qids,)).fetchall()
    }

    require(
        set(qids) == existing_qids,
        "Wikidata 엔티티 복구 후 누락"
    )

    mapping_values = []

    for row in mappings:
        cid, qid = row["concept_id"], row["qid"]

        require(
            normalize(row["surface"]) == normalize(concept_map[cid]),
            f"개념 표기 변경 감지: {cid}"
        )

        methods = sorted({
            e["method"] for e in row["evidence"]
        })

        mapping_values.append((
            cid, qid,
            "CANDIDATE",
            "WIKIDATA_GRAPH_SEED",
            "|".join(methods),
            row["risk_flags"],
            VERSION,
            Jsonb(row)
        ))

    audit_values = []
    evidence_values = []
    seen_pairs = set()

    for row in pairs:
        a, b = sorted([row["concept_a"], row["concept_b"]])
        qid = row["qid"]

        key = (a, b, qid)

        require(a != b, "자기 자신과의 관계")
        require(key not in seen_pairs, f"관계 중복: {key}")
        seen_pairs.add(key)

        require(
            (a, qid) in mapping_index
            and (b, qid) in mapping_index,
            f"개념-QID 근거 누락: {key}"
        )

        require(
            row["relation_accepted"] is False
            and row["service_activated"] is False,
            f"이미 활성화된 관계: {key}"
        )

        ma = mapping_index[(a, qid)]
        mb = mapping_index[(b, qid)]

        # 공유 QID 근거 등록 조건.
        # 사실 관계를 확정하는 조건은 아님.
        eligible = (
            row["relation_candidate"] == "SAME_AS"
            and row["graph_edge_type"] == "SHARED_QID_CANDIDATE"
            and row["status"] == "CANDIDATE_ONLY"
            and ma["exact_qid_count"] == 1
            and mb["exact_qid_count"] == 1
            and not row["risk_flags_a"]
            and not row["risk_flags_b"]
            and not ma["risk_flags"]
            and not mb["risk_flags"]
        )

        audit_values.append((
            a, b, qid,
            row["relation_candidate"],
            eligible,
            VERSION,
            Jsonb(row)
        ))

        if eligible:
            evidence_values.append((
                a, b,
                "SHARED_QID",
                qid, qid,
                "CANDIDATE",
                "CANDIDATE",
                VERSION,
                Jsonb(row)
            ))

    return mapping_values, audit_values, evidence_values


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", action="store_true")
    args = parser.parse_args()

    summary, mappings, pairs = load_bundle()

    print("\n=== 원본 후보 분포 ===")
    print(json.dumps(
        Counter(r["relation_candidate"] for r in pairs),
        ensure_ascii=False, indent=2
    ))

    dsn = (
        os.getenv("ENRICHMENT_DB_DSN")
        or os.getenv("DATABASE_URL")
    )

    require(bool(dsn), "DB 연결 환경변수 없음")

    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")

        require(
            conn.execute(
                "SELECT current_database() AS name"
            ).fetchone()["name"] == "content_exploration",
            "잘못된 DB"
        )

        conn.execute("""
            SELECT pg_advisory_xact_lock(
                hashtext('wikidata_graph_seed_v1')
            )
        """)

        # 기존 결과 덮어쓰기 방지
        for table in [
            "wikidata_concept_mapping",
            "pair_evidence_wikidata",
        ]:
            count = conn.execute(
                f"SELECT COUNT(*) AS n FROM dictionary_v2.{table}"
            ).fetchone()["n"]

            require(count == 0, f"기존 데이터 존재: {table}")

        require(
            conn.execute("""
                SELECT COUNT(*) AS n
                FROM dictionary_v2.concept_relation_v3
            """).fetchone()["n"] == 40640,
            "관계 v3 불일치"
        )

        mv, av, ev = prepare_rows(conn, mappings, pairs)

        conn.execute(DDL)

        conn.execute("""
            INSERT INTO dictionary_v2.wikidata_graph_seed_build_v1
                (rule_version, summary)
            VALUES (%s, %s)
        """, (VERSION, Jsonb(summary)))

        with conn.cursor() as cur:
            cur.executemany("""
                INSERT INTO dictionary_v2.wikidata_concept_mapping (
                    concept_id, qid, verification_level,
                    match_source, match_method, risk_flags,
                    rule_version, evidence_json
                )
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            """, mv)

            cur.executemany("""
                INSERT INTO dictionary_v2.wikidata_graph_seed_pair_v1 (
                    concept_a, concept_b, qid,
                    relation_candidate, evidence_registered,
                    rule_version, payload
                )
                VALUES (%s,%s,%s,%s,%s,%s,%s)
            """, av)

            if ev:
                cur.executemany("""
                    INSERT INTO dictionary_v2.pair_evidence_wikidata (
                        concept_a, concept_b, evidence_kind,
                        from_qid, to_qid,
                        mapping_level_a, mapping_level_b,
                        rule_version, evidence_json
                    )
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """, ev)

        print("\n=== 적재 검증 ===")

        counts = {
            "wikidata_concept_mapping": len(mv),
            "wikidata_graph_seed_pair_v1": len(av),
            "pair_evidence_wikidata": len(ev),
        }

        for table, expected in counts.items():
            actual = conn.execute(
                f"SELECT COUNT(*) AS n FROM dictionary_v2.{table}"
            ).fetchone()["n"]

            require(actual == expected, f"행 수 불일치: {table}")
            print(table, "|", actual, "| PASS")

        # 기존 v3 관계와 공유 QID 근거의 중복 여부
        overlap = conn.execute("""
            SELECT
                COUNT(*) FILTER (
                    WHERE r.concept_a IS NOT NULL
                ) AS existing_v3_pairs,

                COUNT(*) FILTER (
                    WHERE r.usage_scope = 'GENERAL'
                ) AS existing_general_pairs,

                COUNT(*) FILTER (
                    WHERE r.concept_a IS NULL
                ) AS new_candidate_pairs

            FROM dictionary_v2.pair_evidence_wikidata w

            LEFT JOIN dictionary_v2.concept_relation_v3 r
                USING (concept_a, concept_b)
        """).fetchone()

        registered = conn.execute("""
            SELECT verification_level, COUNT(*) AS n
            FROM dictionary_v2.wikidata_concept_mapping
            GROUP BY 1
        """).fetchall()

        require(
            registered == [
                {"verification_level": "CANDIDATE", "n": 182}
            ],
            "후보 검증 수준 변경 감지"
        )

        print("\n=== 매핑 검증 수준 ===")
        print(json.dumps(registered, ensure_ascii=False, indent=2))

        print("\n=== v3 관계 중복 분석 ===")
        print(json.dumps(overlap, ensure_ascii=False, indent=2))

        print("\n=== 최종 집계 ===")
        print("개념-QID 후보:", len(mv))
        print("전체 관계 후보 보존:", len(av))
        print("공유 QID 근거 등록:", len(ev))
        print("근거 미등록 후보 보존:", len(av) - len(ev))
        print("확정 매핑: 0")
        print("확정 관계: 0")
        print("기존 v3 변경 없음")
        print("B03 변경 없음")
        print("API 및 모델 호출 없음")

        if args.run:
            conn.commit()
            print("\n[COMMIT 완료]")
        else:
            conn.rollback()
            print("\n[DRY RUN 완료] 영구 DB 변경 없음")


if __name__ == "__main__":
    main()
