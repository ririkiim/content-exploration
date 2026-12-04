import os
import runpy
import argparse

from pathlib import Path

import psycopg
from dotenv import load_dotenv


BASE = Path(__file__).resolve().parent
ROOT = BASE.parents[1]

legacy = runpy.run_path(
    str(BASE / "08_1_filter_book_keywords.py")
)

TABLE = legacy["TABLE"]
RULE_VERSION = legacy["RULE_VERSION"]

scalar = legacy["scalar"]
require = legacy["require"]

build_metadata = legacy["build_metadata"]
stage_metadata = legacy["stage_metadata"]
stage_keywords = legacy["stage_keywords"]

DECISION_SQL = legacy["DECISION_SQL"]



# 비교 및 INSERT 대상 컬럼을 명시적으로 고정
COLUMNS = (
    "keyword_id",
    "content_id",
    "book_edition_id",
    "isbn13",
    "keyword_name",
    "keyword_normalized",
    "source_weight",
    "contributor_match",
    "contributor_part_match",
    "publisher_match",
    "stopword_match",
    "self_title_match",
    "other_title_match",
    "decision",
    "rule_version",
)

COLUMN_SQL = ", ".join(COLUMNS)

NEW_COLUMNS = ", ".join(
    f"n.{c}" for c in COLUMNS
)

OLD_COLUMNS = ", ".join(
    f"o.{c}" for c in COLUMNS
)


def build_delta(conn):

    conn.execute(
        DECISION_SQL,
        (RULE_VERSION,)
    )

    conn.execute("""
        ALTER TABLE stage_decision
        ADD PRIMARY KEY (keyword_id, isbn13);

        CREATE INDEX ON stage_decision(content_id);

        ANALYZE stage_decision;
    """)

    require(
        scalar(conn, """
            SELECT COUNT(*) FROM keyword_input
        """) == scalar(conn, """
            SELECT COUNT(*) FROM stage_decision
        """),
        "ISBN 근거 손실"
    )

    require(
        scalar(conn, """
            SELECT COUNT(DISTINCT keyword_id)
            FROM keyword_input
        """) == scalar(conn, """
            SELECT COUNT(DISTINCT keyword_id)
            FROM stage_decision
        """),
        "원천 키워드 근거 손실"
    )

    require(
        scalar(conn, f"""
            SELECT COUNT(*)
            FROM {TABLE}
            WHERE rule_version IS DISTINCT FROM %s
        """, (RULE_VERSION,)) == 0,
        "기존 정책 버전 불일치"
    )

    conn.execute(f"""
        CREATE TEMP TABLE existing_works AS
        SELECT DISTINCT content_id
        FROM {TABLE};

        ALTER TABLE existing_works
        ADD PRIMARY KEY(content_id);

        CREATE TEMP TABLE stage_diff AS

        SELECT
            COALESCE(n.keyword_id, o.keyword_id)
                AS keyword_id,

            COALESCE(n.isbn13, o.isbn13)
                AS isbn13,

            o.content_id AS old_content_id,
            n.content_id AS new_content_id,

            CASE
                WHEN o.keyword_id IS NULL
                    THEN 'INSERT'
                WHEN n.keyword_id IS NULL
                    THEN 'DELETE'
                ELSE 'UPDATE'
            END AS change_type

        FROM stage_decision n

        FULL OUTER JOIN {TABLE} o
          ON n.keyword_id = o.keyword_id
         AND n.isbn13 = o.isbn13

        WHERE ROW({NEW_COLUMNS})
           IS DISTINCT FROM ROW({OLD_COLUMNS});

        CREATE TEMP TABLE stage_affected AS

        SELECT old_content_id AS content_id
        FROM stage_diff
        WHERE old_content_id IS NOT NULL

        UNION

        SELECT new_content_id AS content_id
        FROM stage_diff
        WHERE new_content_id IS NOT NULL;

        ALTER TABLE stage_affected
        ADD PRIMARY KEY(content_id);

        -- 기존 판정이 전혀 없는 신규 작품만 허용
        -- 기존 키워드 이동 및 수정이 있는 작품은 보류

        CREATE TEMP TABLE stage_eligible AS

        SELECT DISTINCT d.new_content_id AS content_id

        FROM stage_diff d

        WHERE d.change_type = 'INSERT'

          AND NOT EXISTS (
              SELECT 1
              FROM existing_works e
              WHERE e.content_id = d.new_content_id
          )

          AND NOT EXISTS (
              SELECT 1
              FROM stage_diff x
              WHERE x.new_content_id = d.new_content_id
                AND x.change_type <> 'INSERT'
          );

        ALTER TABLE stage_eligible
        ADD PRIMARY KEY(content_id);
    """)


