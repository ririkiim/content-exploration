"""
역사 지식 사전 확정안 생성.

- 기존 Wikidata 초안 재사용
- 역사적 범위 정책 명시
- 기존 확정 범위 원본 보존
- QID 유형 및 명칭 방어적 검사
- 기원전 연도 좌표 변환
- 원본 및 정책 해시 기록
- API 호출 없음
- DB 변경 없음
"""

import json
import hashlib
import re

from pathlib import Path
from collections import Counter

from era_rules import normalize, LEGACY_RANGES


ROOT = Path(__file__).resolve().parents[2]

BASE = ROOT / "data/enrichment/era_enrichment"
OUT = BASE / "08_era_extension_v1"

DRAFT = OUT / "10_historical_era_draft.json"

BASE_BUILD_ID = "20261127T095456Z_b8187880"

BASE_NODES = (
    BASE / "05_era_dictionary_v1"
    / BASE_BUILD_ID / "era_nodes.jsonl"
)

VERSION = "historical-era-curation-v1"


# ==========================================
# 1. 역사적 범위 정책
# ==========================================

# 시작·종료 모두 역사적 표기 기준.
# 종료 연도 포함.
# 음수는 BCE를 의미함.

OVERRIDES = {
    "UNIFIED_SILLA": (
        668, 935, "CONVENTIONAL"
    ),
    "SILLA": (
        -57, 935, "TRADITIONAL_START"
    ),
    "GOGURYEO": (
        -37, 668, "TRADITIONAL_START"
    ),
    "BAEKJE": (
        -18, 660, "TRADITIONAL_START"
    ),
    "THREE_KINGDOMS_KOREA": (
        -57, 668, "CONVENTIONAL"
    ),
    "SPRING_AUTUMN_WARRING_STATES": (
        -770, -221, "CONVENTIONAL"
    ),
    "ANCIENT_ROME": (
        -753, 476, "TRADITIONAL_START"
    ),
    "ROMAN_EMPIRE": (
        -27, 395, "CURATED_SCOPE"
    ),
    "MEDIEVAL_EUROPE": (
        476, 1500, "APPROXIMATE"
    ),
    "COLD_WAR": (
        1947, 1991, "CONVENTIONAL"
    ),
    "INDUSTRIAL_REVOLUTION": (
        1760, 1840, "APPROXIMATE"
    ),
    "QING": (
        1636, 1912, "CURATED_SCOPE"
    ),
    "RUSSIAN_REVOLUTION": (
        1917, 1917, "POINT_YEAR"
    ),
    "APRIL_REVOLUTION_KOREA": (
        1960, 1960, "POINT_YEAR"
    ),
}


UNRESOLVED = {
    "GOJOSEON":
        "전승적 시작 연대와 역사적 범위 구분 필요",

    "ANCIENT_GREECE":
        "문명 범위 및 시대 구분의 불확실성",

    "THREE_KINGDOMS_UNIFICATION":
        "668년과 676년 등 사건 범위 정의 필요",
}


# 명확한 연도 수준 범위로 사용할 후보.
# 최종 DB 반영 전까지는 활성화하지 않음.

YEAR_RANGE_CANDIDATES = {
    "KOREAN_WAR",
    "WW1",
    "WW2",
    "BALHAE",
    "NORTHERN_SONG",
    "TANG",
    "MING",
    "YUAN",
    "MANCHURIAN_INVASION",
    "CULTURAL_REVOLUTION",
    "HUNDRED_YEARS_WAR",
    "FRENCH_REVOLUTION",
    "FIRST_SINO_JAPANESE_WAR",
    "SECOND_SINO_JAPANESE_WAR",
    "RUSSO_JAPANESE_WAR",
    "VIETNAM_WAR",
    "PACIFIC_WAR",
    "AMERICAN_CIVIL_WAR",
    "XINHAI_REVOLUTION",
    "SECOND_OPIUM_WAR",
}


# ==========================================
# 2. 신규 시대의 표준 명칭
# ==========================================

NEW_LABELS = {
    "GOJOSEON": "고조선",
    "INDUSTRIAL_REVOLUTION": "산업혁명",
    "SCIENTIFIC_REVOLUTION": "과학혁명",
    "AGE_OF_DISCOVERY": "대항해시대",
    "CULTURAL_REVOLUTION": "문화대혁명",
    "HUNDRED_YEARS_WAR": "백년전쟁",
    "FRENCH_REVOLUTION": "프랑스혁명",
    "FIRST_SINO_JAPANESE_WAR": "청일전쟁",
    "SECOND_SINO_JAPANESE_WAR": "중일전쟁",
    "RUSSO_JAPANESE_WAR": "러일전쟁",
    "VIETNAM_WAR": "베트남전쟁",
    "PACIFIC_WAR": "태평양전쟁",
    "AMERICAN_CIVIL_WAR": "미국 남북전쟁",
    "RUSSIAN_REVOLUTION": "러시아혁명",
    "XINHAI_REVOLUTION": "신해혁명",
    "APRIL_REVOLUTION_KOREA": "4·19혁명",
    "FIRST_OPIUM_WAR": "제1차 아편전쟁",
    "SECOND_OPIUM_WAR": "제2차 아편전쟁",
    "EDO_PERIOD": "에도시대",
    "OTTOMAN_EMPIRE": "오스만제국",
    "BRITISH_EMPIRE": "대영제국",
}


