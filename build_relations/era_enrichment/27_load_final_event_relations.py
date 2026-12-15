import argparse
import json
import runpy
import subprocess

from pathlib import Path
from collections import Counter
from datetime import datetime, timezone


parser = argparse.ArgumentParser()
parser.add_argument("--apply", action="store_true")
args = parser.parse_args()

BASE = Path("data/enrichment/era_enrichment")
OUT = BASE / "26_final_event_relations_v1"

SCHEMA = "serving_integration_v1"


def read_json(path):
    return json.loads(path.read_text())


def read_jsonl(path):
    return [
        json.loads(line)
        for line in path.read_text().splitlines()
        if line.strip()
    ]


def literal(data):
    return "'" + json.dumps(
        data, ensure_ascii=False
    ).replace("'", "''") + "'::jsonb"


module = runpy.run_path(
    "build_relations/era_enrichment/"
    "19_expand_event_context_candidates.py"
)

query = module["query"]

decisions = read_jsonl(
    OUT / "final_decisions.jsonl"
)

pairs = read_jsonl(
    OUT / "final_era_pairs.jsonl"
)

baseline = read_jsonl(
    OUT / "baseline_era_pairs.jsonl"
)

manifest = read_json(
    OUT / "manifest.json"
)

assert len(decisions) == 4316
assert len(pairs) == 6330
assert len(baseline) == 5500

assert all(
    n == 0
    for n in manifest["violations"].values()
)

assert Counter(
    r["tier"] for r in decisions
) == {
    "PRIMARY": 2115,
    "SECONDARY": 1754,
    "HOLD": 135,
    "EXCLUDED": 312,
}


# ==================================================
# 1. 신규 역사 노드 구성
# ==================================================

catalog = {
    r["proposed_code"]: r
    for r in read_json(
        BASE / "18_event_extension_v1"
        / "event_catalog_proposed.json"
    )
}

targets = read_json(
    BASE / "22_event_review_v1/review_targets.json"
)

existing_eras = query("""
SELECT row_to_json(e)::text
FROM serving_integration_v1.era_v2 e;
""")

existing_codes = {
    r["era_code"] for r in existing_eras
}

active_pairs = [
    r for r in pairs
    if r["era_association_filter_eligible"]
]

missing_codes = {
    r["era_code"] for r in active_pairs
} - existing_codes

assert len(existing_codes) == 208
assert len(missing_codes) == 28
assert len(active_pairs) == 4399

nodes = []

for code in sorted(missing_codes):

    source = catalog[code]
    target = targets[code]

    assert target["target_type"] == "EVENT"

    label = source["display_label_ko"]

    nodes.append({
        "era_key": f"era:{code}",
        "era_code": code,
        "canonical_label": label,
        "display_label_ko": label,
        "era_kind": "EVENT",

        # 검증되지 않은 수치 범위는 활성화하지 않음
        "precision": "UNRESOLVED",
        "range_policy": "UNRESOLVED",
        "parent_era_code": None,

        "start_year": None,
        "end_year_exclusive": None,
        "effective_start_year": None,
        "effective_end_year_exclusive": None,
        "effective_interval_basis": "NONE",

        "year_range_filterable": False,
        "approximate_range_filterable": False,
        "temporal_conflict_eligible": False,

        "original_wikidata_qid": None,
        "wikidata_qid_candidate": None,
        "qid_status": "NOT_VERIFIED",

        "interval_basis": "REVIEW_REFERENCE_ONLY",
        "source_layer": "EVENT_EXTENSION_V1",

        "base_evidence": None,

        "historical_evidence": {
            "catalog": source,
            "review_target": target,
            "time_reference": target.get(
                "time_reference"
            ),
            "numeric_range_verified": False,
        },

        "rule_version": "era-integration-v3-r1",
        "service_activated": False,
    })


# ==================================================
# 2. 별칭 및 후보 근거 보존
# ==================================================

aliases = []

for code, row in sorted(catalog.items()):

    for field, scope in [
        ("exact_aliases", "EXACT"),
        ("scoped_aliases", "SCOPED"),
    ]:

        for alias in sorted(set(row[field])):

            aliases.append({
                "era_code": code,
                "alias": alias,
                "alias_scope": scope,

                # 신규 글로벌 매핑 자동 활성화 금지
                "global_mapping_eligible": False,
            })


