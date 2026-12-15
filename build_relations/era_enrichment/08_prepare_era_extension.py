"""
시대 사전 확장 대상 및 QID 검토 계획 생성.

- 기존 시대 전용 Wikidata 캐시 재사용
- 기존 시대 29개 검토
- 신규 도서 시대 및 사건 후보 추가
- QID 식별과 시간 범위 승인 분리
- 원본 statement 정보 보존
- API 호출 없음
- DB 변경 없음
"""

import csv
import json
import hashlib
import unicodedata
import re

from pathlib import Path
from collections import Counter


ROOT = Path(__file__).resolve().parents[2]

BASE = ROOT / "data/enrichment/era_enrichment"

OUT = BASE / "08_era_extension_v1"

CACHE = BASE / "wikidata_entity_cache"

BASE_BUILD_ID = "20261127T095456Z_b8187880"

POLICY_VERSION = "era-extension-planning-v1"


# ==================================================
# 1. 기존 캐시에서 확인한 QID 검토 후보
# ==================================================

# 최종 승인 QID가 아니라
# 명칭, 설명 및 유형을 검토하기 위한 우선 후보임.

EXISTING = {

    "KOREAN_WAR": "Q8663",
    "WW1": "Q361",
    "WW2": "Q362",

    "COLD_WAR": "Q8683",
    "UNIFIED_SILLA": "Q715257",

    "SPRING_AUTUMN_WARRING_STATES": "Q113995895",

    "ANCIENT_ROME": "Q1747689",
    "GREAT_DEPRESSION": "Q8698",
    "MEDIEVAL_EUROPE": "Q12554",

    "US_PROHIBITION": "Q399999",

    "BALHAE": "Q28322",
    "BAEKJE": "Q28428",

    "NORTHERN_SONG": "Q319460",

    "GOGURYEO": "Q28370",

    "TANG": "Q9683",
    "MING": "Q9903",
    "YUAN": "Q7313",
    "QING": "Q8733",

    "SILLA": "Q28456",

    "MONGOL_EMPIRE": "Q12557",
    "ROMAN_EMPIRE": "Q2277",

    "GORYEO": "Q28208",
    "KOREAN_EMPIRE": "Q28233",
    "JOSEON": "Q28179",
}


# 기존의 잘못되거나 부족한 검색 결과 보완

EXISTING_SEARCH = {

    "JAPANESE_COLONIAL_KOREA": (
        "Korea under Japanese rule",
        "PERIOD",
        ["일제강점기", "일제강점하의 한국"],
    ),

    "ANCIENT_GREECE": (
        "Ancient Greece",
        "PERIOD",
        ["고대 그리스"],
    ),

    "THREE_KINGDOMS_KOREA": (
        "Three Kingdoms of Korea",
        "PERIOD",
        ["한국의 삼국시대", "삼국 시대"],
    ),

    "THREE_KINGDOMS_UNIFICATION": (
        "unification of the Three Kingdoms of Korea",
        "EVENT",
        ["삼국통일", "신라의 삼국통일"],
    ),

    "MANCHURIAN_INVASION": (
        "Japanese invasion of Manchuria",
        "EVENT",
        ["일본의 만주 침략", "일제의 만주 침략"],
    ),
}


# ==================================================
# 2. 신규 시대 및 사건 후보
# ==================================================

# 역사적 이름 검색 계획임.
# 실제 시대 노드 생성이나 개념 매핑은 아직 수행하지 않음.

