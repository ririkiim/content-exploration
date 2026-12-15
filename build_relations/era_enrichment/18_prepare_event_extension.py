"""
Historical event extension v1

- 기존 사건 및 시대 사전 보존
- 정확한 별칭 후보 탐색
- 문맥 검토가 필요한 별칭 분리
- 기존 콘텐츠 연결 근거 수집
- 제목, 설명, LLM 토픽 근거 수집
- API 호출 없음
- 영구 DB 변경 없음
"""

import json
import hashlib
import subprocess
import re

from pathlib import Path
from collections import Counter, defaultdict
from datetime import datetime, timezone


ROOT = Path(__file__).resolve().parents[2]

OUT = (
    ROOT
    / "data/enrichment/era_enrichment"
    / "18_event_extension_v1"
)

VERSION = "historical-event-extension-v1"

DB_CONTAINER = "content-exploration-pgdatabase-1"


# ==================================================
# 1. 사건 확장 후보
# ==================================================
#
# 신규 코드는 확정 전 후보임.
# 기존 ERA 코드와 별칭 충돌 여부를 DB에서 확인함.
#
# 날짜 및 QID는 다음 검증 단계에서 확정.
#
# code, label, exact aliases, scoped aliases
# ==================================================

EVENTS = [

    (
        "IMJIN_WAR",
        "임진왜란",
        ["임진왜란", "임진란", "imjin war",
         "japanese invasions of korea"],
        []
    ),

    (
        "JEONGYU_WAR",
        "정유재란",
        ["정유재란", "정유왜란"],
        []
    ),

    (
        "BYEONGJA_WAR",
        "병자호란",
        ["병자호란",
         "second manchu invasion of korea"],
        []
    ),

    (
        "JEONGMYO_WAR",
        "정묘호란",
        ["정묘호란",
         "first manchu invasion of korea"],
        []
    ),

    (
        "BATTLE_OF_MYEONGRYANG",
        "명량해전",
        ["명량해전", "battle of myeongryang"],
        ["명량"]
    ),

    (
        "GYEYU_REBELLION",
        "계유정난",
        ["계유정난", "gyeyu rebellion",
         "the gyeyu rebellion"],
        []
    ),

    (
        "DONGHAK_REVOLUTION",
        "동학농민운동",
        ["동학농민운동", "동학농민혁명",
         "동학농민전쟁", "동학혁명",
         "donghak peasant revolution"],
        ["동학", "동학운동"]
    ),

    (
        "GAPSIN_COUP",
        "갑신정변",
        ["갑신정변", "gapsin coup"],
        []
    ),

    (
        "GABO_REFORM",
        "갑오개혁",
        ["갑오개혁", "갑오경장", "gabo reform"],
        []
    ),

    (
        "EULMI_INCIDENT",
        "을미사변",
        ["을미사변", "eulmi incident"],
        []
    ),

    (
        "EULSA_TREATY",
        "을사조약",
        ["을사조약", "을사늑약", "eulsa treaty"],
        []
    ),

    (
        "MARCH_FIRST_MOVEMENT",
        "3·1운동",
        ["3·1운동", "3.1운동", "3 1운동",
         "삼일운동", "march first movement",
         "march 1st movement"],
        ["31운동"]
    ),

    (
        "BATTLE_OF_BONGO_DONG",
        "봉오동전투",
        ["봉오동전투", "봉오동 전투",
         "battle of bongo-dong"],
        []
    ),

    (
        "BATTLE_OF_CHEONGSANRI",
        "청산리전투",
        ["청산리전투", "청산리 전투",
         "battle of cheongsanri"],
        []
    ),

    (
        "GWANGJU_STUDENT_MOVEMENT",
        "광주학생독립운동",
        ["광주학생독립운동", "광주학생항일운동",
         "gwangju student independence movement"],
        ["광주학생운동"]
    ),

    (
        "JEJU_UPRISING",
        "제주4·3사건",
        ["제주4·3사건", "제주4.3사건",
         "제주4·3항쟁", "제주4.3항쟁",
         "제주항쟁", "제주도항쟁",
         "jeju uprising"],
        ["4.3항쟁", "43항쟁", "제주4 3"]
    ),

    (
        "APRIL_REVOLUTION_KOREA",
        "4·19혁명",
        ["4·19혁명", "4.19혁명", "4 19혁명",
         "4·19의거", "april revolution"],
        ["419혁명", "19혁명"]
    ),

    (
        "MAY_16_COUP",
        "5·16군사정변",
        ["5·16군사정변", "5.16군사정변",
         "5·16쿠데타", "5.16쿠데타",
         "5·16군사혁명", "may 16 coup"],
        ["516군사정변", "5.16"]
    ),

    (
        "DECEMBER_12_COUP",
        "12·12군사반란",
        ["12·12군사반란", "12.12군사반란",
         "12·12사태", "12.12사태",
         "12·12쿠데타", "12.12쿠데타"],
        ["1212군사반란", "십이십이", "12.12"]
    ),

    (
        "GWANGJU_UPRISING",
        "5·18민주화운동",
        ["5·18민주화운동", "5.18민주화운동",
         "518민주화운동", "5·18항쟁",
         "5.18항쟁", "광주항쟁",
         "광주민주항쟁", "광주민주화운동",
         "gwangju uprising"],
        ["5.18", "518", "18민주화운동",
         "5.185.18민주화운동",
         "5185.18민주화운동",
         "5.185.185.18민주화운동"]
    ),

    (
        "JUNE_DEMOCRATIC_STRUGGLE",
        "6월민주항쟁",
        ["6월민주항쟁", "6월항쟁",
         "6월민주화운동",
         "june democratic struggle"],
        ["10민주항쟁"]
    ),

    (
        "GURO_STRIKE",
        "구로항쟁",
        ["구로항쟁", "구로동맹파업"],
        []
    ),

    (
        "KOREAN_WAR",
        "한국전쟁",
        ["한국전쟁", "6·25전쟁", "6.25전쟁",
         "6.25사변", "korean war"],
        ["625전쟁", "25전쟁", "6.25"]
    ),

    (
        "OPIUM_WARS",
        "아편전쟁",
        ["아편전쟁", "opium wars"],
        ["opium war"]
    ),

    (
        "FIRST_OPIUM_WAR",
        "제1차 아편전쟁",
        ["제1차 아편전쟁", "1차 아편전쟁",
         "first opium war"],
        []
    ),

    (
        "SECOND_OPIUM_WAR",
        "제2차 아편전쟁",
        ["제2차 아편전쟁", "2차 아편전쟁",
         "second opium war"],
        []
    ),

    (
        "RUSSIAN_REVOLUTION",
        "러시아혁명",
        ["러시아혁명", "russian revolution"],
        ["볼셰비키혁명", "10월혁명", "2월혁명"]
    ),

    (
        "AMERICAN_CIVIL_WAR",
        "미국 남북전쟁",
        ["미국남북전쟁", "미국 남북전쟁",
         "american civil war"],
        ["남북전쟁", "civil war"]
    ),

    (
        "AMERICAN_REVOLUTION",
        "미국독립전쟁",
        ["미국독립전쟁", "미국독립혁명",
         "american revolution",
         "american war of independence"],
        []
    ),

    (
        "HOLOCAUST",
        "홀로코스트",
        ["홀로코스트", "holocaust"],
        []
    ),

    (
        "CRUSADES",
        "십자군전쟁",
        ["십자군전쟁", "crusades"],
        ["십자군", "crusade"]
    ),

    (
        "TIANANMEN_1989",
        "천안문사건",
        ["1989년 천안문사건",
         "1989년 톈안먼 사건",
         "1989 tiananmen square protests"],
        ["천안문사건", "천안문항쟁",
         "천안문", "tiananmen"]
    ),

    (
        "IRAQ_WAR",
        "이라크전쟁",
        ["이라크전쟁", "iraq war"],
        []
    ),

    (
        "WW1",
        "제1차 세계대전",
        ["제1차세계대전", "1차세계대전",
         "world war i", "world war 1",
         "first world war"],
        ["ww1", "wwi"]
    ),

    (
        "WW2",
        "제2차 세계대전",
        ["제2차세계대전", "2차세계대전",
         "world war ii", "world war 2",
         "second world war"],
        ["ww2", "wwii", "제제2차세계대전"]
    ),

    (
        "COLD_WAR",
        "냉전시대",
        ["냉전시대", "냉전", "cold war"],
        []
    ),

    (
        "DECADE_1980",
        "1980년대",
        ["1980년대", "1980s"],
        ["80년대"]
    ),

    (
        "HWASEONG_SERIAL_MURDERS",
        "화성연쇄살인사건",
        ["화성연쇄살인사건",
         "hwaseong serial murders"],
        []
    ),

]