def key(row):
    return (
        row["content_key"],
        row["proposed_code"]
    )


metadata = {}

for path in [
    BASE / "21_event_review_scope_v1"
    / "all_candidates.jsonl",

    BASE / "25_setting_backfill_v1"
    / "review/review_index.jsonl",
]:

    for row in read_jsonl(path):
        metadata[key(row)] = row


load_rows = []

for d in decisions:

    meta = metadata[
        (d["source_key"], d["era_code"])
    ]

    load_rows.append({
        **{
            field: d[field]
            for field in [
                "review_id",
                "source_key",
                "target_key",
                "era_code",
                "tier",
                "setting_status",
                "decision_source",
                "existing_pair",
                "era_association_filter_eligible",
                "setting_filter_eligible",
                "graph_export_eligible",
                "rag_text_eligible",
                "traversal_eligible",
            ]
        },

        "evidence_count": meta["evidence_count"],
        "evidence_sources": meta["evidence_sources"],

        # 전체 원본 판정 및 정책 적용 근거
        "decision": d,
    })


FLAGS = [
    "era_association_filter_eligible",
    "setting_filter_eligible",
    "graph_export_eligible",
    "rag_text_eligible",
    "traversal_eligible",
]

expected = [
    {
        "source_key": r["source_key"],
        "target_key": r["target_key"],
        "tier": r.get("tier"),
        **{f: r[f] for f in FLAGS},
    }
    for r in pairs
]


# ==================================================
# 3. PostgreSQL 트랜잭션
# ==================================================

