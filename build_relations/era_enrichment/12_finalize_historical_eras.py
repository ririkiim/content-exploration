"""
역사 지식 사전 및 승인 별칭 정책 구축.

- 기존 시대 범위 확정안 재사용
- 명시적인 역사 별칭 사전 관리
- 다의적 표현 자동 매핑 보류
- 기존 별칭과 신규 별칭 충돌 검사
- QID 개별 검토 예외 관리
- 원본 및 정책 SHA-256 기록
- API 호출 없음
- DB 변경 없음
"""

import json
import hashlib

from pathlib import Path
from collections import defaultdict, Counter

from era_rules import normalize


ROOT = Path(__file__).resolve().parents[2]

BASE = ROOT / "data/enrichment/era_enrichment"
OUT = BASE / "08_era_extension_v1"

BASE_BUILD_ID = "20261127T095456Z_b8187880"

PROPOSAL = OUT / "11_curated_era_proposal.json"

BASE_ALIASES = (
    BASE / "05_era_dictionary_v1"
    / BASE_BUILD_ID / "era_aliases.jsonl"
)

CURATED = (
    ROOT / "build_relations/era_enrichment/curated"
)

VERSION = "historical-era-curated-v1"


# ==================================================
# 1. 수동 관리 역사 별칭
# ==================================================

# Wikidata 별칭 전체를 사용하지 않음.
# 의미가 구체적으로 확인되는 표현만 관리함.