# ==================================================
# 2. 공통 함수
# ==================================================

def sha256(path):

    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


def normalize(value):

    # 구두점은 제거하지 않음.
    # 숫자 누락이나 잘못된 표기를 자동 합치지 않음.

    return re.sub(
        r"\s+",
        "",
        str(value).lower()
    )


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


def sql_literal(value):

    return "'" + value.replace("'", "''") + "'"


def regex_literal(value):

    # 정규식 메타문자만 이스케이프.
    # 별칭을 정규식 자체로 해석하지 않음.

    return re.sub(
        r"([\\.^$|?*+(){}\[\]])",
        r"\\\1",
        value
    )


# ==================================================
# 3. 확장 후보 사전 구성
# ==================================================

def build_catalog():

    result = []

    for code, label, exact, scoped in EVENTS:

        exact = sorted(set([label] + exact))
        scoped = sorted(set(scoped))

        exact_keys = {
            normalize(x) for x in exact
        }

        scoped = [
            x for x in scoped
            if normalize(x) not in exact_keys
        ]

        result.append({

            "proposed_code": code,

            "display_label_ko": label,

            "exact_aliases": exact,

            "scoped_aliases": scoped,

            "approval_status": "PROPOSED",

            "wikidata_qid": None,

            "start_year": None,

            "end_year_exclusive": None,

            "text_pattern": "|".join(
                regex_literal(x)
                for x in sorted(
                    exact,
                    key=len,
                    reverse=True
                )
            ),

        })

    codes = [
        r["proposed_code"]
        for r in result
    ]

    if len(codes) != len(set(codes)):
        raise RuntimeError("사건 코드 중복")

    return result