sql = """
BEGIN ISOLATION LEVEL REPEATABLE READ;

SET LOCAL statement_timeout = '300s';
SET LOCAL standard_conforming_strings = on;
SET LOCAL search_path = pg_catalog, public;

-- 기존 DB 기준점 변경 여부 검사
CREATE TEMP TABLE expected_baseline
ON COMMIT DROP AS
SELECT value AS row
FROM jsonb_array_elements(__BASELINE__);

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM serving_integration_v1.content_era_pair_v2 b
        FULL JOIN expected_baseline x
            ON b.source_key = x.row->>'source_key'
           AND b.target_key = x.row->>'target_key'
        WHERE to_jsonb(b) IS DISTINCT FROM x.row
    ) THEN
        RAISE EXCEPTION '기존 DB 기준점 불일치';
    END IF;
END $$;


-- 신규 역사 노드
CREATE TABLE serving_integration_v1.event_node_v1 AS
SELECT p.*
FROM jsonb_array_elements(__NODES__) j
CROSS JOIN LATERAL jsonb_populate_record(
    NULL::serving_integration_v1.era_v2,
    j.value
) p;

ALTER TABLE serving_integration_v1.event_node_v1
    ADD PRIMARY KEY (era_code),
    ADD UNIQUE (era_key);


-- 별칭 원본 보존
CREATE TABLE serving_integration_v1.event_alias_v1 AS
SELECT *
FROM jsonb_to_recordset(__ALIASES__) AS x(
    era_code text,
    alias text,
    alias_scope text,
    global_mapping_eligible boolean
);

ALTER TABLE serving_integration_v1.event_alias_v1
    ADD PRIMARY KEY (era_code, alias, alias_scope);


-- 최종 판정
CREATE TABLE serving_integration_v1.event_v1 AS
SELECT *
FROM jsonb_to_recordset(__DECISIONS__) AS x(
    review_id text,
    source_key text,
    target_key text,
    era_code text,
    tier text,
    setting_status text,
    decision_source text,
    existing_pair boolean,
    era_association_filter_eligible boolean,
    setting_filter_eligible boolean,
    graph_export_eligible boolean,
    rag_text_eligible boolean,
    traversal_eligible boolean,
    evidence_count bigint,
    evidence_sources jsonb,
    decision jsonb
);

ALTER TABLE serving_integration_v1.event_v1
    ADD PRIMARY KEY (source_key, target_key),
    ADD UNIQUE (review_id),
    ADD CHECK (
        NOT setting_filter_eligible
        OR era_association_filter_eligible
    ),
    ADD CHECK (
        tier NOT IN ('HOLD', 'EXCLUDED')
        OR NOT graph_export_eligible
    );


-- =================================================
-- 통합 역사 노드
-- =================================================

CREATE VIEW serving_integration_v1.era_v3 AS

SELECT *
FROM serving_integration_v1.era_v2

UNION ALL

SELECT *
FROM serving_integration_v1.event_node_v1;


-- =================================================
-- 통합 역사 관계
-- =================================================

CREATE VIEW serving_integration_v1.content_era_pair_v3 AS

-- 1. 기존 관계: 최종 판정이 있을 때만 갱신

SELECT
    p.*,
    d.tier,
    d.setting_status,
    d.decision_source,
    d.review_id

FROM serving_integration_v1.content_era_pair_v2 b

LEFT JOIN serving_integration_v1.event_v1 d
    ON b.source_key = d.source_key
   AND b.target_key = d.target_key

CROSS JOIN LATERAL jsonb_populate_record(
    NULL::serving_integration_v1.content_era_pair_v2,

    to_jsonb(b) ||

    CASE
        WHEN d.review_id IS NULL
        THEN '{}'::jsonb

        ELSE jsonb_build_object(
            'setting_filter_eligible',
                d.setting_filter_eligible,

            'era_association_filter_eligible',
                d.era_association_filter_eligible,

            'graph_export_eligible',
                d.graph_export_eligible,

            'rag_text_eligible',
                d.rag_text_eligible,

            'traversal_eligible',
                d.traversal_eligible
        )
    END
) p


UNION ALL


-- 2. 기존 관계에 없는 활성 신규 관계만 추가

SELECT
    p.*,
    d.tier,
    d.setting_status,
    d.decision_source,
    d.review_id

FROM serving_integration_v1.event_v1 d

JOIN serving_v1.content c
    ON c.content_key = d.source_key

JOIN serving_integration_v1.era_v3 e
    ON e.era_code = d.era_code

CROSS JOIN LATERAL jsonb_populate_record(
    NULL::serving_integration_v1.content_era_pair_v2,

    jsonb_build_object(
        'content_id', c.content_id,
        'content_type', c.content_type,

        'era_code', d.era_code,
        'source_key', d.source_key,
        'target_key', d.target_key,
        'display_label_ko', e.display_label_ko,

        'evidence_count', d.evidence_count,
        'evidence_sources', d.evidence_sources,
        'mapping_statuses',
            jsonb_build_array('LLM_REVIEWED'),

        'setting_filter_eligible',
            d.setting_filter_eligible,

        'era_association_filter_eligible',
            d.era_association_filter_eligible,

        'bibliographic_noise_only', false,

        'graph_export_eligible',
            d.graph_export_eligible,

        'rag_text_eligible',
            d.rag_text_eligible,

        'traversal_eligible',
            d.traversal_eligible
    )
) p

WHERE d.era_association_filter_eligible

AND NOT EXISTS (
    SELECT 1
    FROM serving_integration_v1.content_era_pair_v2 b
    WHERE b.source_key = d.source_key
      AND b.target_key = d.target_key
);


-- =================================================
-- 통합 Node / Edge View 연결
-- =================================================

DO $$
DECLARE
    node_sql text;
    edge_sql text;
BEGIN

    node_sql := pg_get_viewdef(
        'serving_v2.node'::regclass, false
    );

    edge_sql := pg_get_viewdef(
        'serving_v2.edge_pre_review'::regclass, false
    );

    IF position(
        'serving_integration_v1.era_v2' IN node_sql
    ) = 0 THEN
        RAISE EXCEPTION '기존 node view 구조 불일치';
    END IF;

    IF position(
        'serving_integration_v1.content_era_pair_v2'
        IN edge_sql
    ) = 0 THEN
        RAISE EXCEPTION '기존 edge_pre_review view 구조 불일치';
    END IF;

    EXECUTE
        'CREATE OR REPLACE VIEW serving_v2.node AS '
        || replace(
            replace(
                node_sql,
                'serving_integration_v1.era_v2',
                'serving_integration_v1.era_v3'
            ),
            'FROM serving_integration_v1.era_v3',
            'FROM serving_integration_v1.era_v3 AS era_v2'
        );

    EXECUTE
        'CREATE OR REPLACE VIEW serving_v2.edge_pre_review AS '
        || replace(
            edge_sql,
            'serving_integration_v1.content_era_pair_v2',
            'serving_integration_v1.content_era_pair_v3'
        );

END $$;


-- =================================================
-- 4. 시뮬레이션과 관계별 비교
-- =================================================

CREATE TEMP TABLE expected_final
ON COMMIT DROP AS

SELECT value AS row
FROM jsonb_array_elements(__EXPECTED__);


DO $$
BEGIN

    IF (
        SELECT count(*)
        FROM serving_integration_v1.era_v3
    ) <> 236 THEN
        RAISE EXCEPTION '역사 노드 수 불일치';
    END IF;

    IF (
        SELECT count(*)
        FROM serving_integration_v1.event_v1
    ) <> 4316 THEN
        RAISE EXCEPTION '최종 판정 수 불일치';
    END IF;

    IF (
        SELECT count(*)
        FROM serving_integration_v1.content_era_pair_v3
    ) <> 6330 THEN
        RAISE EXCEPTION '최종 역사 관계 수 불일치';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM serving_integration_v1.content_era_pair_v3
        GROUP BY source_key, target_key
        HAVING count(*) > 1
    ) THEN
        RAISE EXCEPTION '중복 역사 관계';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM serving_integration_v1.content_era_pair_v3 p

        FULL JOIN expected_final x
            ON p.source_key = x.row->>'source_key'
           AND p.target_key = x.row->>'target_key'

        WHERE p.source_key IS NULL
           OR x.row IS NULL

           OR jsonb_build_object(
                'source_key', p.source_key,
                'target_key', p.target_key,
                'tier', p.tier,

                'era_association_filter_eligible',
                    p.era_association_filter_eligible,

                'setting_filter_eligible',
                    p.setting_filter_eligible,

                'graph_export_eligible',
                    p.graph_export_eligible,

                'rag_text_eligible',
                    p.rag_text_eligible,

                'traversal_eligible',
                    p.traversal_eligible
           ) IS DISTINCT FROM x.row
    ) THEN
        RAISE EXCEPTION '시뮬레이션 관계별 결과 불일치';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM serving_integration_v1.content_era_pair_v3 p

        LEFT JOIN serving_v1.content c
            ON c.content_key = p.source_key

        LEFT JOIN serving_integration_v1.era_v3 e
            ON e.era_key = p.target_key

        WHERE c.content_key IS NULL
           OR e.era_key IS NULL
    ) THEN
        RAISE EXCEPTION '누락 관계 endpoint 존재';
    END IF;

    IF (
        SELECT count(*)
        FROM serving_v2.node
        WHERE node_type = 'ERA'
    ) <> 236 THEN
        RAISE EXCEPTION '통합 역사 노드 수 불일치';
    END IF;

    IF (
        SELECT count(*)
        FROM serving_v2.edge
        WHERE edge_group = 'CONTENT_ERA'
          AND graph_export_eligible
    ) <> 4399 THEN
        RAISE EXCEPTION '통합 역사 export 수 불일치';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM serving_v2.edge
        WHERE edge_group = 'CONTENT_ERA'
        GROUP BY source_key, target_key, relation_type
        HAVING count(*) > 1
    ) THEN
        RAISE EXCEPTION '통합 역사 엣지 중복';
    END IF;

END $$;


-- =================================================
-- 5. 결과 출력
-- =================================================

SELECT
    count(*) AS total_pairs,

    count(*) FILTER (
        WHERE era_association_filter_eligible
    ) AS association_active,

    count(*) FILTER (
        WHERE setting_filter_eligible
    ) AS setting_active,

    count(*) FILTER (
        WHERE graph_export_eligible
    ) AS graph_export_active

FROM serving_integration_v1.content_era_pair_v3;


SELECT tier, count(*)
FROM serving_integration_v1.event_v1
GROUP BY tier
ORDER BY tier;


SELECT
    e.era_kind,
    p.content_type,
    count(*) AS setting_active

FROM serving_integration_v1.content_era_pair_v3 p

JOIN serving_integration_v1.era_v3 e
    USING (era_code)

WHERE p.setting_filter_eligible

GROUP BY e.era_kind, p.content_type

ORDER BY e.era_kind, p.content_type;


SELECT
    c.title,
    p.era_code,
    p.tier,
    p.era_association_filter_eligible,
    p.setting_filter_eligible

FROM serving_integration_v1.content_era_pair_v3 p

JOIN serving_v1.content c
    ON c.content_key = p.source_key

WHERE p.review_id IN (
    SELECT value
    FROM jsonb_array_elements_text(__REPRESENTATIVES__)
)

ORDER BY c.title;


SELECT
    'ERA_NODE' AS object_type,
    count(*) AS row_count
FROM serving_v2.node
WHERE node_type = 'ERA'

UNION ALL

SELECT
    'ERA_EXPORT',
    count(*)
FROM serving_v2.edge
WHERE edge_group = 'CONTENT_ERA'
  AND graph_export_eligible;


__TRANSACTION_END__;
"""

