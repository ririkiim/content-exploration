"""
Historical event extension - context discovery

- 18번 후보 및 원본 근거 보존
- 날짜, 장소, 인물, 표기 변형 기반 후보 추가
- 콘텐츠 ID + 사건 코드 기준 중복 제거
- 후보별 판정용 원문 확보
- API 호출 없음
- 영구 DB 변경 없음
"""

import json
import hashlib
import subprocess

from pathlib import Path
from collections import Counter, defaultdict
from datetime import datetime, timezone


ROOT = Path(__file__).resolve().parents[2]

BASE = (
    ROOT / "data/enrichment/era_enrichment"
)

SOURCE = BASE / "18_event_extension_v1"
OUT = BASE / "19_event_context_extension_v1"

VERSION = "event-context-discovery-v1"


# ==================================================
# 1. 문맥 기반 후보 발견 규칙
# ==================================================
#
# code
# rule_id
# pattern
# context_pattern (선택)
# title_pattern (선택)
#
# 모든 규칙은 후보 발견 전용임.
# 실제 관계 승인에는 사용하지 않음.
# ==================================================

RULES = [

    (
        "GWANGJU_UPRISING",
        "GWANGJU_DATE_CONTEXT",
        r"1980[[:space:]]*년?[[:space:]./-]*5월",
        r"광주|계엄|민주화|시민군|항쟁",
        None
    ),

    (
        "GWANGJU_UPRISING",
        "GWANGJU_ALIAS_VARIANTS",
        r"5[[:space:]·.ㆍ]*18[[:space:]]*(민주화|민주항쟁|민중항쟁|항쟁)|광주[[:space:]]*(민주항쟁|민주화|항쟁)",
        None,
        None
    ),

    (
        "GWANGJU_UPRISING",
        "GWANGJU_DEMO_SEED",
        r"1980|광주|5월",
        None,
        r"^(택시운전사|화려한 휴가|소년이 온다.*|오월의 청춘)$"
    ),

    (
        "DECEMBER_12_COUP",
        "DECEMBER_12_DATE",
        r"1979[[:space:]]*년[[:space:]]*12[[:space:]]*월[[:space:]]*12[[:space:]]*일",
        r"군사|군부|반란|쿠데타|정권",
        None
    ),

    (
        "DECEMBER_12_COUP",
        "DECEMBER_12_ALIAS",
        r"12[[:space:]·.ㆍ]*12[[:space:]]*(군사|사태|쿠데타|반란)|십이십이",
        None,
        None
    ),

    (
        "DECEMBER_12_COUP",
        "DECEMBER_12_DEMO_SEED",
        r"1979|군사반란|군부",
        None,
        r"^서울의 봄$"
    ),

    (
        "JUNE_DEMOCRATIC_STRUGGLE",
        "JUNE_1987_CONTEXT",
        r"1987[[:space:]]*년",
        r"박종철|이한열|고문|민주화|민주항쟁|시위",
        None
    ),

    (
        "JUNE_DEMOCRATIC_STRUGGLE",
        "JUNE_ALIAS_VARIANTS",
        r"6[[:space:]]*월[[:space:]]*(민주항쟁|항쟁|민주화운동)|6[[:space:]·.ㆍ]*10[[:space:]]*(민주항쟁|항쟁)",
        None,
        None
    ),

    (
        "APRIL_REVOLUTION_KOREA",
        "APRIL_1960_CONTEXT",
        r"1960[[:space:]]*년[[:space:]]*4[[:space:]]*월",
        r"학생|시위|혁명|항쟁|이승만",
        None
    ),

    (
        "APRIL_REVOLUTION_KOREA",
        "APRIL_ALIAS_VARIANTS",
        r"4[[:space:]·.ㆍ]*19[[:space:]]*(혁명|의거|항쟁)",
        None,
        None
    ),

    (
        "MAY_16_COUP",
        "MAY_1961_CONTEXT",
        r"1961[[:space:]]*년[[:space:]]*5[[:space:]]*월",
        r"군사|정변|박정희|쿠데타|군부",
        None
    ),

    (
        "MAY_16_COUP",
        "MAY_ALIAS_VARIANTS",
        r"5[[:space:]·.ㆍ]*16[[:space:]]*(군사|혁명|쿠데타|정변)",
        None,
        None
    ),

    (
        "JEJU_UPRISING",
        "JEJU_ALIAS_VARIANTS",
        r"제주[[:space:]]*4[[:space:]·.ㆍ]*3|제주도?[[:space:]]*항쟁|jeju uprising",
        None,
        None
    ),

    (
        "JEJU_UPRISING",
        "JEJU_DATE_CONTEXT",
        r"1947[[:space:]]*년|1948[[:space:]]*년",
        r"제주",
        None
    ),

    (
        "TIANANMEN_1989",
        "TIANANMEN_CONTEXT",
        r"천안문|톈안먼|tiananmen",
        r"1989|민주화|시위|항쟁|protest",
        None
    ),

    (
        "TIANANMEN_1989",
        "TIANANMEN_BROAD_MENTION",
        r"천안문|톈안먼|tiananmen",
        None,
        None
    ),

    (
        "DONGHAK_REVOLUTION",
        "DONGHAK_ALIAS_VARIANTS",
        r"동학[[:space:]]*(농민|혁명|운동|봉기)|donghak",
        None,
        None
    ),

    (
        "DONGHAK_REVOLUTION",
        "DONGHAK_DATE_CONTEXT",
        r"1894|우금치",
        r"동학|농민군|전봉준|농민운동",
        None
    ),

    (
        "CRUSADES",
        "CRUSADE_VARIANTS",
        r"십자군|crusades?",
        None,
        None
    ),

    (
        "AMERICAN_REVOLUTION",
        "AMERICAN_REVOLUTION_VARIANTS",
        r"미국[[:space:]]*독립[[:space:]]*(전쟁|혁명)|american revolution|american war of independence",
        None,
        None
    ),

    (
        "IMJIN_WAR",
        "IMJIN_DATE_CONTEXT",
        r"159[2-8][[:space:]]*년",
        r"왜군|일본군|왜란|이순신|전쟁|조선 수군",
        None
    ),

    (
        "BYEONGJA_WAR",
        "BYEONGJA_DATE_CONTEXT",
        r"163[67][[:space:]]*년",
        r"인조|청군|청나라|남한산성|호란",
        None
    ),

    (
        "KOREAN_WAR",
        "KOREAN_WAR_VARIANTS",
        r"6[[:space:]·.ㆍ]*25[[:space:]]*(전쟁|사변)|한국[[:space:]]*전쟁|korean war",
        None,
        None
    ),

    (
        "MARCH_FIRST_MOVEMENT",
        "MARCH_FIRST_VARIANTS",
        r"3[[:space:]·.ㆍ]*1[[:space:]]*운동|삼일운동",
        None,
        None
    ),

]