# ==================================================
# 4. 기존 그래프 및 콘텐츠 근거 추출
# ==================================================

def build_sql(catalog):

    payload = sql_literal(
        json.dumps(
            catalog,
            ensure_ascii=False
        )
    )

    return f"""

BEGIN ISOLATION LEVEL REPEATABLE READ;

SET LOCAL statement_timeout = '300s';
SET LOCAL lock_timeout = '10s';

CREATE TEMP TABLE events
ON COMMIT DROP AS

SELECT *

FROM jsonb_to_recordset(
    {payload}::jsonb
) AS x(

    proposed_code TEXT,
    display_label_ko TEXT,
    exact_aliases JSONB,
    scoped_aliases JSONB,
    text_pattern TEXT

);


CREATE TEMP TABLE aliases
ON COMMIT DROP AS

SELECT DISTINCT

    e.proposed_code,
    a.value AS alias,

    regexp_replace(
        lower(a.value),
        '[[:space:]]',
        '',
        'g'
    ) AS normalized_alias,

    a.match_scope

FROM events e

CROSS JOIN LATERAL (

    SELECT
        value,
        'EXACT'::TEXT AS match_scope

    FROM jsonb_array_elements_text(
        e.exact_aliases
    )

    UNION ALL

    SELECT
        value,
        'SCOPED'::TEXT AS match_scope

    FROM jsonb_array_elements_text(
        e.scoped_aliases
    )

) a;


CREATE TEMP TABLE matched_nodes
ON COMMIT DROP AS

SELECT DISTINCT

    a.proposed_code,
    a.match_scope,
    n.node_key,
    n.node_type,
    n.node_subtype,
    n.display_label

FROM serving_v2.node n

JOIN aliases a

    ON regexp_replace(
        lower(n.display_label),
        '[[:space:]]',
        '',
        'g'
    ) = a.normalized_alias

WHERE n.node_type IN (
    'CONCEPT',
    'ENTITY',
    'ERA'
);


CREATE INDEX
ON matched_nodes (node_key);


CREATE TEMP TABLE candidate_edges
ON COMMIT DROP AS

SELECT

    n.proposed_code,
    n.match_scope,
    n.node_key,
    n.node_type,
    n.display_label AS matched_label,

    e.source_key AS content_key,
    e.edge_group,
    e.relation_type,
    e.graph_export_eligible,
    e.general_semantic_eligible,
    e.explicit_exploration_eligible

FROM serving_v2.edge e

JOIN matched_nodes n
    ON n.node_key = e.target_key

WHERE e.edge_group IN (

    'CONTENT_CONCEPT',
    'CONTENT_ENTITY',
    'CONTENT_ERA'

);


-- 긴 텍스트 전체를 ANALYZE하지 않음.

CREATE TEMP TABLE text_sources
ON COMMIT DROP AS

SELECT

    content_key,
    content_type,
    'TITLE'::TEXT AS source_type,
    title AS source_text

FROM serving_v1.content
WHERE title IS NOT NULL

UNION ALL

SELECT

    content_key,
    content_type,
    'OVERVIEW'::TEXT,
    overview

FROM serving_v1.content
WHERE overview IS NOT NULL
  AND btrim(overview) <> ''

UNION ALL

SELECT

    e.source_key,
    c.content_type,
    'LLM_TOPIC'::TEXT,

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


CREATE TEMP TABLE text_hits
ON COMMIT DROP AS

SELECT

    e.proposed_code,

    t.content_key,

    t.source_type,

    (
        regexp_match(
            t.source_text,
            '(' || e.text_pattern || ')',
            'i'
        )
    )[1] AS matched_term,

    (
        regexp_match(
            t.source_text,

            '(.{{0,120}}(?:'
            || e.text_pattern
            || ').{{0,120}})',

            'i'
        )
    )[1] AS context

FROM text_sources t

JOIN events e

    ON t.source_text ~* e.text_pattern;


-- ==================================================
-- JSONL 산출물
-- ==================================================

SELECT jsonb_build_object(

    'record_type', 'NODE_MATCH',

    'evidence', to_jsonb(n)

)::TEXT

FROM matched_nodes n

UNION ALL

SELECT jsonb_build_object(

    'record_type', 'CONTENT_MEMBERSHIP',

    'proposed_code', e.proposed_code,

    'content_key', e.content_key,

    'content_type', c.content_type,

    'title', c.title,

    'evidence', to_jsonb(e)

)::TEXT

FROM candidate_edges e

JOIN serving_v1.content c
    ON c.content_key = e.content_key

UNION ALL

SELECT jsonb_build_object(

    'record_type', 'TEXT_MATCH',

    'proposed_code', h.proposed_code,

    'content_key', h.content_key,

    'content_type', c.content_type,

    'title', c.title,

    'evidence', to_jsonb(h)

)::TEXT

FROM text_hits h

JOIN serving_v1.content c
    ON c.content_key = h.content_key

UNION ALL

SELECT jsonb_build_object(

    'record_type', 'EXISTING_ERA',

    'proposed_code', e.proposed_code,

    'evidence', to_jsonb(n)

)::TEXT

FROM events e

JOIN serving_integration_v1.era_v2 n

    ON n.era_code = e.proposed_code;


ROLLBACK;

"""


