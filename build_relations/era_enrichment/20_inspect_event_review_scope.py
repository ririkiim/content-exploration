import json
import hashlib
import subprocess

from pathlib import Path
from collections import Counter, defaultdict


ROOT = Path(__file__).resolve().parents[2]

BASE = ROOT / "data/enrichment/era_enrichment"

SOURCE18 = BASE / "18_event_extension_v1"
SOURCE19 = BASE / "19_event_context_extension_v1"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_jsonl(path):
    return [
        json.loads(line)
        for line in path.read_text(
            encoding="utf-8"
        ).splitlines()
        if line.strip()
    ]


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def literal(value):
    return "'" + value.replace("'", "''") + "'"


def query(sql):

    result = subprocess.run(
        [
            "docker", "exec", "-i",
            "content-exploration-pgdatabase-1",
            "psql", "-X", "-qAt",
            "-v", "ON_ERROR_STOP=1",
            "-U", "root",
            "-d", "content_exploration",
        ],
        input=sql,
        text=True,
        capture_output=True,
    )

    if result.returncode != 0:
        raise RuntimeError(result.stderr)

    return [
        json.loads(line)
        for line in result.stdout.splitlines()
        if line.strip()
    ]


# 1. 후보 입력 검증

report = read_json(
    SOURCE19 / "context_extension_report.json"
)

for name, expected in report["output_sha256"].items():

    if sha256(SOURCE19 / name) != expected:
        raise RuntimeError(f"입력 해시 불일치: {name}")

candidates = read_jsonl(
    SOURCE19 / "content_event_candidates.jsonl"
)

contexts = read_jsonl(
    SOURCE19 / "content_review_context.jsonl"
)

assert len(candidates) == 1561
assert len(contexts) == 1423

candidate_keys = {
    (r["proposed_code"], r["content_key"])
    for r in candidates
}

assert len(candidate_keys) == len(candidates)

print("입력 해시 및 후보 고유성 검증 통과", flush=True)


# 2. 기존 ERA 식별자 확보

base_report = read_json(
    SOURCE18 / "event_extension_report.json"
)

era_keys = {
    r["proposed_code"]: r["existing_era_keys"]
    for r in base_report["events"]
}

for code, keys in era_keys.items():

    if len(keys) > 1:
        print("복수 ERA 매핑 확인 필요:", code, keys)


# 3. 기존 ERA 관계 및 scoped 판정 조회

content_keys = sorted({
    r["content_key"]
    for r in candidates
})

civil_war_keys = sorted({
    r["content_key"]
    for r in candidates
    if r["proposed_code"] == "AMERICAN_CIVIL_WAR"
})

payload = literal(json.dumps(content_keys))
civil_payload = literal(json.dumps(civil_war_keys))

sql = f"""

BEGIN ISOLATION LEVEL REPEATABLE READ;

SET LOCAL statement_timeout = '300s';

CREATE TEMP TABLE selected_content
ON COMMIT DROP AS

SELECT value AS content_key

FROM jsonb_array_elements_text(
    {payload}::jsonb
);

CREATE UNIQUE INDEX
ON selected_content (content_key);


-- 기존 ERA 관계의 실제 정책

SELECT jsonb_build_object(

    'record_type', 'ERA_EDGE',

    'source_key', e.source_key,
    'target_key', e.target_key,

    'relation_type', e.relation_type,
    'graph_export_eligible', e.graph_export_eligible,
    'filter_eligible', e.filter_eligible,
    'rag_eligible', e.rag_eligible,

    'properties', e.properties

)::TEXT

FROM serving_v2.edge e

JOIN selected_content s
    ON s.content_key = e.source_key

WHERE e.edge_group = 'CONTENT_ERA';


-- 기존 문맥별 매핑 판정

SELECT jsonb_build_object(

    'record_type', 'SCOPED_MAPPING',

    'content_key', c.content_key,

    'evidence', to_jsonb(m)

)::TEXT

FROM serving_integration_v1.content_era_scoped_candidate_v2 m

JOIN serving_v1.content c
    ON c.content_id = m.content_id

JOIN selected_content s
    ON s.content_key = c.content_key;


-- 남북전쟁 후보의 기존 매핑 상세 확인

SELECT jsonb_build_object(

    'record_type', 'CIVIL_WAR_MAPPING',

    'content_key', c.content_key,

    'title', c.title,

    'evidence', to_jsonb(m)

)::TEXT

FROM serving_integration_v1.content_era_candidate_v2 m

JOIN serving_v1.content c
    ON c.content_id = m.content_id

WHERE c.content_key IN (

    SELECT value
    FROM jsonb_array_elements_text(
        {civil_payload}::jsonb
    )

)

AND (

    m.era_code IN (
        'KOREAN_WAR',
        'AMERICAN_CIVIL_WAR'
    )

    OR m.era_code IS NULL

);


-- 소년이 온다 실제 콘텐츠 확인

SELECT jsonb_build_object(

    'record_type', 'BOOK_CHECK',

    'content_key', content_key,
    'content_type', content_type,

    'title', title,
    'original_title', original_title,
    'pub_year', pub_year,

    'overview', LEFT(overview, 1800)

)::TEXT

FROM serving_v1.content

WHERE title ILIKE '%소년이%온다%'

   OR original_title ILIKE '%소년이%온다%';


ROLLBACK;

"""