representatives = [
    r["review_id"]
    for r in read_jsonl(
        BASE / "25_setting_backfill_v1"
        / "review/verification_targets.jsonl"
    )
]

for marker, value in {
    "__BASELINE__": baseline,
    "__NODES__": nodes,
    "__ALIASES__": aliases,
    "__DECISIONS__": load_rows,
    "__EXPECTED__": expected,
    "__REPRESENTATIVES__": representatives,
}.items():

    sql = sql.replace(marker, literal(value))

sql = sql.replace(
    "__TRANSACTION_END__",
    "COMMIT" if args.apply else "ROLLBACK"
)

print("=== 적재 준비 ===")
print("신규 역사 노드:", len(nodes))
print("최종 판정:", len(load_rows))
print("별칭 원본:", len(aliases))
print("모드:", "APPLY" if args.apply else "DRY RUN")

result = subprocess.run(
    [
        "docker", "exec", "-i",
        "content-exploration-pgdatabase-1",
        "psql", "-X",
        "-v", "ON_ERROR_STOP=1",
        "-U", "root",
        "-d", "content_exploration",
    ],
    input=sql,
    text=True,
)

if result.returncode != 0:
    raise SystemExit(
        "검증 또는 적재 실패: 트랜잭션 확인 필요"
    )


# ==================================================
# 6. 적재 기록
# ==================================================

