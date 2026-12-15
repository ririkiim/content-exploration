"""
역사 지식 사전 초안 생성.

- 기존 50개 시대 검토 계획 재사용
- 검토 대상 QID 명시
- Wikidata 원본 캐시 재사용
- 시간 속성 초안 생성
- 불확실한 기간 및 유형 검토 표시
- QID와 연도 자동 승인 없음
- API 호출 및 DB 변경 없음
"""

import json
import re
import hashlib

from pathlib import Path
from collections import Counter

from era_rules import LEGACY_RANGES


ROOT = Path(__file__).resolve().parents[2]

BASE = ROOT / "data/enrichment/era_enrichment"
OUT = BASE / "08_era_extension_v1"

CACHE_DIRS = [
    OUT / "wikidata_entity_cache",
    BASE / "wikidata_entity_cache",
]

PLAN = OUT / "era_review_plan.json"

VERSION = "historical-era-draft-v1"


# ==================================================
# 1. 검토 대상 QID
# ==================================================

# 기존 preferred_review_candidate를 재사용하고,
# 추가 수집 결과에서 확인한 QID를 명시함.
# 최종 승인 목록은 아님.

REVIEW_QIDS = {

    "JAPANESE_COLONIAL_KOREA": "Q503585",
    "ANCIENT_GREECE": "Q11772",
    "GOJOSEON": "Q28405",

    "THREE_KINGDOMS_KOREA": "Q165292",
    "THREE_KINGDOMS_UNIFICATION": None,
    "MANCHURIAN_INVASION": "Q1551794",

    "INDUSTRIAL_REVOLUTION": "Q2269",
    "SCIENTIFIC_REVOLUTION": "Q214078",
    "AGE_OF_DISCOVERY": "Q133641",

    "CULTURAL_REVOLUTION": "Q8690",
    "HUNDRED_YEARS_WAR": "Q12551",
    "FRENCH_REVOLUTION": "Q6534",

    "FIRST_SINO_JAPANESE_WAR": "Q178687",
    "SECOND_SINO_JAPANESE_WAR": "Q170314",
    "RUSSO_JAPANESE_WAR": "Q159950",

    "VIETNAM_WAR": "Q8740",
    "PACIFIC_WAR": "Q184425",
    "AMERICAN_CIVIL_WAR": "Q8676",

    "RUSSIAN_REVOLUTION": "Q8729",
    "XINHAI_REVOLUTION": "Q190517",
    "APRIL_REVOLUTION_KOREA": "Q489416",

    "FIRST_OPIUM_WAR": "Q191282",
    "SECOND_OPIUM_WAR": "Q418151",

    "EDO_PERIOD": "Q184963",
    "OTTOMAN_EMPIRE": "Q12560",
    "BRITISH_EMPIRE": "Q8680",
}


# ==================================================
# 2. 역사적 범위 특별 검토 항목
# ==================================================

RANGE_NOTES = {

    "SILLA":
        "캐시 종료값 892년과 설명의 935년 불일치",

    "UNIFIED_SILLA":
        "후삼국 형성과 신라 멸망 기준 구분",

    "GOJOSEON":
        "전승적 건국 연대",

    "GOGURYEO":
        "전승적 건국 연대",

    "BAEKJE":
        "전승적 건국 연대",

    "ANCIENT_ROME":
        "전승적 건국 연대 및 문명 범위",

    "ANCIENT_GREECE":
        "문명 범위 및 시간 정밀도 확인",

    "THREE_KINGDOMS_KOREA":
        "삼국시대 시작 및 종료 기준 확인",

    "SPRING_AUTUMN_WARRING_STATES":
        "통합 시대와 개별 시대 범위 구분",

    "COLD_WAR":
        "시작 연도 기준 차이",

    "QING":
        "1616/1636/1644 시작 기준 구분",

    "ROMAN_EMPIRE":
        "제정 로마와 동서로마 범위 구분",

    "MEDIEVAL_EUROPE":
        "중세 종료 기준의 다양성",

    "MONGOL_EMPIRE":
        "제국 분열 및 종료 기준 검토",

    "US_PROHIBITION":
        "금주법 제정과 실제 시행 기간 구분",

    "INDUSTRIAL_REVOLUTION":
        "설명과 시간 속성 불일치",

    "SCIENTIFIC_REVOLUTION":
        "관례적 역사 범위",

    "AGE_OF_DISCOVERY":
        "관례적 시작 및 종료 기준",

    "BRITISH_EMPIRE":
        "설명과 시작 연도 속성 불일치",

    "RUSSIAN_REVOLUTION":
        "1905년 혁명 및 1917년 혁명 구분",

    "APRIL_REVOLUTION_KOREA":
        "사건 발생 시점과 전체 운동 기간 구분",

    "EDO_PERIOD":
        "시대와 막부의 종료 기준 구분",

    "OTTOMAN_EMPIRE":
        "관례적 건국 연대 및 복수 시작값",

    "FIRST_OPIUM_WAR":
        "전쟁 시작 기준 확인",
}