def report(conn, run_id):

    print("\n=== 신규/기존 도서 변경 현황 ===")

    changes = []

    rows = conn.execute("""
        SELECT
            CASE
                WHEN d.old_content_id IS NOT NULL
                  OR e.content_id IS NOT NULL
                    THEN 'EXISTING_WORK'
                ELSE 'NEW_WORK'
            END AS work_group,

            d.change_type,

            COUNT(*) AS evidence_rows,

            COUNT(DISTINCT d.keyword_id)
                AS keywords,

            COUNT(DISTINCT COALESCE(
                d.new_content_id,
                d.old_content_id
            )) AS works

        FROM stage_diff d

        LEFT JOIN existing_works e
          ON e.content_id = d.new_content_id

        GROUP BY 1, 2
        ORDER BY 1, 2
    """)

    for group, change, rows, keywords, works in rows:

        print(
            group, change, rows,
            keywords, works, sep=" | "
        )

        changes.append({
            "work_group": group,
            "change_type": change,
            "evidence_rows": rows,
            "keywords": keywords,
            "works": works,
        })

    print("\n=== UPDATE 발생 컬럼 ===")

    column_changes = {}

    for column, count in conn.execute(f"""
        SELECT k.key, COUNT(*)

        FROM stage_diff d

        JOIN stage_decision n
          ON n.keyword_id = d.keyword_id
         AND n.isbn13 = d.isbn13

        JOIN {TABLE} o
          ON o.keyword_id = d.keyword_id
         AND o.isbn13 = d.isbn13

        CROSS JOIN LATERAL
            jsonb_each(to_jsonb(n)) k(key, val)

        WHERE d.change_type = 'UPDATE'
          AND k.key = ANY(%s)
          AND to_jsonb(o)->k.key
              IS DISTINCT FROM k.val

        GROUP BY k.key
        ORDER BY COUNT(*) DESC
    """, (list(COLUMNS),)):

        print(column, count, sep=" | ")
        column_changes[column] = count

    before = scalar(
        conn, f"SELECT COUNT(*) FROM {TABLE}"
    )

    stage_total = scalar(conn, """
        SELECT COUNT(*) FROM stage_decision
    """)

    eligible_rows = scalar(conn, """
        SELECT COUNT(*)
        FROM stage_decision d
        JOIN stage_eligible a USING (content_id)
    """)

    eligible_works = scalar(conn, """
        SELECT COUNT(*) FROM stage_eligible
    """)

    deferred = scalar(conn, """
        SELECT COUNT(*)
        FROM stage_diff d
        WHERE NOT EXISTS (
            SELECT 1
            FROM stage_eligible a
            WHERE a.content_id = d.new_content_id
              AND d.change_type = 'INSERT'
        )
    """)

    deferred_works = conn.execute("""
        SELECT DISTINCT a.content_id

        FROM stage_affected a

        WHERE NOT EXISTS (
            SELECT 1
            FROM stage_eligible e
            WHERE e.content_id = a.content_id
        )

        ORDER BY a.content_id
    """).fetchall()

    event_snapshot = conn.execute("""
        SELECT
            COUNT(*),
            MAX(created_at)::text
        FROM book_ingestion.change_event
    """).fetchone()

    manifest = {
        "run_id": run_id,
        "rule_version": RULE_VERSION,
        "policy": "NEW_WORK_INSERT_ONLY",
        "change_event_snapshot": {
            "event_count": event_snapshot[0],
            "max_created_at": event_snapshot[1],
            "fully_consumed": False,
        },
        "changes": changes,
        "changed_columns": column_changes,
        "before_rows": before,
        "full_stage_rows": stage_total,
        "eligible_insert_rows": eligible_rows,
        "eligible_works": eligible_works,
        "eligible_content_ids": [
            row[0] for row in conn.execute("""
                SELECT content_id
                FROM stage_eligible
                ORDER BY content_id
            """)
        ],
        "deferred_change_rows": deferred,
        "deferred_content_ids": [
            row[0] for row in deferred_works
        ],
        "expected_after_rows": before + eligible_rows,
    }

    print("\n=== 이번 적재 계획 ===")
    print("기존 판정:", before)
    print("전체 재계산 판정:", stage_total)
    print("신규 적재 대상 작품:", eligible_works)
    print("신규 적재 대상 판정:", eligible_rows)
    print("보류 변경:", deferred)
    print("기존 판정 UPDATE: 0")
    print("기존 판정 DELETE: 0")
    print("예상 최종:", before + eligible_rows)

    return manifest