# ==================================================
# 2. 공통 함수
# ==================================================

def sha256(path):

    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


def require(condition, message):

    if not condition:
        raise RuntimeError(message)


def read_jsonl(path):

    with path.open(encoding="utf-8") as f:

        return [
            json.loads(line)
            for line in f
            if line.strip()
        ]


def write_json(path, value):

    temp = path.with_suffix(
        path.suffix + ".tmp"
    )

    temp.write_text(
        json.dumps(
            value,
            ensure_ascii=False,
            indent=2
        ) + "\n",
        encoding="utf-8"
    )

    temp.replace(path)


def write_jsonl(path, rows):

    temp = path.with_suffix(
        path.suffix + ".tmp"
    )

    with temp.open(
        "w", encoding="utf-8"
    ) as f:

        for row in rows:

            f.write(
                json.dumps(
                    row,
                    ensure_ascii=False,
                    sort_keys=True
                ) + "\n"
            )

    temp.replace(path)


def sql_literal(value):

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


# ==================================================
# 3. 기존 입력 검증
# ==================================================

def load_inputs():

    report = json.loads(

        (
            SOURCE / "event_extension_report.json"
        ).read_text(encoding="utf-8")

    )

    manifest = report["manifest"]

    files = {

        "event_catalog_proposed.json":
            "catalog_sha256",

        "event_evidence.jsonl":
            "evidence_sha256",

        "content_event_candidates.jsonl":
            "candidates_sha256",

    }

    for name, key in files.items():

        require(

            sha256(SOURCE / name)
            == manifest[key],

            f"기존 입력 해시 불일치: {name}"

        )

    catalog = json.loads(

        (
            SOURCE / "event_catalog_proposed.json"
        ).read_text(encoding="utf-8")

    )

    candidates = read_jsonl(

        SOURCE / "content_event_candidates.jsonl"

    )

    require(
        len(catalog) == 38,
        "기존 사건 사전 규모 변경"
    )

    require(
        len(candidates) == 1400,
        "기존 후보 규모 변경"
    )

    require(
        manifest["service_activated"] is False,
        "예상하지 않은 활성화 상태"
    )

    return catalog, candidates, manifest