# ==========================================
# 3. 명칭·유형 검토 정책
# ==========================================

HISTORICAL_TYPES = {
    "Q11514315",  # historical period
    "Q6428674",   # era
    "Q17522177",  # age
    "Q13418847",  # historical event
    "Q3024240",   # historical country
    "Q48349",     # empire
    "Q164950",    # dynasty
    "Q12857432",  # Chinese dynasty
    "Q50068795",  # historical Chinese state
    "Q28171280",  # ancient civilization
    "Q198",       # war
    "Q103495",    # world war
    "Q10931",     # revolution
    "Q467011",    # invasion
    "Q718893",    # theater of war
    "Q8465",      # civil war
    "Q864113",    # proxy war
}

WORK_TYPES = {
    "Q11424",
    "Q5398426",
    "Q21191270",
    "Q15416",
    "Q7725634",
    "Q3331189",
    "Q13442814",
    "Q21481766",
    "Q7889",
    "Q838948",
    "Q4167410",
}

EXTRA_NAMES = {
    "MANCHURIAN_INVASION": [
        "일본의 만주 침공",
        "일본의 만주 침략",
    ],
    "JAPANESE_COLONIAL_KOREA": [
        "일제강점기",
        "Korea under Japanese rule",
    ],
}

# 별칭 자동 등록 대상이 아니라
# 별도 의미 검토 대상임.

AMBIGUOUS_ALIASES = {
    "조선",
    "고려",
    "신라",
    "joseon",
    "silla",
    "삼국",
    "전국시대",
    "남북전쟁",
    "아편전쟁",
    "world war",
    "만주사변",
}


# ==========================================
# 4. 공통 함수
# ==========================================

def sha256(path):
    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


def coordinate(year):

    if year == 0:
        raise ValueError(
            "역사적 표기에 0년은 없음"
        )

    return year + 1 if year < 0 else year


def review_name(value):

    # QID 후보 검토에만 사용하는 보조 정규화.
    # 실제 개념 매핑 규칙과 분리함.

    value = re.sub(
        r"\([^()]*\)\s*$",
        "",
        str(value or "")
    )

    return re.sub(
        r"[·.]",
        "",
        normalize(value)
    )


def check_identity(row, expected_names):

    flags = []

    if not row["qid_candidate"]:
        return "NO_CANDIDATE", flags

    if not row["source"]:
        flags.append("CACHE_MISSING")

    p31 = set(row["p31"])

    if p31 & WORK_TYPES:
        flags.append("WORK_ENTITY_TYPE")

    if not p31 & HISTORICAL_TYPES:

        # 금주법은 법률 엔터티로 표현됨.
        if not (
            row["era_code"] == "US_PROHIBITION"
            and "Q49371" in p31
        ):
            flags.append("TYPE_REVIEW")

    names = {
        review_name(v)
        for v in (
            row["labels"]
            + row["alias_candidates"]
        )
        if v
    }

    expected = {
        review_name(v)
        for v in expected_names
        if v
    }

    if not names & expected:
        flags.append("NAME_REVIEW")

    return (
        "REVIEW_REQUIRED"
        if flags else "CANDIDATE_CHECK_PASS",
        flags,
    )


# ==========================================
# 5. 범위 구성
# ==========================================

def get_range(row, old):

    code = row["era_code"]

    if code in LEGACY_RANGES:

        if old is None:
            raise RuntimeError(
                f"기존 범위 없음: {code}"
            )

        return {
            "start_year": old["start_year"],
            "end_year_exclusive":
                old["end_year_exclusive"],
            "range_basis": "PRESERVED_DB_BUILD",
            "range_policy": "LEGACY",
            "original_precision":
                old["precision"],
        }

    if code in UNRESOLVED:

        return {
            "start_year": None,
            "end_year_exclusive": None,
            "range_basis": "CURATED_UNRESOLVED",
            "range_policy": "UNRESOLVED",
        }

    if code in OVERRIDES:

        start, end, basis = OVERRIDES[code]

        return {
            "start_year": coordinate(start),
            "end_year_exclusive":
                coordinate(end) + 1,
            "range_basis": basis,
            "range_policy": (
                "POINT_YEAR"
                if basis == "POINT_YEAR"
                else "APPROXIMATE"
            ),
            "historical_start_year": start,
            "historical_end_year": end,
        }

    start = row["start_year"]
    end = row["end_year_exclusive"]

    return {
        "start_year": start,
        "end_year_exclusive": end,
        "range_basis": row["range_basis"],
        "range_policy": (
            "UNRESOLVED"
            if start is None or end is None
            else (
                "YEAR_RANGE"
                if code in YEAR_RANGE_CANDIDATES
                else "APPROXIMATE"
            )
        ),
    }