ALIASES = {

    "KOREAN_WAR": [
        "한국전쟁", "Korean War",
        "6·25전쟁", "6.25전쟁", "육이오전쟁",
    ],

    "WW1": [
        "제1차세계대전", "1차세계대전",
        "1차대전", "World War I",
        "First World War", "WW1", "WWI",
    ],

    "WW2": [
        "제2차세계대전", "2차세계대전",
        "2차대전", "World War II",
        "Second World War", "WW2", "WWII",
    ],

    "COLD_WAR": [
        "냉전", "냉전시대", "Cold War",
    ],

    "UNIFIED_SILLA": [
        "통일신라", "통일신라시대",
        "Unified Silla", "Later Silla",
    ],

    "SPRING_AUTUMN_WARRING_STATES": [
        "춘추전국시대", "춘추전국",
        "Spring and Autumn Warring States Period",
    ],

    "ANCIENT_ROME": [
        "고대로마", "Ancient Rome",
    ],

    "GREAT_DEPRESSION": [
        "대공황", "Great Depression",
    ],

    "MEDIEVAL_EUROPE": [
        "중세유럽", "유럽중세",
        "Medieval Europe", "European Middle Ages",
    ],

    "US_PROHIBITION": [
        "미국금주법", "미국금주법시대",
        "Prohibition in the United States",
    ],

    "BALHAE": [
        "발해", "발해시대", "Balhae",
    ],

    "BAEKJE": [
        "백제", "백제시대", "Baekje",
    ],

    "NORTHERN_SONG": [
        "북송", "북송시대", "Northern Song dynasty",
    ],

    "GOGURYEO": [
        "고구려", "고구려시대", "Goguryeo",
    ],

    "TANG": [
        "당나라", "당왕조", "Tang dynasty",
    ],

    "MING": [
        "명나라", "명왕조", "Ming dynasty",
    ],

    "YUAN": [
        "원나라", "원왕조", "Yuan dynasty",
    ],

    "QING": [
        "청나라", "청왕조", "Qing dynasty",
    ],

    "SILLA": [
        "신라시대", "신라왕조",
        "Silla dynasty", "Kingdom of Silla",
    ],

    "MONGOL_EMPIRE": [
        "몽골제국", "Mongol Empire",
    ],

    "ROMAN_EMPIRE": [
        "로마제국", "Roman Empire",
        "제정로마",
    ],

    "GORYEO": [
        "고려시대", "고려왕조",
        "Goryeo dynasty", "Kingdom of Goryeo",
    ],

    "KOREAN_EMPIRE": [
        "대한제국", "대한제국시대",
        "Korean Empire",
    ],

    "JOSEON": [
        "조선시대", "조선왕조",
        "Joseon dynasty", "Joseon period",
    ],

    "JAPANESE_COLONIAL_KOREA": [
        "일제강점기", "일제강점시대",
        "Korea under Japanese rule",
    ],

    "ANCIENT_GREECE": [
        "고대그리스", "Ancient Greece",
    ],

    "THREE_KINGDOMS_KOREA": [
        "한국삼국시대", "한국의삼국시대",
        "Three Kingdoms of Korea",
    ],

    "THREE_KINGDOMS_UNIFICATION": [
        "삼국통일", "신라의삼국통일",
        "신라삼국통일",
    ],

    "MANCHURIAN_INVASION": [
        "일본의만주침략", "일본의만주침공",
        "Japanese invasion of Manchuria",
    ],

    "GOJOSEON": [
        "고조선", "고조선시대", "Gojoseon",
    ],

    "INDUSTRIAL_REVOLUTION": [
        "산업혁명", "Industrial Revolution",
    ],

    "SCIENTIFIC_REVOLUTION": [
        "과학혁명", "Scientific Revolution",
    ],

    "AGE_OF_DISCOVERY": [
        "대항해시대", "Age of Discovery",
    ],

    "CULTURAL_REVOLUTION": [
        "문화대혁명", "중국문화대혁명",
        "Chinese Cultural Revolution",
    ],

    "HUNDRED_YEARS_WAR": [
        "백년전쟁", "Hundred Years' War",
    ],

    "FRENCH_REVOLUTION": [
        "프랑스혁명", "French Revolution",
    ],

    "FIRST_SINO_JAPANESE_WAR": [
        "청일전쟁", "First Sino-Japanese War",
    ],

    "SECOND_SINO_JAPANESE_WAR": [
        "중일전쟁", "Second Sino-Japanese War",
    ],

    "RUSSO_JAPANESE_WAR": [
        "러일전쟁", "Russo-Japanese War",
    ],

    "VIETNAM_WAR": [
        "베트남전쟁", "월남전쟁", "Vietnam War",
    ],

    "PACIFIC_WAR": [
        "태평양전쟁", "Pacific War",
    ],

    "AMERICAN_CIVIL_WAR": [
        "미국남북전쟁", "American Civil War",
        "U.S. Civil War",
    ],

    "RUSSIAN_REVOLUTION": [
        "1917년러시아혁명",
        "Russian Revolution of 1917",
    ],

    "XINHAI_REVOLUTION": [
        "신해혁명", "Xinhai Revolution",
    ],

    "APRIL_REVOLUTION_KOREA": [
        "4·19혁명", "4.19혁명", "4 19혁명",
        "사일구혁명", "April Revolution in Korea",
    ],

    "FIRST_OPIUM_WAR": [
        "제1차아편전쟁", "1차아편전쟁",
        "First Opium War",
    ],

    "SECOND_OPIUM_WAR": [
        "제2차아편전쟁", "2차아편전쟁",
        "Second Opium War",
    ],

    "EDO_PERIOD": [
        "에도시대", "에도막부시대", "Edo period",
    ],

    "OTTOMAN_EMPIRE": [
        "오스만제국", "Ottoman Empire",
    ],

    "BRITISH_EMPIRE": [
        "대영제국", "British Empire",
    ],
}


# ==================================================
# 2. 자동 시대 매핑 제외·보류 정책
# ==================================================

EXCLUDED_ALIASES = {
    "한국": "일반 국가명",
    "korea": "일반 국가명",
    "civil war": "일반 내전 유형",
    "world war": "특정 세계대전 불명확",
}