load_manifest = {
    "created_at": datetime.now(
        timezone.utc
    ).isoformat(),

    "status": (
        "COMMITTED"
        if args.apply
        else "DRY_RUN_VALIDATED"
    ),

    "new_era_nodes": len(nodes),
    "total_era_nodes": 236,
    "decision_count": len(decisions),

    "metrics": manifest["metrics"],
    "violations": manifest["violations"],

    "decision_priority": [
        "REUSED_EXCLUDE",
        "DECISIVE_CONSENSUS",
        "LUNA_EVENT_OR_BACKFILL",
        "REUSED_PRESERVE",
        "BASELINE_UNCHANGED",
    ],

    "consensus_policy": {
        "cross_reviewed": 218,
        "decisive": 174,
        "no_decisive_consensus": 44,
        "fallback": "KEEP_LUNA",
    },

    "non_event_book_tier_downgrades": 497,

    "reactivation": {
        "source_key": "content:78585",
        "era_code": "JOSEON",
        "reason": "PROVISIONAL_RESOLVED_BY_REVIEW",
    },

    "suppression_tags": dict(Counter(
        tag
        for r in decisions
        if r["soft_suppressed"]
        for tag in r["relation_tags"]
        if tag in {
            "WRONG_EVENT",
            "POLYSEMY",
            "BIBLIOGRAPHIC_NOISE",
        }
    )),

    "suppression_by_type": {
        f"{kind}/{ct}": count
        for (kind, ct), count in Counter(
            (r["era_kind"], r["content_type"])
            for r in decisions
            if r["soft_suppressed"]
        ).items()
    },

    "limitations": [
        "EVENT 도서 배경은 실질적으로 다루는 역사 시기도 포함",
        "비사건 도서 배경 자동 활성화 보류",
        "교차 모델 합의는 사람 정답 라벨이 아님",
        "검증 표본 및 정책 선정에 따른 한계 존재",
        "신규 사건의 수치 연도와 QID는 미검증",
        "신규 사건 별칭의 글로벌 자동 매핑 비활성",
        "기존 시대 계층 관계 유지",
        "추가 도서는 증분 역사 관계 평가 예정",
    ],

    "db_changed": args.apply,
}

name = (
    "load_manifest.json"
    if args.apply
    else "load_dry_run_manifest.json"
)

(OUT / name).write_text(
    json.dumps(
        load_manifest,
        ensure_ascii=False,
        indent=2
    )
)

print("\n=== 전체 검증 통과 ===")
print("기록:", OUT / name)
print("DB 변경:", args.apply)