NEW_GROUPS = {

    "GOJOSEON": (
        "Gojoseon", "STATE",
        ["고조선"],
    ),

    "INDUSTRIAL_REVOLUTION": (
        "Industrial Revolution", "PERIOD",
        ["산업혁명"],
    ),

    "SCIENTIFIC_REVOLUTION": (
        "Scientific Revolution", "PERIOD",
        ["과학혁명"],
    ),

    "AGE_OF_DISCOVERY": (
        "Age of Discovery", "PERIOD",
        ["대항해시대"],
    ),

    "CULTURAL_REVOLUTION": (
        "Cultural Revolution", "EVENT",
        ["문화대혁명"],
    ),

    "HUNDRED_YEARS_WAR": (
        "Hundred Years' War", "EVENT",
        ["백년전쟁"],
    ),

    "FRENCH_REVOLUTION": (
        "French Revolution", "EVENT",
        ["프랑스혁명"],
    ),

    "FIRST_SINO_JAPANESE_WAR": (
        "First Sino-Japanese War", "EVENT",
        ["청일전쟁"],
    ),

    "SECOND_SINO_JAPANESE_WAR": (
        "Second Sino-Japanese War", "EVENT",
        ["중일전쟁"],
    ),

    "RUSSO_JAPANESE_WAR": (
        "Russo-Japanese War", "EVENT",
        ["러일전쟁"],
    ),

    "VIETNAM_WAR": (
        "Vietnam War", "EVENT",
        ["베트남전쟁"],
    ),

    "PACIFIC_WAR": (
        "Pacific War", "EVENT",
        ["태평양전쟁"],
    ),

    "AMERICAN_CIVIL_WAR": (
        "American Civil War", "EVENT",
        ["미국 남북전쟁"],
    ),

    "RUSSIAN_REVOLUTION": (
        "Russian Revolution", "EVENT",
        ["러시아혁명"],
    ),

    "XINHAI_REVOLUTION": (
        "Xinhai Revolution", "EVENT",
        ["신해혁명"],
    ),

    "APRIL_REVOLUTION_KOREA": (
        "April Revolution", "EVENT",
        ["4·19혁명", "4.19혁명"],
    ),

    "FIRST_OPIUM_WAR": (
        "First Opium War", "EVENT",
        ["제1차 아편전쟁"],
    ),

    "SECOND_OPIUM_WAR": (
        "Second Opium War", "EVENT",
        ["제2차 아편전쟁"],
    ),

    "EDO_PERIOD": (
        "Edo period", "PERIOD",
        ["에도시대"],
    ),

    "OTTOMAN_EMPIRE": (
        "Ottoman Empire", "STATE",
        ["오스만제국"],
    ),

    "BRITISH_EMPIRE": (
        "British Empire", "STATE",
        ["대영제국"],
    ),
}


# 다른 시대 검토 과정에서 이미 수집된 후보

NEW_CACHED = {
    "GOJOSEON": "Q28405",
}


# ==================================================
# 3. 특별 검토 사항
# ==================================================

IDENTITY_REJECTED = {

    "JAPANESE_COLONIAL_KOREA": [
        "Q137816",
    ],

    "BALHAE": [
        "Q703195",
    ],

    "GORYEO": [
        "Q28370",
        "Q699871",
    ],

    "JOSEON": [
        "Q28405",
        "Q423",
    ],

    "SILLA": [
        "Q884",
    ],

    "YUAN": [
        "Q10531418",
    ],

    "ROMAN_EMPIRE": [
        "Q12544",
        "Q42834",
    ],
}

# 위 QID는 해당 시대 코드에 대한 동일성 매핑만 제외함.
# 다른 역사적 엔터티로 활용하는 것은 제한하지 않음.


RANGE_REVIEW = {

    "SILLA":
        "종료 연대와 설명 불일치",

    "UNIFIED_SILLA":
        "종료 기준 재검토",

    "COLD_WAR":
        "시작 연대와 설명 불일치",

    "QING":
        "1616/1636/1644 시작 범위 구분",

    "ROMAN_EMPIRE":
        "395/476/1453 종료 범위 구분",

    "MEDIEVAL_EUROPE":
        "복수 종료 연대 및 시간 정밀도 검토",

    "ANCIENT_ROME":
        "고대 문명과 역사적 국가 범위 구분",

    "US_PROHIBITION":
        "법률 엔터티와 시행 기간 구분",

    "MONGOL_EMPIRE":
        "제국의 정치적 분열과 종료 기준 검토",

    "GOJOSEON":
        "전승적 시작 연대와 역사적 범위 구분",

    "BRITISH_EMPIRE":
        "제국의 성립 및 해체 기준 검토",
}