CONTEXT_REQUIRED = {
    "조선": "역사적 국가 및 다른 의미 구분",
    "joseon": "조선과 고조선 범위 구분",
    "고려": "고려 및 동음이의 표현 구분",
    "goryeo": "역사적 엔터티 문맥 확인",
    "신라": "역사적 국가 문맥 확인",
    "silla": "다국어 동음이의어",
    "삼국": "한국사와 중국사 구분",
    "삼국시대": "한국사와 중국사 구분",
    "전국시대": "중국과 일본 시대 구분",
    "남북전쟁": "미국 내전 여부 확인",
    "아편전쟁": "1차와 2차 구분",
    "러시아혁명": "1905년과 1917년 구분",
    "Russian Revolution": "사건 범위 구분",
    "April Revolution": "다른 국가 혁명과 구분",
    "만주사변": "만주 침공과 사건 범위 구분",
    "중세": "지역적 시대 범위 확인",
    "Middle Ages": "지역적 시대 범위 확인",
    "6.25": "숫자 표현의 문맥 확인",
    "6·25": "숫자 표현의 문맥 확인",
    "19혁명": "원본 키워드 확인 필요",
    "25전쟁": "원본 키워드 확인 필요",
}


# ==================================================
# 3. QID 개별 검토 및 범위 차이
# ==================================================

QID_EXCEPTIONS = {
    "JAPANESE_COLONIAL_KOREA": "Q503585",
    "BRITISH_EMPIRE": "Q8680",
}

# 사전에서 선택한 기간과 Wikidata 엔터티의
# 전체 범위가 반드시 동일하지 않은 항목.

QID_REFERENCE_ONLY = {
    "ROMAN_EMPIRE":
        "395년까지의 제정 로마 범위를 선택함",

    "RUSSIAN_REVOLUTION":
        "1917년 중심 범위를 선택함",

    "US_PROHIBITION":
        "법률 엔터티와 실제 시행 기간 구분",
}


# ==================================================
# 4. 공통 함수
# ==================================================

def sha256(path):

    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


def read_json(path):

    return json.loads(
        path.read_text(encoding="utf-8")
    )


def read_jsonl(path):

    with path.open(encoding="utf-8") as f:

        return [
            json.loads(line)
            for line in f
            if line.strip()
        ]


def write_immutable_json(path, value):

    content = json.dumps(
        value,
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    ) + "\n"

    if path.exists():

        if path.read_text(
            encoding="utf-8"
        ) != content:

            raise RuntimeError(
                f"기존 버전과 내용 불일치: {path}\n"
                "정책 변경 시 새 버전을 생성할 것"
            )

        return "UNCHANGED"

    temp = path.with_suffix(".json.tmp")

    temp.write_text(
        content,
        encoding="utf-8",
    )

    temp.replace(path)

    return "CREATED"


# ==================================================
# 5. 역사 사전 구성
# ==================================================