# ==================================================
# 4. 추가 문맥 근거 발견
# ==================================================

def collect_context_hits():

    rules = [

        dict(

            proposed_code=code,
            rule_id=rule_id,
            pattern=pattern,

            context_pattern=context_pattern,
            title_pattern=title_pattern,

        )

        for (
            code,
            rule_id,
            pattern,
            context_pattern,
            title_pattern
        ) in RULES

    ]

    payload = sql_literal(

        json.dumps(
            rules,
            ensure_ascii=False
        )

    )

    sql = f"""

BEGIN ISOLATION LEVEL REPEATABLE READ;

SET LOCAL statement_timeout = '300s';


CREATE TEMP TABLE discovery_rules
ON COMMIT DROP AS

SELECT *

FROM jsonb_to_recordset(
    {payload}::jsonb
) AS r(

    proposed_code TEXT,
    rule_id TEXT,
    pattern TEXT,
    context_pattern TEXT,
    title_pattern TEXT

);


CREATE TEMP TABLE discovery_sources
ON COMMIT DROP AS

SELECT

    content_key,
    content_type,
    title,

    'OVERVIEW'::TEXT AS source_type,

    content_key AS source_id,

    overview AS source_text

FROM serving_v1.content

WHERE overview IS NOT NULL
  AND btrim(overview) <> ''

UNION ALL

SELECT

    content_key,
    content_type,
    title,

    'TITLE'::TEXT,

    content_key,

    title

FROM serving_v1.content

WHERE title IS NOT NULL

UNION ALL

SELECT

    e.source_key,

    c.content_type,
    c.title,

    'LLM_TOPIC'::TEXT,

    n.node_key,

    concat_ws(

        ' ',

        n.display_label,

        n.properties ->> 'context',

        n.properties ->> 'topic_context'

    )

FROM serving_v2.edge e

JOIN serving_v2.node n

    ON n.node_key = e.target_key

JOIN serving_v1.content c

    ON c.content_key = e.source_key

WHERE e.edge_group = 'CONTENT_TOPIC';


SELECT jsonb_build_object(

    'record_type', 'CONTEXT_PATTERN',

    'proposed_code', r.proposed_code,

    'content_key', s.content_key,

    'content_type', s.content_type,

    'title', s.title,

    'evidence', jsonb_build_object(

        'rule_id', r.rule_id,

        'source_type', s.source_type,

        'source_id', s.source_id,

        'matched_term',

        (
            regexp_match(
                s.source_text,
                '(' || r.pattern || ')',
                'i'
            )
        )[1],

        'matched_context_term',

        CASE

            WHEN r.context_pattern IS NULL
            THEN NULL

            ELSE (
                regexp_match(
                    s.source_text,
                    '(' || r.context_pattern || ')',
                    'i'
                )
            )[1]

        END,

        'context',

        (
            regexp_match(
                s.source_text,

                '(.{{0,120}}(?:'
                || r.pattern
                || ').{{0,120}})',

                'i'
            )
        )[1]

    )

)::TEXT

FROM discovery_sources s

JOIN discovery_rules r

    ON s.source_text ~* r.pattern

   AND (

       r.context_pattern IS NULL

       OR s.source_text ~* r.context_pattern

   )

   AND (

       r.title_pattern IS NULL

       OR s.title ~* r.title_pattern

   )

ORDER BY

    r.proposed_code,

    s.content_key,

    r.rule_id,

    s.source_type,

    s.source_id;


ROLLBACK;

"""

    return query(sql)


# ==================================================
# 5. 기존 후보와 추가 후보 통합
# ==================================================