# 명백한 작품 유형에 대한 방어적 검사.
# 모든 Wikidata 작품 유형을 포괄하는 분류기는 아님.

WORK_TYPES = {
    "Q11424",       # film
    "Q5398426",     # television series
    "Q21191270",    # television episode
    "Q15416",       # television program
    "Q7725634",     # literary work
    "Q3331189",     # edition
    "Q13442814",    # scholarly article
    "Q21481766",    # scholarly chapter
    "Q7889",        # video game
    "Q838948",      # work of art
    "Q4167410",     # disambiguation page
}


TIME_PROPERTIES = [
    "P580",
    "P582",
    "P571",
    "P576",
    "P585",
]


# ==================================================
# 3. 공통 함수
# ==================================================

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


def load_entity(qid):

    if not qid:
        return None, None

    for folder in CACHE_DIRS:

        path = folder / f"{qid}.json"

        if not path.exists():
            continue

        record = read_json(path)

        entity = record.get("entity")

        if (
            isinstance(entity, dict)
            and entity.get("id") == qid
            and "missing" not in entity
            and isinstance(entity.get("claims"), dict)
        ):

            return entity, {
                "path": str(path.relative_to(ROOT)),
                "sha256": hashlib.sha256(
                    path.read_bytes()
                ).hexdigest(),
                "collected_at": record.get(
                    "collected_at"
                ),
            }

    return None, None


def values(entity, pid):

    result = []

    for statement in entity.get(
        "claims", {}
    ).get(pid, []):

        if statement.get("rank") == "deprecated":
            continue

        snak = statement.get("mainsnak", {})

        if snak.get("snaktype") != "value":
            continue

        value = snak.get(
            "datavalue", {}
        ).get("value")

        if isinstance(value, dict):

            result.append({
                "statement_id": statement.get("id"),
                "rank": statement.get("rank"),
                "value": value,
                "qualifiers": statement.get(
                    "qualifiers", {}
                ),
                "references": statement.get(
                    "references", []
                ),
            })

    return result


def language_names(entity, field):

    result = []

    for lang in ("ko", "en"):

        value = entity.get(
            field, {}
        ).get(lang)

        if isinstance(value, dict):
            result.append(value["value"])

        elif isinstance(value, list):
            result.extend(
                v["value"] for v in value
            )

    return sorted(set(result))


# ==================================================
# 4. 시간 속성 초안
# ==================================================

def pick_year(statements, pid, flags):

    if not statements:
        return None

    raw_times = {
        r["value"].get("time")
        for r in statements
    }

    if len(raw_times) > 1:
        flags.add(f"MULTIPLE_VALUES_{pid}")

    preferred = [
        r for r in statements
        if r["rank"] == "preferred"
    ]

    selected = preferred or statements

    years = set()

    for row in selected:

        value = row["value"]

        if (value.get("precision") or 0) < 9:

            flags.add(f"LOW_PRECISION_{pid}")
            return None

        time = value.get("time", "")

        match = re.match(
            r"^([+-]\d+)-", time
        )

        if not match:

            flags.add(f"INVALID_TIME_{pid}")
            return None

        year = int(match.group(1))

        # 기원전 원본값은 보존하되
        # 최종 연도 좌표 규칙 확정 전 자동 변환하지 않음.

        if year <= 0:

            flags.add("BCE_COORDINATE_REVIEW")
            return None

        if value.get("before") or value.get("after"):

            flags.add(f"TIME_UNCERTAINTY_{pid}")

        if row["qualifiers"]:

            flags.add(f"QUALIFIERS_PRESENT_{pid}")

        years.add(year)

    if len(years) != 1:

        flags.add(f"AMBIGUOUS_YEAR_{pid}")
        return None

    return next(iter(years))


def draft_range(code, kind, times, flags):

    if code in LEGACY_RANGES:

        start, end = LEGACY_RANGES[code]

        return {
            "start_year": start,
            "end_year_exclusive": end + 1,
            "range_basis": "PRESERVED_LEGACY_RANGE",
        }

    # STATE와 PERIOD/EVENT의 시간 속성을 구분함.
    # 서로 다른 속성의 시작·종료를 임의로 조합하지 않음.

    pairs = (
        [("P571", "P576"), ("P580", "P582")]
        if kind == "STATE"
        else [("P580", "P582"), ("P571", "P576")]
    )

    complete = []

    for start_pid, end_pid in pairs:

        start = pick_year(
            times[start_pid],
            start_pid,
            flags,
        )

        end = pick_year(
            times[end_pid],
            end_pid,
            flags,
        )

        if start is None or end is None:
            continue

        if start > end:

            flags.add("INVALID_INTERVAL")
            continue

        complete.append({
            "start_year": start,
            "end_year_exclusive": end + 1,
            "range_basis":
                f"WIKIDATA_DRAFT_{start_pid}_{end_pid}",
        })

    if complete:

        distinct_ranges = {
            (
                r["start_year"],
                r["end_year_exclusive"],
            )
            for r in complete
        }

        if len(distinct_ranges) > 1:

            flags.add("PROPERTY_PAIR_DISAGREEMENT")

        return complete[0]

    if times["P585"]:

        flags.add("POINT_IN_TIME_ONLY")

    flags.add("NO_COMPLETE_INTERVAL")

    return {
        "start_year": None,
        "end_year_exclusive": None,
        "range_basis": "UNRESOLVED",
    }