def apply_delta(conn, manifest):

    import json

    before = manifest["before_rows"]

    selected_columns = ", ".join(
        f"d.{column}" for column in COLUMNS
    )

    # 기존 판정에는 UPDATE, DELETE를 수행하지 않는다.
    inserted = conn.execute(f"""
        INSERT INTO {TABLE} ({COLUMN_SQL})

        SELECT {selected_columns}

        FROM stage_decision d
        JOIN stage_eligible a USING (content_id)
    """).rowcount

    after = scalar(
        conn, f"SELECT COUNT(*) FROM {TABLE}"
    )

    require(
        inserted == manifest["eligible_insert_rows"],
        "신규 적재 수 불일치"
    )

    require(
        after == before + inserted,
        "최종 판정 수 불일치"
    )

    # 이번에 허용된 신규 작품만 전체 판정과 일치 검증
    remaining = scalar(conn, f"""
        SELECT COUNT(*)

        FROM stage_decision n

        JOIN stage_eligible a
          ON a.content_id = n.content_id

        LEFT JOIN {TABLE} o
          ON n.keyword_id = o.keyword_id
         AND n.isbn13 = o.isbn13

        WHERE ROW({NEW_COLUMNS})
           IS DISTINCT FROM ROW({OLD_COLUMNS})
    """)

    require(
        remaining == 0,
        "신규 작품 판정 불일치"
    )

    manifest.update({
        "inserted_rows": inserted,
        "updated_rows": 0,
        "deleted_rows": 0,
        "after_rows": after,
    })

    # 판정 적재와 실행 기록을 동일 트랜잭션으로 관리
    conn.execute("""
        CREATE TABLE IF NOT EXISTS
            dictionary_v2.book_keyword_delta_run_v1 (
                run_id text PRIMARY KEY,
                rule_version text NOT NULL,
                manifest jsonb NOT NULL,
                created_at timestamptz
                    NOT NULL DEFAULT NOW()
            )
    """)

    conn.execute("""
        INSERT INTO
            dictionary_v2.book_keyword_delta_run_v1 (
                run_id,
                rule_version,
                manifest
            )
        VALUES (%s, %s, %s::jsonb)
    """, (
        manifest["run_id"],
        RULE_VERSION,
        json.dumps(manifest, ensure_ascii=False),
    ))

    print("\n=== 적재 검증 ===")
    print("신규 INSERT:", inserted)
    print("기존 UPDATE: 0")
    print("기존 DELETE: 0")
    print("최종 판정:", after)
    print("신규 판정 일치: PASS")
    print("실행 manifest 저장: PASS")


def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--commit",
        action="store_true"
    )

    parser.add_argument(
        "--run-id",
        required=True
    )

    args = parser.parse_args()

    load_dotenv(ROOT / ".env")

    dsn = os.getenv("DATABASE_URL")
    require(dsn, "DATABASE_URL 누락")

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
                        'book_ingestion.v1'
                    )::bigint
                )
            """),
            "다른 도서 적재 작업 실행 중"
        )

        print("정제 정책:", RULE_VERSION)

        works, editions = build_metadata(conn)

        stage_metadata(conn, works, editions)
        stage_keywords(conn)

        build_delta(conn)
        manifest = report(conn, args.run_id)

        if args.commit:
            apply_delta(conn, manifest)
            conn.commit()
            print("\n[COMMIT 완료]")
        else:
            conn.rollback()
            print("\n[DRY RUN — 영구 테이블 변경 없음]")


if __name__ == "__main__":
    main()
