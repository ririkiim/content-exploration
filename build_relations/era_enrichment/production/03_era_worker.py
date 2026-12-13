import argparse
import hashlib
import json
import os
import runpy
import sys
import time

from pathlib import Path
from collections import Counter, defaultdict

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from dotenv import load_dotenv

BASE = Path(__file__).resolve().parents[1]
ROOT = BASE.parents[1]

load_dotenv(ROOT / ".env")
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(BASE))

import era_rules as R

MODULE = BASE / "05_build_era_dictionary.py"
map_settings = runpy.run_path(str(MODULE))["map_settings"]

POLICY = "era-incremental-v1.3"


def digest(value):
    return hashlib.sha256(
        json.dumps(
            value,
            sort_keys=True,
            ensure_ascii=False,
            default=str
        ).encode()
    ).hexdigest()


def jsonb(value):
    return Jsonb(
        value,
        dumps=lambda x: json.dumps(
            x, ensure_ascii=False, default=str
        )
    )


def initialize(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS
        enrichment.era_incremental_node_v1 (
            era_code text PRIMARY KEY,
            payload jsonb NOT NULL,
            created_at timestamptz DEFAULT now()
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS
        enrichment.era_incremental_setting_v1 (
            setting_id bigint NOT NULL,
            release_id bigint NOT NULL,
            run_id bigint NOT NULL,
            content_id bigint NOT NULL,
            era_code text,
            mapping_status text NOT NULL,
            content_role text NOT NULL,
            graph_relation_type text,
            role_filter_eligible boolean NOT NULL,
            policy_hash text NOT NULL,
            input_snapshot jsonb NOT NULL,
            payload jsonb NOT NULL,
            updated_at timestamptz DEFAULT now(),

            PRIMARY KEY (setting_id, release_id, run_id),

            CHECK (
                mapping_status IN (
                    'MAPPED', 'UNMATCHED', 'AMBIGUOUS',
                    'RELATIVE_TIME', 'EXCLUDED'
                )
            ),

            CHECK (
                (mapping_status = 'MAPPED')
                = (era_code IS NOT NULL)
            )
        )
    """)

    conn.execute("""
        CREATE INDEX IF NOT EXISTS
        idx_era_incremental_content_v1
        ON enrichment.era_incremental_setting_v1(content_id)
    """)

    conn.execute("""
        CREATE OR REPLACE VIEW
        enrichment.active_era_incremental_v1 AS
        SELECT m.*
        FROM enrichment.era_incremental_setting_v1 m
        JOIN enrichment.active_settings s
          ON s.setting_id = m.setting_id
         AND s.release_id = m.release_id
         AND s.run_id = m.run_id
         AND s.content_id = m.content_id
        JOIN public.content c
          ON c.content_id = m.content_id
        WHERE c.merge_status = 'ACTIVE'
          AND m.input_snapshot = to_jsonb(s)
          AND NOT EXISTS (
              SELECT 1
              FROM enrichment.setting_era_mapping_v1 old
              WHERE old.setting_id = m.setting_id
                AND old.release_id = m.release_id
                AND old.run_id = m.run_id
                AND old.content_id = m.content_id
          )
    """)


def process(apply=False):
    with psycopg.connect(
        os.environ["DATABASE_URL"],
        row_factory=dict_row
    ) as conn:

        conn.execute("""
            SET TRANSACTION ISOLATION LEVEL REPEATABLE READ
        """)

        conn.execute("SET LOCAL lock_timeout = '5s'")

        db = conn.execute(
            "SELECT current_database() AS db"
        ).fetchone()["db"]

        assert db == os.environ.get("AF_LOCAL_DB", "content_exploration"), db

        locked = conn.execute("""
            SELECT pg_try_advisory_xact_lock(
                hashtext('era-incremental-v1')
            ) AS locked
        """).fetchone()["locked"]

        if not locked:
            print("다른 Era Worker 실행 중")
            return

        initialize(conn)

        eras = {
            r["era_code"]: dict(r)
            for r in conn.execute("""
                SELECT *
                FROM serving_integration_v1.era_v3
                ORDER BY era_code
            """)
        }

        # 이미 저장한 숫자 시대 노드 재사용
        for r in conn.execute("""
            SELECT era_code, payload
            FROM enrichment.era_incremental_node_v1
            ORDER BY era_code
        """):
            code = r["era_code"]

            if code not in eras:
                eras[code] = dict(r["payload"])

        original_codes = set(eras)

        aliases = defaultdict(set)
        blocked = defaultdict(set)

        for r in conn.execute("""
            SELECT normalized_alias, era_code,
                   searchable_candidate,
                   global_mapping_eligible
            FROM serving_integration_v1.era_alias_candidate_v2
        """):
            key = R.normalize(r["normalized_alias"])

            if (
                r["searchable_candidate"]
                and r["global_mapping_eligible"]
                and r["era_code"] in eras
            ):
                aliases[key].add(r["era_code"])
            else:
                blocked[key].add("NON_GLOBAL_ALIAS")

        for r in conn.execute("""
            SELECT normalized_alias
            FROM dictionary_v2.era_alias_v1
            WHERE searchable IS NOT TRUE
        """):
            blocked[R.normalize(
                r["normalized_alias"]
            )].add("LEGACY_ALIAS_HOLD")

        for label, reason in R.EXPLICIT_HOLDS.items():
            blocked[R.normalize(label)].add(reason)

        for key, codes in aliases.items():
            if len(codes) > 1:
                blocked[key].add("ALIAS_CONFLICT")

        policy_hash = digest({
            "policy": POLICY,
            "rules": (BASE / "era_rules.py").read_text(),
            "mapping": MODULE.read_text(),
            "worker": Path(__file__).read_text(),
            "eras": eras,
            "aliases": {
                k: sorted(v) for k, v in aliases.items()
            },
            "blocked": {
                k: sorted(v) for k, v in blocked.items()
            }
        })

        rows = conn.execute("""
            SELECT s.*,
                   s.era_code AS existing_era_code,
                   to_jsonb(s) AS input_snapshot
            FROM enrichment.active_settings s
            JOIN public.content c USING(content_id)
            LEFT JOIN enrichment.era_incremental_setting_v1 m
              ON m.setting_id = s.setting_id
             AND m.release_id = s.release_id
             AND m.run_id = s.run_id
            WHERE c.merge_status = 'ACTIVE'
              AND NOT EXISTS (
                  SELECT 1
                  FROM enrichment.setting_era_mapping_v1 old
                  WHERE old.setting_id = s.setting_id
                    AND old.release_id = s.release_id
                    AND old.run_id = s.run_id
                    AND old.content_id = s.content_id
              )
              AND (
                  m.setting_id IS NULL
                  OR m.policy_hash IS DISTINCT FROM %s
                  OR m.input_snapshot IS DISTINCT FROM
                     to_jsonb(s)
              )
            ORDER BY s.setting_id
        """, (policy_hash,)).fetchall()

        conn.execute("""
            CREATE TEMP TABLE previous_era_mapping
            ON COMMIT DROP AS
            SELECT *
            FROM enrichment.active_era_incremental_v1
        """)

        print("처리 대상:", len(rows))

        normal = [
            r for r in rows
            if not r["existing_era_code"]
        ]

        results = map_settings(
            normal,
            eras,
            aliases,
            blocked,
            assume_short=True,
            scoped_v13=True
        )

        # 기존 코드가 있는 예외 대상은 덮어쓰지 않고 보류
        for r in rows:
            if r["existing_era_code"]:
                results.append({
                    **r,
                    "proposed_era_code": None,
                    "proposed_mapping_status": "AMBIGUOUS",
                    "mapping_reason": "EXISTING_CODE_REVIEW",
                    "content_role": r["role"],
                    "graph_relation_type": None,
                    "role_filter_eligible": False
                })

        assert len(results) == len(rows)

        new_codes = sorted(set(eras) - original_codes)

        for code in new_codes:
            node = eras[code]

            conn.execute("""
                INSERT INTO enrichment.era_incremental_node_v1
                    (era_code, payload)
                VALUES (%s, %s)
                ON CONFLICT (era_code) DO NOTHING
            """, (code, jsonb(node)))

            saved = conn.execute("""
                SELECT payload
                FROM enrichment.era_incremental_node_v1
                WHERE era_code = %s
            """, (code,)).fetchone()["payload"]

            assert saved == node, f"시대 노드 충돌: {code}"

        for r in results:
            code = r["proposed_era_code"]
            status = r["proposed_mapping_status"]

            assert code is None or code in eras

            conn.execute("""
                INSERT INTO enrichment.era_incremental_setting_v1 (
                    setting_id, release_id, run_id,
                    content_id, era_code, mapping_status,
                    content_role, graph_relation_type,
                    role_filter_eligible, policy_hash,
                    input_snapshot, payload
                )
                VALUES (
                    %s,%s,%s,%s,%s,%s,
                    %s,%s,%s,%s,%s,%s
                )
                ON CONFLICT (setting_id, release_id, run_id)
                DO UPDATE SET
                    content_id = EXCLUDED.content_id,
                    era_code = EXCLUDED.era_code,
                    mapping_status = EXCLUDED.mapping_status,
                    content_role = EXCLUDED.content_role,
                    graph_relation_type =
                        EXCLUDED.graph_relation_type,
                    role_filter_eligible =
                        EXCLUDED.role_filter_eligible,
                    policy_hash = EXCLUDED.policy_hash,
                    input_snapshot = EXCLUDED.input_snapshot,
                    payload = EXCLUDED.payload,
                    updated_at = now()
            """, (
                r["setting_id"],
                r["release_id"],
                r["run_id"],
                r["content_id"],
                code,
                status,
                r["content_role"],
                r["graph_relation_type"],
                r["role_filter_eligible"],
                policy_hash,
                jsonb(r["input_snapshot"]),
                jsonb(r)
            ))

        print("매핑 결과:", dict(Counter(
            r["proposed_mapping_status"] for r in results
        )))

        print("신규 숫자 시대:", len(new_codes))

        print("\n=== 현재 활성 증분 매핑 ===")

        for row in conn.execute("""
            SELECT mapping_status, COUNT(*) AS n
            FROM enrichment.active_era_incremental_v1
            GROUP BY mapping_status
            ORDER BY n DESC
        """):
            print(row["mapping_status"], row["n"])


        def report(title, query):
            print("\\n=== " + title + " ===")
            for item in conn.execute(query):
                print(dict(item))

        report(
            "1. 이전 상태 -> 신규 상태 전이표",
            """
            SELECT
                COALESCE(o.mapping_status, 'NEW')
                    AS previous_status,
                n.mapping_status AS new_status,
                COUNT(*) AS settings
            FROM enrichment.active_era_incremental_v1 n
            LEFT JOIN previous_era_mapping o
                ON o.setting_id = n.setting_id
               AND o.release_id = n.release_id
               AND o.run_id = n.run_id
               AND o.content_id = n.content_id
            GROUP BY 1, 2
            ORDER BY 1, 2
            """
        )

        report(
            "2. 기존 MAPPED 변경 상세",
            """
            SELECT
                o.setting_id,
                o.content_id,
                o.payload->>'normalized_label' AS label,
                o.era_code AS previous_code,
                n.era_code AS new_code,
                n.mapping_status AS new_status,
                n.payload->>'mapping_reason' AS reason
            FROM previous_era_mapping o
            LEFT JOIN enrichment.active_era_incremental_v1 n
                ON n.setting_id = o.setting_id
               AND n.release_id = o.release_id
               AND n.run_id = o.run_id
               AND n.content_id = o.content_id
            WHERE o.mapping_status = 'MAPPED'
              AND (
                  n.mapping_status IS DISTINCT FROM 'MAPPED'
                  OR n.era_code IS DISTINCT FROM o.era_code
              )
            ORDER BY o.setting_id
            """
        )

        report(
            "3. MAPPED 방법별 분포",
            """
            SELECT
                a.payload->>'mapping_method' AS method,
                COUNT(*) AS settings,
                COUNT(*) FILTER (
                    WHERE a.role_filter_eligible
                ) AS filter_eligible
            FROM enrichment.active_era_incremental_v1 a
            WHERE a.mapping_status = 'MAPPED'
            GROUP BY 1
            ORDER BY 2 DESC
            """
        )

        report(
            "4. 별칭 및 사건 접미사 매핑 예시",
            """
            SELECT DISTINCT
                a.payload->>'normalized_label' AS label,
                a.era_code,
                a.content_role,
                a.graph_relation_type,
                a.payload->>'mapping_reason' AS reason,
                a.role_filter_eligible
            FROM enrichment.active_era_incremental_v1 a
            WHERE a.mapping_status = 'MAPPED'
              AND a.payload->>'mapping_method'
                  = 'SCOPED_ERA_ALIAS'
            ORDER BY 1, 2
            LIMIT 25
            """
        )

        report(
            "5. 주요 패치 대상 적용 결과",
            """
            SELECT
                a.payload->>'normalized_label' AS label,
                a.mapping_status,
                a.era_code,
                a.payload->>'mapping_reason' AS reason,
                COUNT(*) AS settings
            FROM enrichment.active_era_incremental_v1 a
            WHERE a.payload->>'normalized_label' IN (
                '조선', '조선조',
                '조선 전기', '조선전기',
                '고려', '고려전기', '고려후기',
                '재즈 시대', '재즈 시대(jazz age)',
                '1922년 초여름', '1950년 초여름',
                '2000년대', '1900년대',
                '한국전쟁 당시', '한국전쟁 시기',
                '임진왜란 시기', '병자호란 당시',
                '문화대혁명 시기',
                '타르가르옌 왕조', '제3시대'
            )
            GROUP BY 1, 2, 3, 4
            ORDER BY 1, 2
            """
        )

        report(
            "6. 허구 시대 제외 결과",
            """
            SELECT
                a.payload->>'normalized_label' AS label,
                a.mapping_status,
                a.era_code,
                COUNT(*) AS settings
            FROM enrichment.active_era_incremental_v1 a
            WHERE a.payload->>'mapping_reason'
                = 'FICTIONAL_ERA'
            GROUP BY 1, 2, 3
            ORDER BY 1
            """
        )

        report(
            "7. 잔여 UNMATCHED 상위 30개",
            """
            SELECT
                a.payload->>'normalized_label' AS label,
                a.content_role,
                a.payload->>'mapping_reason' AS reason,
                COUNT(*) AS settings
            FROM enrichment.active_era_incremental_v1 a
            WHERE a.mapping_status = 'UNMATCHED'
            GROUP BY 1, 2, 3
            ORDER BY 4 DESC, 1
            LIMIT 30
            """
        )

        report(
            "8. 콘텐츠별 신규 매핑 결과",
            """
            SELECT
                c.content_type,
                a.mapping_status,
                COUNT(*) AS settings,
                COUNT(DISTINCT a.content_id) AS contents
            FROM enrichment.active_era_incremental_v1 a
            JOIN public.content c
                ON c.content_id = a.content_id
            GROUP BY 1, 2
            ORDER BY 1, 2
            """
        )

        report(
            "9. 기존 및 신규 증분 노드 수",
            """
            SELECT COUNT(*) AS incremental_nodes
            FROM enrichment.era_incremental_node_v1
            """
        )

        regressions = conn.execute("""
            SELECT COUNT(*) AS n
            FROM previous_era_mapping o
            LEFT JOIN enrichment.active_era_incremental_v1 n
                ON n.setting_id = o.setting_id
               AND n.release_id = o.release_id
               AND n.run_id = o.run_id
               AND n.content_id = o.content_id
            WHERE o.mapping_status = 'MAPPED'
              AND (
                  n.mapping_status IS DISTINCT FROM 'MAPPED'
                  OR n.era_code IS DISTINCT FROM o.era_code
              )
        """).fetchone()["n"]

        print("기존 MAPPED 변경 건수:", regressions)

        if apply and regressions:
            raise RuntimeError(
                "기존 MAPPED 변경 발견: 검토 후 적용 필요"
            )

        if apply:
            conn.commit()
            print("=== ERA WORKER COMMIT ===")
        else:
            conn.rollback()
            print("=== ERA WORKER TEST ROLLBACK ===")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()

    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--interval", type=int, default=60)

    args = parser.parse_args()

    if args.watch and not args.apply:
        parser.error("--watch requires --apply")

    if args.interval < 1:
        parser.error("--interval must be positive")

    while True:
        process(args.apply)

        if not args.watch:
            break

        time.sleep(args.interval)
