import os
import json
import math
import hashlib
import argparse

from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[2]

INPUT = (
    ROOT
    / "data/enrichment/enrichment_v2/embeddings/topics"
    / "20261127T073335048680Z"
    / "service_topic_candidates_v1"
    / "service_ranking_v1"
    / "20261127T092433Z_d44c9f36"
    / "ranked_topic_edges.jsonl"
)

TABLE = "enrichment.topic_semantic_edge_v1"

EXPECTED_EDGES = 24788
EXPECTED_TOPIC_PAIRS = 16327
EXPECTED_WORK_PAIRS = 14914
EXPECTED_SOURCE_TOPICS = 7517
EXPECTED_SOURCE_WORKS = 2039


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def scalar(conn, query, params=None):
    return conn.execute(query, params).fetchone()[0]


# 1. 입력 파일 검증

def load_edges(path):

    raw = path.read_bytes()
    file_hash = hashlib.sha256(raw).hexdigest()

    rows = [
        json.loads(line)
        for line in raw.decode("utf-8").splitlines()
        if line.strip()
    ]

    require(
        len(rows) == EXPECTED_EDGES,
        "전체 관계 수 불일치"
    )

    edge_ids = set()
    directed_pairs = set()
    topic_pairs = set()
    work_pairs = set()
    source_topics = set()
    source_works = set()
    source_ranks = set()
    snapshots = set()

    values = []

    for r in rows:

        edge_id = str(r["edge_id"])
        snapshot = str(r["snapshot_id"])

        a = int(r["source_topic_id"])
        b = int(r["target_topic_id"])

        ca = int(r["source_content_id"])
        cb = int(r["target_content_id"])

        rank = int(r["source_topic_rank"])
        score = float(r["score"])

        require(a != b, "자기 토픽 연결 발견")
        require(ca != cb, "동일 작품 연결 발견")

        require(
            edge_id not in edge_ids,
            "edge_id 중복"
        )

        require(
            (a, b) not in directed_pairs,
            "방향성 관계 중복"
        )

        require(
            (a, rank) not in source_ranks,
            "토픽 내 순위 중복"
        )

        require(
            1 <= rank <= 5,
            "토픽 순위 범위 오류"
        )

        require(
            math.isfinite(score) and score > -3,
            "서비스 점수 조건 위반"
        )

        require(
            r["relation_type"] == "SIMILAR_TOPIC_CANDIDATE",
            "관계 유형 오류"
        )

        require(
            r["selected_for_service"] is True,
            "서비스 선별 여부 오류"
        )

        require(
            r["relation_accepted"] is False,
            "확정 관계가 포함됨"
        )

        require(
            r["service_activated"] is False,
            "기존 활성화 상태 오류"
        )

        edge_ids.add(edge_id)
        directed_pairs.add((a, b))
        topic_pairs.add(tuple(sorted((a, b))))
        work_pairs.add(tuple(sorted((ca, cb))))
        source_topics.add(a)
        source_works.add(ca)
        source_ranks.add((a, rank))
        snapshots.add(snapshot)

        values.append((
            edge_id,
            snapshot,
            a,
            b,
            ca,
            cb,
            r["relation_type"],
            score,
            rank,
            r["score_band"],
            r["ranking_rule_version"],
            file_hash,
            Jsonb(r),
        ))

    require(len(snapshots) == 1, "스냅샷 혼합")

    require(
        len(topic_pairs) == EXPECTED_TOPIC_PAIRS,
        "토픽 쌍 수 불일치"
    )

    require(
        len(work_pairs) == EXPECTED_WORK_PAIRS,
        "작품 쌍 수 불일치"
    )

    require(
        len(source_topics) == EXPECTED_SOURCE_TOPICS,
        "연결 출발 토픽 수 불일치"
    )

    require(
        len(source_works) == EXPECTED_SOURCE_WORKS,
        "연결 출발 작품 수 불일치"
    )

    print("입력 파일 검증: PASS")
    print("스냅샷:", next(iter(snapshots)))
    print("SHA256:", file_hash)
    print("방향성 관계:", len(values))
    print("고유 토픽 쌍:", len(topic_pairs))
    print("고유 작품 쌍:", len(work_pairs))
    print("출발 토픽:", len(source_topics))
    print("출발 작품:", len(source_works))

    return values