rows = query(sql)

print("기존 DB 관계 조회 완료", flush=True)


# 4. 후보별 기존 관계 분류

existing_edges = defaultdict(list)

for row in rows:

    if row["record_type"] == "ERA_EDGE":

        key = (
            row["source_key"],
            row["target_key"]
        )

        existing_edges[key].append(row)


counts = Counter()
event_counts = defaultdict(Counter)

for row in candidates:

    code = row["proposed_code"]
    content_key = row["content_key"]

    keys = era_keys.get(code, [])

    edges = [
        e
        for era_key in keys
        for e in existing_edges.get(
            (content_key, era_key), []
        )
    ]

    if not keys:

        status = "NEW_ERA_TARGET"

    elif len(keys) > 1:

        status = "ERA_IDENTITY_REVIEW"

    elif not edges:

        status = "NEW_CONTENT_ERA_LINK"

    elif not any(
        e["graph_export_eligible"] is True
        for e in edges
    ):

        status = "EXISTING_INACTIVE"

    elif (
        code == "COLD_WAR"
        or (
            code == "DECADE_1980"
            and row["content_type"] == "book"
        )
    ):

        status = "TARGETED_EXISTING_REVIEW"

    else:

        status = "EXISTING_ACTIVE_REUSE"

    counts[status] += 1
    event_counts[code][status] += 1


print("\n=== 평가 범위 잠정 분류 ===")

for status, count in counts.most_common():
    print(status, count)

assert sum(counts.values()) == 1561


print("\n=== 사건별 평가 범위 ===")

for code, group in sorted(
    event_counts.items(),
    key=lambda x: -sum(x[1].values())
):

    print(
        code,
        sum(group.values()),
        dict(group)
    )


# 5. 기존 문맥별 매핑 재사용 점검

scoped = [
    r for r in rows
    if r["record_type"] == "SCOPED_MAPPING"
]

print("\n=== 기존 문맥별 매핑 상태 ===")

print("관련 콘텐츠의 scoped 근거:", len(scoped))

print(dict(Counter(
    r["evidence"].get("mapping_status")
    for r in scoped
)))


print("\n=== 미국 남북전쟁 기존 문맥 판정 ===")

for row in scoped:

    if row["content_key"] in civil_war_keys:

        e = row["evidence"]

        print(json.dumps({
            "content_key": row["content_key"],
            "concept_id": e.get("concept_id"),
            "concept_label": e.get("concept_label"),
            "era_code": e.get("era_code"),
            "mapping_status": e.get("mapping_status"),
            "mapping_reason": e.get("mapping_reason"),
            "existing_era_code": e.get("existing_era_code"),
        }, ensure_ascii=False))


print("\n=== 미국 남북전쟁 기존 ERA 후보 ===")

for row in rows:

    if row["record_type"] == "CIVIL_WAR_MAPPING":

        e = row["evidence"]

        print(json.dumps({
            "content_key": row["content_key"],
            "title": row["title"],
            "concept_id": e.get("concept_id"),
            "era_code": e.get("era_code"),
            "mapping_status": e.get("mapping_status"),
            "graph_export_eligible":
                e.get("graph_export_eligible"),
        }, ensure_ascii=False))


# 6. 소년이 온다 후보 여부 확인

print("\n=== 소년이 온다 확인 ===")

books = [
    r for r in rows
    if r["record_type"] == "BOOK_CHECK"
]

print("DB 검색 결과:", len(books))

for row in books:

    row["gwangju_candidate"] = (
        "GWANGJU_UPRISING",
        row["content_key"]
    ) in candidate_keys

    print(json.dumps(
        row,
        ensure_ascii=False,
        indent=2
    ))


print("\n전체 후보:", len(candidates))
print("평가 대상 확정 전 잠정 분류")
print("API 호출 없음")
print("영구 DB 변경 없음")