def merge_candidates(catalog, original, hits):

    event_map = {

        row["proposed_code"]: row

        for row in catalog

    }

    merged = {}

    for row in original:

        key = (
            row["proposed_code"],
            row["content_key"]
        )

        require(
            key not in merged,
            f"기존 후보 중복: {key}"
        )

        merged[key] = row

    original_keys = set(merged)

    discovered_keys = set()

    for hit in hits:

        code = hit["proposed_code"]

        require(
            code in event_map,
            f"등록되지 않은 사건: {code}"
        )

        key = (
            code,
            hit["content_key"]
        )

        discovered_keys.add(key)

        if key not in merged:

            merged[key] = {

                "proposed_code": code,

                "event_label":
                    event_map[code][
                        "display_label_ko"
                    ],

                "content_key":
                    hit["content_key"],

                "content_type":
                    hit["content_type"],

                "title": hit["title"],

                "candidate_status": "UNREVIEWED",

                "graph_export_eligible": False,

                "evidence": [],

            }

        row = merged[key]

        require(

            row["content_type"]
            == hit["content_type"],

            f"콘텐츠 유형 불일치: {key}"

        )

        require(

            row["title"] == hit["title"],

            f"콘텐츠 제목 불일치: {key}"

        )

        row["evidence"].append(hit)

    result = []

    for key, row in sorted(merged.items()):

        # 동일 근거의 중복 저장 방지

        unique = {}

        for evidence in row["evidence"]:

            encoded = json.dumps(

                evidence,

                ensure_ascii=False,

                sort_keys=True

            )

            unique[encoded] = evidence

        row["evidence"] = [

            unique[k]

            for k in sorted(unique)

        ]

        row["evidence_count"] = len(
            row["evidence"]
        )

        row["evidence_sources"] = sorted({

            e["record_type"]

            for e in row["evidence"]

        })

        row["discovery_stage"] = (

            "BASE_AND_CONTEXT"

            if key in original_keys
            and key in discovered_keys

            else "BASE_ONLY"

            if key in original_keys

            else "CONTEXT_ONLY"

        )

        require(

            row["candidate_status"]
            == "UNREVIEWED",

            f"예상하지 않은 판정 상태: {key}"

        )

        require(

            row["graph_export_eligible"] is False,

            f"예상하지 않은 활성화: {key}"

        )

        result.append(row)

    require(

        original_keys <= set(merged),

        "기존 후보 누락"

    )

    return result


# ==================================================
# 6. 판정에 사용할 원본 콘텐츠 문맥 확보
# ==================================================

def collect_content_context(candidates):

    keys = sorted({

        row["content_key"]

        for row in candidates

    })

    payload = sql_literal(
        json.dumps(keys)
    )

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


WITH selected_topics AS (

    SELECT

        e.source_key AS content_key,

        jsonb_agg(

            jsonb_build_object(

                'topic_key', n.node_key,

                'topic_name', n.display_label,

                'context',

                COALESCE(

                    n.properties ->> 'context',

                    n.properties ->> 'topic_context'

                )

            )

            ORDER BY n.node_key

        ) AS topics

    FROM serving_v2.edge e

    JOIN selected_content k

        ON k.content_key = e.source_key

    JOIN serving_v2.node n

        ON n.node_key = e.target_key

    WHERE e.edge_group = 'CONTENT_TOPIC'

    GROUP BY e.source_key

)

SELECT jsonb_build_object(

    'content_key', c.content_key,

    'content_type', c.content_type,

    'title', c.title,

    'original_title', c.original_title,

    'release_year', c.release_year,

    'pub_year', c.pub_year,

    'overview', c.overview,

    'topics',

    COALESCE(
        t.topics,
        '[]'::jsonb
    )

)::TEXT

FROM selected_content k

JOIN serving_v1.content c

    USING (content_key)

LEFT JOIN selected_topics t

    USING (content_key)

ORDER BY c.content_key;


ROLLBACK;