# 2. 저장 테이블

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS
    enrichment.topic_semantic_edge_v1 (

    edge_id text PRIMARY KEY,
    snapshot_id text NOT NULL,

    source_topic_id bigint NOT NULL
        REFERENCES enrichment.topic_candidate(topic_id),

    target_topic_id bigint NOT NULL
        REFERENCES enrichment.topic_candidate(topic_id),

    source_content_id bigint NOT NULL
        REFERENCES public.content(content_id),

    target_content_id bigint NOT NULL
        REFERENCES public.content(content_id),

    relation_type text NOT NULL,

    score double precision NOT NULL,
    source_topic_rank integer NOT NULL,

    score_band text NOT NULL,
    ranking_rule_version text NOT NULL,

    input_sha256 text NOT NULL,

    payload jsonb NOT NULL,

    UNIQUE (
        snapshot_id,
        source_topic_id,
        target_topic_id
    ),

    UNIQUE (
        snapshot_id,
        source_topic_id,
        source_topic_rank
    ),

    CHECK (
        source_topic_id <> target_topic_id
    ),

    CHECK (
        source_content_id <> target_content_id
    ),

    CHECK (
        source_topic_rank BETWEEN 1 AND 5
    ),

    CHECK (
        relation_type = 'SIMILAR_TOPIC_CANDIDATE'
    ),

    CHECK (score > -3)
);

CREATE INDEX IF NOT EXISTS idx_topic_semantic_source_v1
ON enrichment.topic_semantic_edge_v1 (
    source_content_id,
    score DESC
);

CREATE INDEX IF NOT EXISTS idx_topic_semantic_target_v1
ON enrichment.topic_semantic_edge_v1 (
    target_content_id
);

CREATE INDEX IF NOT EXISTS idx_topic_semantic_target_topic_v1
ON enrichment.topic_semantic_edge_v1 (
    target_topic_id
);
"""


# 3. 현재 release에 해당하는 관계 조회

VIEW_SQL = """
CREATE OR REPLACE VIEW
    enrichment.v_current_topic_semantic_candidates_v1
AS

SELECT
    e.*,

    sc.title AS source_title,
    tc.title AS target_title,

    st.original_name AS source_topic_name,
    tt.original_name AS target_topic_name,

    st.context_text AS source_context,
    tt.context_text AS target_context,

    true AS selected_for_service,
    false AS relation_accepted

FROM enrichment.topic_semantic_edge_v1 e

JOIN enrichment.topic_candidate st
  ON st.topic_id = e.source_topic_id

JOIN enrichment.topic_candidate tt
  ON tt.topic_id = e.target_topic_id

JOIN public.content sc
  ON sc.content_id = e.source_content_id

JOIN public.content tc
  ON tc.content_id = e.target_content_id

WHERE sc.merge_status = 'ACTIVE'
  AND tc.merge_status = 'ACTIVE'

  AND sc.content_type IN ('movie', 'tv')
  AND tc.content_type IN ('movie', 'tv')

  AND EXISTS (
      SELECT 1

      FROM enrichment.content_release r

      WHERE r.run_id = st.run_id
        AND r.content_id = e.source_content_id
        AND r.is_current
        AND r.run_status = 'SUCCESS'
  )

  AND EXISTS (
      SELECT 1

      FROM enrichment.content_release r

      WHERE r.run_id = tt.run_id
        AND r.content_id = e.target_content_id
        AND r.is_current
        AND r.run_status = 'SUCCESS'
  );