def collect_evidence(catalog):

    sql = build_sql(catalog)

    command = [

        "docker", "exec", "-i",
        DB_CONTAINER,

        "psql",

        "-X", "-qAt",

        "-v", "ON_ERROR_STOP=1",

        "-U", "root",

        "-d", "content_exploration",

    ]

    result = subprocess.run(

        command,

        input=sql,

        text=True,

        capture_output=True,

        check=False,

    )

    if result.returncode != 0:

        raise RuntimeError(
            result.stderr
        )

    return [
        json.loads(line)

        for line in result.stdout.splitlines()

        if line.strip()
    ]


# ==================================================
# 5. 사건별 후보 통합 및 커버리지
# ==================================================

def summarize(catalog, rows):

    records = defaultdict(list)

    for row in rows:

        code = row.get("proposed_code")

        if code is None:

            code = row["evidence"][
                "proposed_code"
            ]

        records[code].append(row)

    summaries = []
    content_candidates = []

    for event in catalog:

        code = event["proposed_code"]

        group = records[code]

        membership = set()
        active_membership = set()
        text_matches = set()
        nodes = set()

        contents = defaultdict(list)

        existing_eras = set()

        for row in group:

            kind = row["record_type"]

            evidence = row["evidence"]

            if kind == "NODE_MATCH":

                nodes.add(
                    evidence["node_key"]
                )

                if evidence["node_type"] == "ERA":

                    existing_eras.add(
                        evidence["node_key"]
                    )

                continue

            if kind == "EXISTING_ERA":

                existing_eras.add(
                    evidence["era_key"]
                )

                continue

            content_key = row["content_key"]

            contents[content_key].append(row)

            if kind == "CONTENT_MEMBERSHIP":

                membership.add(content_key)

                if evidence["graph_export_eligible"]:

                    active_membership.add(
                        content_key
                    )

            elif kind == "TEXT_MATCH":

                text_matches.add(content_key)


        for content_key, evidence_rows in sorted(
            contents.items()
        ):

            first = evidence_rows[0]

            sources = sorted({

                r["record_type"]

                for r in evidence_rows

            })

            content_candidates.append({

                "proposed_code": code,

                "event_label":
                    event["display_label_ko"],

                "content_key": content_key,

                "content_type":
                    first["content_type"],

                "title": first["title"],

                "evidence_sources": sources,

                "evidence_count":
                    len(evidence_rows),

                "candidate_status": "UNREVIEWED",

                "graph_export_eligible": False,

                "evidence": evidence_rows,

            })


        media_counts = Counter(

            group[0]["content_type"]

            for group in contents.values()

        )

        summary = {

            "proposed_code": code,

            "label": event["display_label_ko"],

            "matched_nodes": len(nodes),

            "existing_era_keys":
                sorted(existing_eras),

            "membership_contents":
                len(membership),

            "active_membership_contents":
                len(active_membership),

            "text_match_contents":
                len(text_matches),

            "both_sources":
                len(membership & text_matches),

            "text_only_contents":
                len(text_matches - membership),

            "candidate_contents":
                len(contents),

            "media_counts":
                dict(media_counts),

        }

        summaries.append(summary)

    return summaries, content_candidates