# ==========================================
# 6. 사전 확정안 생성
# ==========================================

def main():

    drafts = json.loads(
        DRAFT.read_text(encoding="utf-8")
    )

    original = {}

    with BASE_NODES.open(
        encoding="utf-8"
    ) as f:

        for line in f:
            row = json.loads(line)
            original[row["era_code"]] = row

    if len(drafts) != 50:
        raise RuntimeError("대상 수 불일치")

    if len({
        r["era_code"] for r in drafts
    }) != 50:
        raise RuntimeError("시대 코드 중복")

    rows = []

    for draft in drafts:

        code = draft["era_code"]
        old = original.get(code)

        if old is None and code not in NEW_LABELS:
            raise RuntimeError(
                f"기존 시대 코드 누락: {code}"
            )

        label = (
            old["canonical_label"]
            if old
            else NEW_LABELS[code]
        )

        kind = (
            old["era_kind"]
            if old
            else draft["era_kind"]
        )

        interval = get_range(draft, old)

        start = interval["start_year"]
        end = interval["end_year_exclusive"]

        if (start is None) != (end is None):
            raise RuntimeError(
                f"불완전한 범위: {code}"
            )

        if start is not None and start >= end:
            raise RuntimeError(
                f"잘못된 범위: {code}"
            )

        identity, flags = check_identity(
            draft,
            [
                label,
                draft["search_query"],
                *EXTRA_NAMES.get(code, []),
            ]
        )

        aliases = sorted(set(
            draft["labels"]
            + draft["alias_candidates"]
            + EXTRA_NAMES.get(code, [])
        ))

        ambiguous = [
            alias for alias in aliases
            if normalize(alias) in {
                normalize(v)
                for v in AMBIGUOUS_ALIASES
            }
        ]

        rows.append({
            "era_code": code,
            "canonical_label": label,
            "era_kind": kind,

            "wikidata_qid_candidate":
                draft["qid_candidate"],

            "identity_status": identity,
            "identity_flags": flags,

            **interval,

            "range_review_note":
                UNRESOLVED.get(
                    code,
                    draft["review_note"]
                ),

            "original_draft_start":
                draft["start_year"],

            "original_draft_end_exclusive":
                draft["end_year_exclusive"],

            "alias_candidates": aliases,

            "ambiguous_alias_candidates":
                ambiguous,

            "approved_aliases": [],

            "p361_candidates":
                draft["p361_candidates"],

            "original_parent_era_code": (
                old.get("parent_era_code")
                if old else None
            ),

            "source": draft["source"],

            "wikidata_values_seen":
                draft["wikidata_values_seen"],

            "approval_status": "PROPOSED",

            "year_range_filterable": False,
            "temporal_conflict_eligible": False,
        })

    report = {
        "policy_version": VERSION,
        "base_build_id": BASE_BUILD_ID,

        "draft_sha256": sha256(DRAFT),
        "base_nodes_sha256": sha256(BASE_NODES),
        "policy_sha256": sha256(Path(__file__)),

        "total_eras": len(rows),

        "identity_status": dict(Counter(
            r["identity_status"] for r in rows
        )),

        "range_policy": dict(Counter(
            r["range_policy"] for r in rows
        )),

        "with_range": sum(
            r["start_year"] is not None
            for r in rows
        ),

        "without_range": sum(
            r["start_year"] is None
            for r in rows
        ),

        "approved_qids": 0,
        "approved_ranges": 0,
        "db_changed": False,
        "wikidata_api_called": False,
        "llm_api_called": False,
    }

    for row in rows:

        print(
            row["era_code"],
            "|", row["wikidata_qid_candidate"],
            "|", row["start_year"],
            "|", row["end_year_exclusive"],
            "|", row["range_policy"],
            "|", row["identity_status"],
            "|", ",".join(
                row["identity_flags"]
            ) or "-"
        )

    for name, value in [
        ("11_curated_era_proposal.json", rows),
        ("11_curated_era_summary.json", report),
    ]:

        path = OUT / name
        temp = path.with_suffix(".json.tmp")

        temp.write_text(
            json.dumps(
                value,
                ensure_ascii=False,
                indent=2
            ),
            encoding="utf-8"
        )

        temp.replace(path)

    print("\n=== SUMMARY ===")

    print(json.dumps(
        report,
        ensure_ascii=False,
        indent=2,
    ))


if __name__ == "__main__":
    main()