# ==================================================
# 5. 사전 초안 생성
# ==================================================

def build_draft(row):

    code = row["era_code"]

    qid = REVIEW_QIDS.get(
        code,
        row.get("preferred_review_candidate"),
    )

    # 기존 시대 종류 복원.
    # 명시된 기존 STATE / EVENT 외에는 PERIOD.

    kind = row.get("era_kind_hint")

    if not kind:

        if code in {
            "BALHAE", "BAEKJE", "NORTHERN_SONG",
            "GOGURYEO", "TANG", "MING", "YUAN",
            "QING", "SILLA", "MONGOL_EMPIRE",
            "ROMAN_EMPIRE", "GORYEO",
            "KOREAN_EMPIRE", "JOSEON",
        }:

            kind = "STATE"

        elif code in {
            "KOREAN_WAR", "WW1", "WW2",
        }:

            kind = "EVENT"

        else:
            kind = "PERIOD"

    flags = set()

    entity, source = load_entity(qid)

    if entity is None:

        flags.add(
            "QID_UNRESOLVED"
            if qid is None
            else "ENTITY_CACHE_MISSING"
        )

        entity = {}

    p31 = sorted({
        r["value"]["id"]
        for r in values(entity, "P31")
        if "id" in r["value"]
    })

    if not p31:

        flags.add("P31_MISSING")

    if set(p31) & WORK_TYPES:

        flags.add("WORK_ENTITY_TYPE")

    times = {
        pid: values(entity, pid)
        for pid in TIME_PROPERTIES
    }

    interval = draft_range(
        code,
        kind,
        times,
        flags,
    )

    note = RANGE_NOTES.get(code)

    if note:

        flags.add("HISTORICAL_SCOPE_REVIEW")

    if code in LEGACY_RANGES:

        flags.add("LEGACY_RANGE_PRESERVED")

    return {

        "era_code": code,

        "era_kind": kind,

        "group_source": row["group_source"],

        "search_query": row.get("search_query"),

        "qid_candidate": qid,

        "labels": language_names(
            entity, "labels"
        ),

        "descriptions": language_names(
            entity, "descriptions"
        ),

        "alias_candidates": language_names(
            entity, "aliases"
        ),

        "p31": p31,

        "p361_candidates": sorted({
            r["value"]["id"]
            for r in values(entity, "P361")
            if "id" in r["value"]
        }),

        **interval,

        "wikidata_values_seen": times,

        "review_flags": sorted(flags),

        "review_note": note,

        "review_priority":
            "FOCUSED_REVIEW"
            if flags
            else "QUICK_CHECK",

        "identity_status": "PENDING",

        "range_status": "PENDING",

        "year_range_filterable": False,

        "temporal_conflict_eligible": False,

        "source": source,
    }


# ==================================================
# 6. 실행 및 저장
# ==================================================

def main():

    plan = read_json(PLAN)

    if len(plan) != 50:

        raise RuntimeError("예상 시대 그룹 수 불일치")

    drafts = [
        build_draft(row)
        for row in plan
    ]

    codes = [
        row["era_code"]
        for row in drafts
    ]

    if len(codes) != len(set(codes)):

        raise RuntimeError("중복 시대 코드")

    print("=== 역사 지식 사전 검토표 ===")

    for row in drafts:

        print(
            row["era_code"],
            "|", row["qid_candidate"] or "-",
            "|", row["start_year"],
            "|", row["end_year_exclusive"],
            "|", row["review_priority"],
            "|", ",".join(row["review_flags"]) or "-",
        )

    report = {

        "version": VERSION,

        "input_sha256": hashlib.sha256(
            PLAN.read_bytes()
        ).hexdigest(),

        "total_groups": len(drafts),

        "qid_candidates": sum(
            r["qid_candidate"] is not None
            for r in drafts
        ),

        "cached_qid_candidates": sum(
            r["source"] is not None
            for r in drafts
        ),

        "complete_draft_ranges": sum(
            r["start_year"] is not None
            and r["end_year_exclusive"] is not None
            for r in drafts
        ),

        "review_priority": dict(Counter(
            r["review_priority"]
            for r in drafts
        )),

        "flag_counts": dict(Counter(
            flag
            for r in drafts
            for flag in r["review_flags"]
        )),

        "approved_qids": 0,
        "approved_ranges": 0,

        "wikidata_api_called": False,
        "llm_api_called": False,
        "db_changed": False,
    }

    write_json(
        OUT / "10_historical_era_draft.json",
        drafts,
    )

    write_json(
        OUT / "10_draft_summary.json",
        report,
    )

    print("\n=== SUMMARY ===")

    print(json.dumps(
        report,
        ensure_ascii=False,
        indent=2,
    ))


if __name__ == "__main__":
    main()