def main():

    proposals = read_json(PROPOSAL)

    codes = {
        r["era_code"] for r in proposals
    }

    if len(proposals) != 50 or len(codes) != 50:
        raise RuntimeError("시대 그룹 수 불일치")

    if codes != set(ALIASES):

        raise RuntimeError(
            "시대 별칭 정책 누락: "
            f"{codes ^ set(ALIASES)}"
        )

    excluded = {
        normalize(k): v
        for k, v in EXCLUDED_ALIASES.items()
    }

    held = {
        normalize(k): v
        for k, v in CONTEXT_REQUIRED.items()
    }

    old_index = defaultdict(set)

    for row in read_jsonl(BASE_ALIASES):

        if row.get("searchable"):

            old_index[
                normalize(row["normalized_alias"])
            ].add(row["era_code"])

    new_index = defaultdict(set)

    for code, aliases in ALIASES.items():

        for alias in aliases:

            key = normalize(alias)

            if key:
                new_index[key].add(code)

    accepted = []
    conflicts = []

    for code, aliases in sorted(ALIASES.items()):

        for alias in sorted(set(aliases)):

            key = normalize(alias)

            if not key:
                raise RuntimeError("빈 별칭")

            combined = (
                old_index.get(key, set())
                | new_index[key]
            )

            if key in excluded:
                status = "EXCLUDED"

            elif key in held:
                status = "CONTEXT_REQUIRED"

            elif len(combined) != 1:
                status = "ALIAS_COLLISION"

            else:
                status = "CURATED_ALIAS"

            record = {
                "alias": alias,
                "normalized_alias": key,
                "era_code": code,
                "status": status,
                "candidate_eras": sorted(combined),
            }

            if status == "CURATED_ALIAS":
                accepted.append(record)

            else:
                conflicts.append(record)

    by_code = defaultdict(set)

    for row in accepted:

        by_code[row["era_code"]].add(
            row["alias"]
        )

    result = []

    for row in proposals:

        code = row["era_code"]
        qid = row["wikidata_qid_candidate"]

        status = row["identity_status"]

        if qid is None:

            qid_status = "NO_QID"

        elif code in QID_REFERENCE_ONLY:

            qid_status = "REFERENCE_ONLY"

        elif status == "CANDIDATE_CHECK_PASS":

            qid_status = "CURATED_CANDIDATE"

        elif QID_EXCEPTIONS.get(code) == qid:

            qid_status = "CURATED_EXCEPTION"

        else:

            qid_status = "HOLD"

        range_policy = row["range_policy"]

        if range_policy in {
            "YEAR_RANGE", "POINT_YEAR"
        }:

            intended_usage = "YEAR_FILTER_CANDIDATE"

        elif range_policy in {
            "APPROXIMATE", "LEGACY"
        }:

            intended_usage = "APPROXIMATE_ONLY"

        else:

            intended_usage = "LABEL_ONLY"

        result.append({

            **row,

            "qid_status": qid_status,

            "qid_reference_note":
                QID_REFERENCE_ONLY.get(code),

            "approved_aliases": sorted(
                by_code[code]
            ),

            "intended_range_usage":
                intended_usage,

            "approval_status":
                "CURATED_POLICY",

            # 실제 서비스 활성화는
            # DB 통합 검증 이후 별도로 수행함.

            "year_range_filterable": False,

            "temporal_conflict_eligible": False,
        })

    result.sort(
        key=lambda r: r["era_code"]
    )

    normalized_index = defaultdict(set)

    for row in accepted:

        normalized_index[
            row["normalized_alias"]
        ].add(row["era_code"])

    if any(
        len(v) != 1
        for v in normalized_index.values()
    ):

        raise RuntimeError(
            "승인 별칭에 충돌 존재"
        )

    CURATED.mkdir(
        parents=True,
        exist_ok=True,
    )

    dictionary = {

        "policy_version": VERSION,

        "base_build_id": BASE_BUILD_ID,

        "year_coordinate":
            "ASTRONOMICAL_YEAR_NUMBERING",

        "interval_type":
            "HALF_OPEN",

        "proposal_sha256": sha256(PROPOSAL),

        "base_aliases_sha256": sha256(BASE_ALIASES),

        "policy_code_sha256": sha256(Path(__file__)),

        "eras": result,

        "excluded_aliases": EXCLUDED_ALIASES,

        "context_required_aliases": CONTEXT_REQUIRED,

        "alias_conflicts": conflicts,

        "service_activated": False,
    }

    path = CURATED / "historical_eras_v1.json"

    write_status = write_immutable_json(
        path, dictionary
    )

    report = {

        "policy_version": VERSION,

        "dictionary_sha256": sha256(path),

        "write_status": write_status,

        "total_eras": len(result),

        "alias_records": len(accepted),

        "unique_normalized_aliases":
            len(normalized_index),

        "alias_conflict_count": len(conflicts),

        "excluded_aliases": len(excluded),

        "context_required_aliases": len(held),

        "qid_status": dict(Counter(
            r["qid_status"] for r in result
        )),

        "intended_range_usage": dict(Counter(
            r["intended_range_usage"]
            for r in result
        )),

        "db_changed": False,
        "wikidata_api_called": False,
        "llm_api_called": False,
        "service_activated": False,
    }

    print("=== 별칭 충돌 및 보류 ===")

    for row in conflicts:

        print(json.dumps(
            row, ensure_ascii=False
        ))

    print("\n=== SUMMARY ===")

    print(json.dumps(
        report,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n저장:", path)


if __name__ == "__main__":
    main()