"""


# 4. 임시 테이블에 적재

def stage_edges(conn, values):

    conn.execute(f"""
        CREATE TEMP TABLE stage_topic_edge (
            LIKE {TABLE}
        ) ON COMMIT DROP
    """)

    with conn.cursor() as cur:

        with cur.copy("""
            COPY stage_topic_edge (
                edge_id,
                snapshot_id,
                source_topic_id,
                target_topic_id,
                source_content_id,
                target_content_id,
                relation_type,
                score,
                source_topic_rank,
                score_band,
                ranking_rule_version,
                input_sha256,
                payload
            )
            FROM STDIN
        """) as copy:

            for row in values:
                copy.write_row(row)

    require(
        scalar(conn, """
            SELECT COUNT(*) FROM stage_topic_edge
        """) == EXPECTED_EDGES,
        "임시 테이블 적재 수 오류"
    )

    print("임시 테이블 COPY: PASS")


# 5. 토픽 및 작품 참조 검증

def validate_references(conn):

    invalid = scalar(conn, """
        WITH endpoints AS (

            SELECT
                source_topic_id AS topic_id,
                source_content_id AS content_id
            FROM stage_topic_edge

            UNION

            SELECT
                target_topic_id,
                target_content_id
            FROM stage_topic_edge

        )

        SELECT COUNT(*)

        FROM endpoints e

        LEFT JOIN enrichment.topic_candidate t
            USING (topic_id)

        LEFT JOIN public.content c
            USING (content_id)

        WHERE t.topic_id IS NULL

           OR c.content_id IS NULL

           OR c.merge_status <> 'ACTIVE'

           OR c.content_type NOT IN ('movie', 'tv')

           OR NOT EXISTS (

               SELECT 1

               FROM enrichment.content_release r

               WHERE r.run_id = t.run_id
                 AND r.content_id = e.content_id
                 AND r.is_current
                 AND r.run_status = 'SUCCESS'
           )
    """)

    require(
        invalid == 0,
        f"잘못되거나 비활성화된 토픽 참조: {invalid}"
    )

    print("현재 토픽 및 작품 참조 검증: PASS")


# 6. 기존 결과를 보호하며 적재

def apply_edges(conn):

    existing = scalar(
        conn,
        f"SELECT COUNT(*) FROM {TABLE}"
    )

    require(
        existing in (0, EXPECTED_EDGES),
        "기존 적재 수 불일치"
    )

    if existing == EXPECTED_EDGES:

        different = scalar(conn, f"""
            SELECT COUNT(*)

            FROM stage_topic_edge s

            LEFT JOIN {TABLE} t
                USING (edge_id)

            WHERE t.edge_id IS NULL

               OR to_jsonb(t)
                  IS DISTINCT FROM to_jsonb(s)
        """)

        require(
            different == 0,
            "기존 관계와 입력 데이터 불일치"
        )

        print("이미 동일한 데이터가 적재됨")
        return 0

    inserted = conn.execute(f"""
        INSERT INTO {TABLE}
        SELECT *
        FROM stage_topic_edge
    """).rowcount

    require(
        inserted == EXPECTED_EDGES,
        "실제 적재 관계 수 오류"
    )

    return inserted


# 7. 최종 정합성 확인

def validate_result(conn):

    result = conn.execute(f"""
        SELECT
            COUNT(*),

            COUNT(DISTINCT (
                LEAST(source_topic_id, target_topic_id),
                GREATEST(source_topic_id, target_topic_id)
            )),

            COUNT(DISTINCT (
                LEAST(source_content_id, target_content_id),
                GREATEST(source_content_id, target_content_id)
            )),

            COUNT(DISTINCT source_topic_id),

            COUNT(DISTINCT source_content_id)

        FROM {TABLE}
    """).fetchone()

    expected = (
        EXPECTED_EDGES,
        EXPECTED_TOPIC_PAIRS,
        EXPECTED_WORK_PAIRS,
        EXPECTED_SOURCE_TOPICS,
        EXPECTED_SOURCE_WORKS,
    )

    require(
        result == expected,
        f"최종 집계 불일치: {result}"
    )

    active_count = scalar(conn, """
        SELECT COUNT(*)

        FROM
            enrichment.v_current_topic_semantic_candidates_v1
    """)

    require(
        active_count == EXPECTED_EDGES,
        f"현재 release 조회 결과 불일치: {active_count}"
    )

    print("\n=== 최종 검증 ===")
    print("전체 방향성 관계:", result[0])
    print("고유 토픽 쌍:", result[1])
    print("고유 작품 쌍:", result[2])
    print("연결 출발 토픽:", result[3])
    print("연결 출발 작품:", result[4])
    print("현재 release 조회:", active_count)
    print("정합성 검증: PASS")


# 8. 실행

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--commit",
        action="store_true"
    )

    parser.add_argument(
        "--input",
        type=Path,
        default=INPUT
    )

    args = parser.parse_args()

    values = load_edges(args.input)

    load_dotenv(ROOT / ".env")

    dsn = (
        os.getenv("DATABASE_URL")
        or os.getenv("ENRICHMENT_DB_DSN")
    )

    require(bool(dsn), "DB 연결 정보 누락")

    with psycopg.connect(dsn) as conn:

        conn.execute("""
            SET TRANSACTION ISOLATION LEVEL
                REPEATABLE READ
        """)

        conn.execute("""
            SET LOCAL lock_timeout = '5s'
        """)

        require(
            scalar(conn, "SELECT current_database()")
            == "content_exploration",
            "대상 DB 오류"
        )

        require(
            scalar(conn, """
                SELECT pg_try_advisory_xact_lock(
                    hashtext(
                        'enrichment.topic_semantic_edge_v1'
                    )::bigint
                )
            """),
            "다른 관계 적재기 실행 중"
        )

        conn.execute(CREATE_SQL)

        stage_edges(conn, values)
        validate_references(conn)

        inserted = apply_edges(conn)

        conn.execute(VIEW_SQL)

        validate_result(conn)

        print("신규 관계:", inserted)

        if args.commit:

            conn.commit()
            print("\n[COMMIT 완료]")

        else:

            conn.rollback()
            print("\n[DRY RUN 완료 — 전체 ROLLBACK]")


if __name__ == "__main__":
    main()