"""

    rows = query(sql)

    actual_keys = {

        row["content_key"]

        for row in rows

    }

    require(

        len(rows) == len(actual_keys),

        "콘텐츠 원문 중복"

    )

    require(

        actual_keys == set(keys),

        "콘텐츠 원문 누락 또는 초과"

    )

    return rows


# ==================================================
# 7. 결과 저장 및 검증
# ==================================================

def main():

    OUT.mkdir(
        parents=True,
        exist_ok=True
    )

    catalog, original, source_manifest = (
        load_inputs()
    )

    print("기존 입력 해시 검증 통과")

    print(
        "기존 후보:",
        len(original),
        flush=True
    )

    print(
        "문맥 검색 규칙:",
        len(RULES),
        flush=True
    )

    hits = collect_context_hits()

    print(
        "추가 검색 근거:",
        len(hits),
        flush=True
    )

    candidates = merge_candidates(
        catalog,
        original,
        hits
    )

    contexts = collect_content_context(
        candidates
    )

    by_event = defaultdict(Counter)

    for row in candidates:

        by_event[
            row["proposed_code"]
        ][
            row["discovery_stage"]
        ] += 1

    labels = {

        row["proposed_code"]:
            row["display_label_ko"]

        for row in catalog

    }

    print("\n=== 사건별 후보 확장 ===")

    for code, counts in sorted(

        by_event.items(),

        key=lambda item: (
            -sum(item[1].values()),
            item[0]
        )

    ):

        print(

            labels[code],

            "| 기존:",
            counts["BASE_ONLY"]
            + counts["BASE_AND_CONTEXT"],

            "| 추가:",
            counts["CONTEXT_ONLY"],

            "| 최종 후보:",
            sum(counts.values()),

            "| 중복 발견:",
            counts["BASE_AND_CONTEXT"]

        )

    print("\n=== 후보가 없는 사건 ===")

    for code in sorted(labels):

        if code not in by_event:
            print(code, labels[code])

    # 대표작별 관계 발견 여부 확인

    demo = {

        "택시운전사":
            "GWANGJU_UPRISING",

        "화려한 휴가":
            "GWANGJU_UPRISING",

        "소년이 온다":
            "GWANGJU_UPRISING",

        "오월의 청춘":
            "GWANGJU_UPRISING",

        "서울의 봄":
            "DECEMBER_12_COUP",

        "1987":
            "JUNE_DEMOCRATIC_STRUGGLE",

        "명량":
            "IMJIN_WAR",

        "남한산성":
            "BYEONGJA_WAR",

        "녹두꽃":
            "DONGHAK_REVOLUTION",

    }

    print("\n=== 핵심 작품 후보 확인 ===")

    for title, code in demo.items():

        found = [

            row

            for row in candidates

            if row["title"] == title

            and row["proposed_code"] == code

        ]

        print(title, code)

        if not found:

            print("  NOT_FOUND")

        for row in found:

            print(

                " ",

                row["content_key"],

                row["content_type"],

                row["discovery_stage"],

                row["evidence_sources"]

            )

    candidate_path = (
        OUT / "content_event_candidates.jsonl"
    )

    context_path = (
        OUT / "content_review_context.jsonl"
    )

    evidence_path = (
        OUT / "context_pattern_hits.jsonl"
    )

    rules_path = (
        OUT / "context_discovery_rules.json"
    )

    write_jsonl(candidate_path, candidates)
    write_jsonl(context_path, contexts)
    write_jsonl(evidence_path, hits)
    write_json(rules_path, RULES)

    report = {

        "policy_version": VERSION,

        "created_at": datetime.now(
            timezone.utc
        ).isoformat(),

        "base_candidate_count":
            len(original),

        "final_candidate_count":
            len(candidates),

        "new_candidate_count":
            len(candidates) - len(original),

        "unique_contents":
            len(contexts),

        "context_hit_count":
            len(hits),

        "discovery_stage": dict(Counter(

            row["discovery_stage"]

            for row in candidates

        )),

        "event_counts": {

            code: dict(counts)

            for code, counts
            in sorted(by_event.items())

        },

        "source_candidates_sha256":
            source_manifest["candidates_sha256"],

        "output_sha256": {

            path.name: sha256(path)

            for path in [

                candidate_path,

                context_path,

                evidence_path,

                rules_path,

            ]

        },

        "script_sha256":
            sha256(Path(__file__)),

        "service_activated": False,

        "db_changed": False,

        "api_called": False,

    }

    write_json(

        OUT / "context_extension_report.json",

        report

    )

    print("\n=== 최종 결과 ===")

    print(

        json.dumps(

            {

                k: v

                for k, v in report.items()

                if k != "event_counts"

            },

            ensure_ascii=False,

            indent=2

        )

    )

    print("저장:", OUT)

    print("기존 후보 보존:", len(original))

    print("API 호출 없음")

    print("영구 DB 변경 없음")


if __name__ == "__main__":

    main()