# ==================================================
# 6. 저장
# ==================================================

def write_jsonl(path, rows):

    temp = path.with_suffix(
        path.suffix + ".tmp"
    )

    with temp.open(
        "w",
        encoding="utf-8"
    ) as f:

        for row in rows:

            f.write(

                json.dumps(
                    row,
                    ensure_ascii=False
                ) + "\n"

            )

    temp.replace(path)


def main():

    OUT.mkdir(
        parents=True,
        exist_ok=True
    )

    catalog = build_catalog()

    print(
        "사건 후보:",
        len(catalog),
        flush=True
    )

    print(
        "기존 그래프 및 콘텐츠 근거 조회",
        flush=True
    )

    rows = collect_evidence(catalog)

    summaries, candidates = summarize(
        catalog,
        rows
    )

    catalog_path = (
        OUT / "event_catalog_proposed.json"
    )

    evidence_path = (
        OUT / "event_evidence.jsonl"
    )

    candidate_path = (
        OUT / "content_event_candidates.jsonl"
    )

    write_json(
        catalog_path,
        catalog
    )

    write_jsonl(
        evidence_path,
        rows
    )

    write_jsonl(
        candidate_path,
        candidates
    )

    manifest = {

        "policy_version": VERSION,

        "created_at": datetime.now(
            timezone.utc
        ).isoformat(),

        "event_count": len(catalog),

        "evidence_count": len(rows),

        "content_event_candidate_count":
            len(candidates),

        "unique_candidate_contents": len({

            r["content_key"]

            for r in candidates

        }),

        "record_types": dict(Counter(

            r["record_type"]

            for r in rows

        )),

        "catalog_sha256":
            sha256(catalog_path),

        "evidence_sha256":
            sha256(evidence_path),

        "candidates_sha256":
            sha256(candidate_path),

        "script_sha256":
            sha256(Path(__file__)),

        "service_activated": False,

        "db_changed": False,

        "api_called": False,

    }

    write_json(

        OUT / "event_extension_report.json",

        {
            "manifest": manifest,
            "events": summaries
        }

    )

    for row in sorted(

        summaries,

        key=lambda r: (
            -r["candidate_contents"],
            r["label"]
        )

    ):

        print(

            row["label"],

            "| 기존 ERA:",
            ",".join(
                row["existing_era_keys"]
            ) or "-",

            "| membership:",
            row["membership_contents"],

            "| text:",
            row["text_match_contents"],

            "| text-only:",
            row["text_only_contents"],

            "| union:",
            row["candidate_contents"],

            "|",
            row["media_counts"],

            flush=True

        )

    print(
        "\n=== 전체 결과 ==="
    )

    print(

        json.dumps(
            manifest,
            ensure_ascii=False,
            indent=2
        )

    )

    print("저장:", OUT)
    print("API 호출 없음")
    print("영구 DB 변경 없음")


if __name__ == "__main__":

    main()