LEGACY_RANGE_PRESERVE = {

    "JOSEON",
    "GORYEO",
    "KOREAN_EMPIRE",
    "JAPANESE_COLONIAL_KOREA",
}


# ==================================================
# 4. 공통 함수
# ==================================================

def normalize(value):

    value = unicodedata.normalize(
        "NFKC", str(value or "")
    ).casefold()

    return re.sub(r"\s+", "", value)


def read_json(path):

    return json.loads(
        path.read_text(encoding="utf-8")
    )


def write_json(path, value):

    temp = path.with_suffix(".json.tmp")

    temp.write_text(
        json.dumps(
            value,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    temp.replace(path)


def read_csv(path):

    with path.open(
        encoding="utf-8-sig",
        newline="",
    ) as f:

        return list(csv.DictReader(f))


# ==================================================
# 5. 원본 캐시 로드
# ==================================================

def load_entities():

    entities = {}

    for path in sorted(CACHE.glob("Q*.json")):

        wrapper = read_json(path)

        entity = wrapper.get("entity")

        if not isinstance(entity, dict):
            continue

        if "missing" in entity:
            continue

        qid = entity.get("id")

        if not qid:
            continue

        entities[qid] = {

            "entity": entity,

            "cache_file": str(
                path.relative_to(ROOT)
            ),

            "collected_at": wrapper.get(
                "collected_at"
            ),

            "sha256": hashlib.sha256(
                path.read_bytes()
            ).hexdigest(),
        }

    return entities


def languages(entity, field):

    result = []

    for lang in ("ko", "en"):

        value = entity.get(
            field, {}
        ).get(lang)

        if isinstance(value, dict):

            if value.get("value"):
                result.append(value["value"])

        elif isinstance(value, list):

            result.extend(
                v["value"]
                for v in value
                if v.get("value")
            )

    return sorted(set(result))


def find_by_name(entities, names):

    keys = {
        normalize(v) for v in names
    }

    result = []

    for qid, record in entities.items():

        entity = record["entity"]

        labels = languages(entity, "labels")
        aliases = languages(entity, "aliases")

        matched = sorted({

            value

            for value in labels + aliases

            if normalize(value) in keys

        })

        if matched:
            result.append(qid)

    return sorted(result)


# ==================================================
# 6. 원본 시간 속성 보존
# ==================================================

TIME_PROPERTIES = [

    "P580",
    "P582",
    "P571",
    "P576",
    "P585",
]


def inspect_entity(qid, entities):

    record = entities.get(qid)

    if not record:

        return {
            "qid": qid,
            "cache_status": "MISSING",
        }

    entity = record["entity"]

    claims = entity.get("claims", {})

    properties = {}

    for pid in [
        "P31",
        "P279",
        "P361",
        "P17",
        "P276",
        "P131",
        *TIME_PROPERTIES,
    ]:

        properties[pid] = [
            row
            for row in claims.get(pid, [])
            if row.get("rank") != "deprecated"
        ]

    return {

        "qid": qid,
        "cache_status": "COLLECTED",

        "labels": languages(
            entity, "labels"
        ),

        "aliases": languages(
            entity, "aliases"
        ),

        "descriptions": languages(
            entity, "descriptions"
        ),

        "cache_file": record["cache_file"],
        "cache_sha256": record["sha256"],
        "collected_at": record["collected_at"],

        # statement ID, rank, precision,
        # calendar model, qualifiers,
        # references까지 원본 그대로 보존

        "properties": properties,
    }


# ==================================================
# 7. 검토 계획 구성
# ==================================================

def build_plan(entities):

    previous = {

        row["era_code"]: row

        for row in read_csv(
            BASE / "04_era_qid_decisions.csv"
        )
    }

    rows = []

    for code, qid in EXISTING.items():

        source = previous.get(code, {})

        rows.append({

            "era_code": code,

            "group_source": "EXISTING_ERA",

            "search_query": source.get(
                "search_query"
            ),

            "preferred_review_candidate": qid,

            "candidates": [
                inspect_entity(qid, entities)
            ],

            "identity_status": "PENDING",

            "range_status": "PENDING",

            "range_review_note": RANGE_REVIEW.get(
                code
            ),

            "preserve_legacy_range":
                code in LEGACY_RANGE_PRESERVE,

            "rejected_identity_qids":
                IDENTITY_REJECTED.get(code, []),

        })

    for source, groups in [

        ("EXISTING_SEARCH", EXISTING_SEARCH),

        ("NEW_ERA", NEW_GROUPS),

    ]:

        for code, group in groups.items():

            query, kind, aliases = group

            qids = set(find_by_name(
                entities,
                [query, *aliases],
            ))

            qid = NEW_CACHED.get(code)

            if qid:
                qids.add(qid)

            qids -= set(
                IDENTITY_REJECTED.get(code, [])
            )

            rows.append({

                "era_code": code,

                "group_source": source,

                "era_kind_hint": kind,

                "search_query": query,

                "expected_aliases": aliases,

                "preferred_review_candidate": qid,

                "candidates": [

                    inspect_entity(q, entities)

                    for q in sorted(qids)
                ],

                "identity_status": "PENDING",

                "range_status": "PENDING",

                "range_review_note":
                    RANGE_REVIEW.get(code),

                "preserve_legacy_range":
                    code in LEGACY_RANGE_PRESERVE,

                "rejected_identity_qids":
                    IDENTITY_REJECTED.get(code, []),

            })

    return rows


# ==================================================
# 8. 결과 출력 및 저장
# ==================================================

def main():

    entities = load_entities()

    rows = build_plan(entities)

    codes = [
        r["era_code"] for r in rows
    ]

    if len(codes) != len(set(codes)):
        raise RuntimeError("중복 시대 코드")

    if len(EXISTING) + len(EXISTING_SEARCH) != 29:
        raise RuntimeError("기존 시대 대상 수 오류")

    search_plan = []

    for row in rows:

        cached = [

            c for c in row["candidates"]

            if c["cache_status"] == "COLLECTED"

        ]

        if cached:

            row["collection_status"] = (
                "CACHE_REVIEW_REQUIRED"
            )

        else:

            row["collection_status"] = (
                "SEARCH_REQUIRED"
            )

            search_plan.append({

                "era_code": row["era_code"],

                "search_query": row["search_query"],

                "era_kind": row.get(
                    "era_kind_hint", ""
                ),

                "expected_aliases": "|".join(
                    row.get("expected_aliases", [])
                ),

                "group_source": row["group_source"],

            })

        print(
            row["era_code"],
            "|", row["group_source"],
            "|", row["collection_status"],
            "|", ",".join(
                c["qid"] for c in cached
            ) or "-",
            "|", row["range_review_note"] or "-",
        )

    summary = {

        "policy_version": POLICY_VERSION,

        "base_build_id": BASE_BUILD_ID,

        "cached_entities": len(entities),

        "existing_era_groups": 29,

        "new_era_groups": len(NEW_GROUPS),

        "total_groups": len(rows),

        "collection_status": dict(Counter(

            r["collection_status"]

            for r in rows

        )),

        "additional_search_groups":
            len(search_plan),

        "identity_approved": 0,

        "range_approved": 0,

        "wikidata_api_called": False,

        "llm_api_called": False,

        "db_changed": False,
    }

    OUT.mkdir(
        parents=True,
        exist_ok=True,
    )

    write_json(
        OUT / "era_review_plan.json",
        rows,
    )

    write_json(
        OUT / "summary.json",
        summary,
    )

    path = OUT / "additional_search_plan.csv"

    with path.open(
        "w",
        encoding="utf-8-sig",
        newline="",
    ) as f:

        writer = csv.DictWriter(

            f,

            fieldnames=[
                "era_code",
                "search_query",
                "era_kind",
                "expected_aliases",
                "group_source",
            ],
        )

        writer.writeheader()
        writer.writerows(search_plan)

    print("\n=== 시대 확장 계획 ===")

    print(json.dumps(
        summary,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n저장:", OUT)


if __name__ == "__main__":
    main()