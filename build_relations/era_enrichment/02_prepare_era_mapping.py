"""H02. 시대 후보 분류 및 Wikidata 수집 계획 생성.

- 기존 개념 ID 및 역할 유지
- 숫자형 시대는 반열린 구간으로 파싱
- 하위 시대는 상위 시대 범위 참조
- QID 자동 확정 없음
- DB 변경 및 API 호출 없음
"""

import csv
import json
import re
import unicodedata

from pathlib import Path
from collections import Counter, defaultdict


ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data/enrichment/era_enrichment"

CANDIDATES = OUT / "01_era_candidates.csv"
QID_CANDIDATES = OUT / "01_era_qid_candidates.csv"

POLICY_VERSION = "era-mapping-v2"


# ==========================================
# 01. 명명된 시대 및 역사적 국가
# ==========================================

# 구조:
# era_code: (대표 검색어, 시대 유형, 별칭)

ERA_GROUPS = {

    # 한국사
    "GOJOSEON": (
        "고조선", "STATE",
        ["고조선", "gojoseon"]
    ),

    "GOGURYEO": (
        "고구려", "STATE",
        ["고구려", "goguryeo",
         "kingdom of goguryeo, korea"]
    ),

    "BAEKJE": (
        "백제", "STATE",
        ["백제", "baekje"]
    ),

    "SILLA": (
        "신라", "STATE",
        ["신라", "신라시대",
         "silla", "silla dynasty"]
    ),

    "UNIFIED_SILLA": (
        "통일신라", "PERIOD",
        ["통일신라", "unified silla"]
    ),

    "BALHAE": (
        "발해", "STATE",
        ["발해", "balhae"]
    ),

    "GAYA": (
        "가야", "STATE",
        ["가야", "gaya confederacy"]
    ),

    "THREE_KINGDOMS_KOREA": (
        "한국의 삼국시대", "PERIOD",
        ["삼국시대", "three kingdom of korea",
         "three kingdoms of korea"]
    ),

    "NORTH_SOUTH_STATES": (
        "남북국 시대", "PERIOD",
        ["남북국시대", "남북국 시대"]
    ),

    "GORYEO": (
        "고려", "STATE",
        ["고려시대", "goryeo dynasty"]
    ),

    "JOSEON": (
        "조선", "STATE",
        ["조선시대", "조선왕조", "이조시대",
         "joseon", "joseon dynasty",
         "joseon dynasty (1392–1910)"]
    ),

    "KOREAN_EMPIRE": (
        "대한제국", "STATE",
        ["대한제국", "korean empire"]
    ),

    "JAPANESE_COLONIAL_KOREA": (
        "일제강점기", "PERIOD",
        ["일제강점기", "일제시대", "일제치하",
         "japanese occupation of korea"]
    ),

    # 중국사
    "QIN": (
        "진나라", "STATE",
        ["진나라", "qin dynasty"]
    ),

    "HAN": (
        "한나라", "STATE",
        ["한나라", "han dynasty"]
    ),

    "TANG": (
        "당나라", "STATE",
        ["당나라", "tang dynasty"]
    ),

    "SONG": (
        "송나라", "STATE",
        ["송나라", "song dynasty"]
    ),

    "NORTHERN_SONG": (
        "북송", "STATE",
        ["북송", "northern song"]
    ),

    "SOUTHERN_SONG": (
        "남송", "STATE",
        ["남송", "southern song"]
    ),

    "YUAN": (
        "원나라", "STATE",
        ["원나라", "yuan dynasty"]
    ),

    "MING": (
        "명나라", "STATE",
        ["명나라", "ming dynasty"]
    ),

    "QING": (
        "청나라", "STATE",
        ["청나라", "qing dynasty"]
    ),

    "SPRING_AUTUMN_WARRING_STATES": (
        "춘추전국시대", "PERIOD",
        ["춘추전국", "춘추전국시대"]
    ),

    "MONGOL_EMPIRE": (
        "Mongol Empire", "STATE",
        ["몽골제국", "mongol empire"]
    ),

    # 일본사
    "EDO": (
        "에도 시대", "PERIOD",
        ["에도시대", "에도 시대", "edo period"]
    ),

    "MEIJI": (
        "메이지 시대", "PERIOD",
        ["메이지시대", "메이지 시대",
         "meiji era", "meiji period"]
    ),

    "HEIAN": (
        "헤이안 시대", "PERIOD",
        ["헤이안시대", "heian period"]
    ),

    "KAMAKURA": (
        "가마쿠라 시대", "PERIOD",
        ["가마쿠라시대", "kamakura period"]
    ),

    "MUROMACHI": (
        "무로마치 시대", "PERIOD",
        ["무로마치시대", "muromachi period"]
    ),

    # 유럽 및 세계사
    "ROMAN_EMPIRE": (
        "Roman Empire", "STATE",
        ["로마제국", "roman empire"]
    ),

    "ANCIENT_ROME": (
        "Ancient Rome", "PERIOD",
        ["고대로마", "ancient rome"]
    ),

    "ANCIENT_GREECE": (
        "Ancient Greece", "PERIOD",
        ["고대그리스", "ancient greece"]
    ),

    "MEDIEVAL_EUROPE": (
        "Middle Ages", "PERIOD",
        ["중세 유럽", "medieval europe"]
    ),

    "RENAISSANCE": (
        "Renaissance", "PERIOD",
        ["르네상스", "renaissance"]
    ),

    "VICTORIAN_ERA": (
        "Victorian era", "PERIOD",
        ["빅토리아시대", "빅토리아 시대",
         "victorian era"]
    ),

    "US_PROHIBITION": (
        "Prohibition in the United States",
        "PERIOD",
        ["prohibition era"]
    ),

    "COLD_WAR": (
        "Cold War", "PERIOD",
        ["냉전", "냉전시대", "cold war"]
    ),

    "GREAT_DEPRESSION": (
        "Great Depression", "PERIOD",
        ["대공황", "great depression"]
    ),

    "INDUSTRIAL_REVOLUTION": (
        "Industrial Revolution", "PERIOD",
        ["산업혁명", "industrial revolution"]
    ),
}


# ==========================================
# 02. 역사적 사건
# ==========================================

EVENT_GROUPS = {

    "KOREAN_WAR": (
        "한국전쟁", "EVENT",
        ["한국전쟁", "6·25전쟁", "6.25전쟁",
         "korean war", "korean war (1950-53)"]
    ),

    "WW1": (
        "World War I", "EVENT",
        ["제1차세계대전", "제1차 세계대전",
         "world war i", "first world war"]
    ),

    "WW2": (
        "World War II", "EVENT",
        ["제2차세계대전", "제2차 세계대전",
         "제제2차세계대전",
         "world war ii", "second world war"]
    ),

    "THREE_KINGDOMS_UNIFICATION": (
        "삼국통일", "EVENT",
        ["삼국통일"]
    ),

    "MANCHURIAN_INVASION": (
        "일제의 만주 침략", "EVENT",
        ["일제의만주침략"]
    ),
}


# ==========================================
# 03. 하위 시대
# ==========================================

# 구조:
# subperiod_code: (parent_era_code, 별칭)
#
# 독립적인 시작·종료 연도를 만들지 않는다.
# 상위 시대의 범위를 보수적으로 참조한다.

SUBPERIOD_GROUPS = {

    "LATE_GORYEO": (
        "GORYEO",
        ["고려말", "고려말기", "고려 후기",
         "고려후기"]
    ),

    "EARLY_JOSEON": (
        "JOSEON",
        ["조선초기", "조선 초기",
         "조선전기", "조선 전기"]
    ),

    "MIDDLE_JOSEON": (
        "JOSEON",
        ["조선중기", "조선 중기"]
    ),

    "LATE_JOSEON": (
        "JOSEON",
        ["조선후기", "조선 후기"]
    ),

    "END_JOSEON": (
        "JOSEON",
        ["조선말기", "조선 말기",
         "조선시대말엽"]
    ),

    "LATE_COLONIAL_KOREA": (
        "JAPANESE_COLONIAL_KOREA",
        ["일제말기", "일제말엽",
         "일제강점기 말기"]
    ),
}


# ==========================================
# 04. 모호한 표현 및 비시대 표현
# ==========================================

AMBIGUOUS = {

    "고려", "조선", "일제",
    "고대", "중세", "근대", "현대",
    "근현대", "고대중국", "ancient korea",
    "medieval", "ancient kingdom",
    "korean dynasty",
    "japanese occupation",
    "japanese occupation of china",
    "foreign occupation",
    "원시시대", "석기시대",
    "미래시대", "세기말",
    "세계대전", "제3차세계대전",
    "한국전쟁직후", "한국전쟁말",
    "간토대지진조선인학살사건",
    "4차 산업혁명",
    "dynasty", "empire", "제국", "period",
}


NON_ERA = {

    "광고대행사", "광고대행사 ae",
    "유조선", "조선소", "조선업",
    "대우조선", "조선소맨",
    "고려대학교", "고려박물관",
    "조선일보", "조선학교",
    "소녀시대", "한나라당",
    "현대자동차", "현대중공업",
    "울산현대중공업",
    "현대자동차노동조합",
    "현대중공업노조",
    "조선족", "조선인", "고려인",
    "재일조선인", "고려인3세",
    "러시아고려인",
    "삼국사기", "삼국유사",
    "조선왕조실록",
    "고려청자", "고려장",
    "고대유물", "고대유적",
    "제국주의", "반제국주의",
    "period drama", "period piece",
    "시대극", "시대극/사극", "시대물",
    "조선시대수사극",
    "가야금", "지하철기사",
    "일제고사", "헬조선",
    "현대사회", "현대인",
    "현대무용", "근대화", "현대화",
}


def normalize(value):

    value = unicodedata.normalize(
        "NFC", str(value or "")
    )

    return " ".join(
        value.casefold().split()
    )


# ==========================================
# 05. 숫자형 시대 파싱
# ==========================================

def numeric_result(
    classification,
    start=None,
    end=None,
    era_code="",
    is_subperiod=False,
    parent_era_code="",
    note="",
):

    return {
        "classification": classification,
        "start_year": start,
        "end_year_exclusive": end,
        "era_code": era_code,
        "is_subperiod": is_subperiod,
        "parent_era_code": parent_era_code,
        "interval_basis": (
            "PARENT_RANGE"
            if is_subperiod
            else "NUMERIC_RULE"
            if start is not None
            else ""
        ),
        "review_note": note,
    }


def parse_numeric(label):

    # --------------------------------------
    # 연대: 1980s / 1980년대
    # --------------------------------------

    match = re.fullmatch(
        r"(\d{3,4})(s|년대)",
        label,
    )

    if match:

        year = int(match.group(1))
        suffix = match.group(2)

        if year % 10 != 0:

            return numeric_result(
                "NUMERIC_REVIEW",
                note="연대 시작값 확인 필요",
            )

        # 1900년대처럼 10년 또는 100년을
        # 의미할 수 있는 한국어 표현

        if suffix == "년대" and year % 100 == 0:

            return numeric_result(
                "NUMERIC_REVIEW",
                note="연대 또는 세기 범위 모호",
            )

        return numeric_result(
            "NUMERIC_DECADE",
            start=year,
            end=year + 10,
            era_code=f"DECADE_{year}",
        )

    # --------------------------------------
    # 연도: 1987년
    # --------------------------------------

    match = re.fullmatch(
        r"(\d{1,4})년",
        label,
    )

    if match:

        year = int(match.group(1))

        # 2년, 10년, 30년 등은 기간일 가능성

        if year < 100:

            return numeric_result(
                "DURATION_EXCLUDED",
                note="기간 표현으로 판단하여 제외",
            )

        if year < 1000:

            return numeric_result(
                "NUMERIC_REVIEW",
                note="연도 또는 기간인지 확인 필요",
            )

        return numeric_result(
            "NUMERIC_YEAR",
            start=year,
            end=year + 1,
            era_code=f"YEAR_{year}",
        )

    # --------------------------------------
    # 세기 및 세부 시기
    # --------------------------------------

    match = re.fullmatch(
        r"(\d{1,2})세기"
        r"(?:\s*(초기|중기|후기|말기|초|중|말))?",
        label,
    )

    english = re.fullmatch(
        r"(?:(early|mid|late)\s+)?"
        r"(\d{1,2})(st|nd|rd|th)\s+century",
        label,
    )

    century = None
    part = None

    if match:

        century = int(match.group(1))
        part = match.group(2)

    elif english:

        century = int(english.group(2))
        part = english.group(1)

        # 영어 서수 표기 검증

        suffix = english.group(3)

        expected = (
            "th"
            if 11 <= century % 100 <= 13
            else {
                1: "st",
                2: "nd",
                3: "rd",
            }.get(century % 10, "th")
        )

        if suffix != expected:

            return numeric_result(
                "NUMERIC_REVIEW",
                note="영어 서수 표기 확인 필요",
            )

    if century is not None:

        if century < 1:

            return numeric_result(
                "NUMERIC_REVIEW",
                note="유효하지 않은 세기",
            )

        start = (century - 1) * 100 + 1
        end = century * 100 + 1

        parent = f"CENTURY_{century}"

        if part:

            phase = {
                "초": "EARLY",
                "초기": "EARLY",
                "early": "EARLY",
                "중": "MIDDLE",
                "중기": "MIDDLE",
                "mid": "MIDDLE",
                "후기": "LATE",
                "late": "LATE",
                "말": "END",
                "말기": "END",
            }[part]

            return numeric_result(
                "NUMERIC_SUBPERIOD",
                start=start,
                end=end,
                era_code=f"{parent}_{phase}",
                is_subperiod=True,
                parent_era_code=parent,
                note="상위 세기 범위를 보수적으로 참조",
            )

        return numeric_result(
            "NUMERIC_CENTURY",
            start=start,
            end=end,
            era_code=parent,
        )

    # --------------------------------------
    # 기원전 및 복합 시간 표현
    # --------------------------------------

    if re.search(
        r"기원전|\b(?:bc|bce|ad|ce)\b",
        label,
    ):

        return numeric_result(
            "NUMERIC_REVIEW",
            note="기원전 및 연도 체계 확인 필요",
        )

    return None


# ==========================================
# 06. 별칭 인덱스
# ==========================================

def build_alias_indexes():

    groups = {
        **ERA_GROUPS,
        **EVENT_GROUPS,
    }

    alias_index = {}
    subperiod_index = {}

    for code, (_, _, aliases) in groups.items():

        for alias in aliases:

            key = normalize(alias)

            if key in alias_index:

                raise ValueError(
                    f"중복 시대 별칭: {alias}"
                )

            alias_index[key] = code

    for code, (parent, aliases) in (
        SUBPERIOD_GROUPS.items()
    ):

        if parent not in groups:

            raise ValueError(
                f"상위 시대 없음: {parent}"
            )

        for alias in aliases:

            key = normalize(alias)

            if (
                key in alias_index
                or key in subperiod_index
            ):

                raise ValueError(
                    f"중복 하위 시대 별칭: {alias}"
                )

            subperiod_index[key] = (
                code,
                parent,
            )

    return (
        groups,
        alias_index,
        subperiod_index,
    )


# ==========================================
# 07. CSV 입출력
# ==========================================

def read_csv(path):

    with path.open(
        encoding="utf-8-sig",
        newline="",
    ) as f:

        return list(csv.DictReader(f))


def save_csv(path, rows, fields):

    with path.open(
        "w",
        encoding="utf-8-sig",
        newline="",
    ) as f:

        writer = csv.DictWriter(
            f,
            fieldnames=fields,
        )

        writer.writeheader()
        writer.writerows(rows)


# ==========================================
# 08. 개념별 시대 분류
# ==========================================

def classify_candidate(
    row,
    groups,
    alias_index,
    subperiod_index,
):

    label = normalize(
        row["concept_label"]
    )

    item = {
        "concept_id": row["concept_id"],
        "concept_label": row["concept_label"],
        "search_role": row["search_role"],
        "content_count": int(
            row["content_count"]
        ),

        "classification": "",
        "era_code": "",
        "era_kind": "",
        "search_query": "",

        "lookup_era_code": "",
        "parent_era_code": "",
        "is_subperiod": False,

        "start_year": None,
        "end_year_exclusive": None,
        "interval_basis": "",

        "cache_status": row["cache_status"],
        "selected_qid": "",
        "review_status": "PENDING",
        "review_note": "",
    }

    numeric = parse_numeric(label)

    if numeric:

        item.update(numeric)

        if item["start_year"] is not None:

            item["era_kind"] = "PERIOD"
            item["review_status"] = "RULE_PARSED"

        elif (
            item["classification"]
            == "DURATION_EXCLUDED"
        ):

            item["review_status"] = "EXCLUDED"

        return item

    # 하위 시대는 자체 era_code를 보존하되
    # 검색 및 시간 범위는 상위 시대를 참조

    if label in subperiod_index:

        code, parent = (
            subperiod_index[label]
        )

        query, _, _ = groups[parent]

        item.update({
            "classification": "NAMED_SUBPERIOD",
            "era_code": code,
            "era_kind": "PERIOD",
            "search_query": query,
            "lookup_era_code": parent,
            "parent_era_code": parent,
            "is_subperiod": True,
            "interval_basis": "PARENT_RANGE",
            "review_note": (
                "상위 시대 범위 참조; "
                "하위 시대의 정확한 범위는 미확정"
            ),
        })

        return item

    if label in alias_index:

        code = alias_index[label]

        query, kind, _ = groups[code]

        item.update({
            "classification": (
                "EVENT"
                if kind == "EVENT"
                else "NAMED_ERA"
            ),
            "era_code": code,
            "era_kind": kind,
            "search_query": query,
            "lookup_era_code": code,
            "interval_basis": "WIKIDATA",
        })

        # 이름에 포함된 연도를
        # 실제 역사적 기간으로 자동 사용하지 않음

        if label == "joseon dynasty (1392–1910)":

            item["review_note"] = (
                "명칭에 포함된 연도와 "
                "역사적 실체의 범위 차이 검토"
            )

        return item

    if label in AMBIGUOUS:

        item["classification"] = "AMBIGUOUS"

    elif label in NON_ERA:

        item["classification"] = "NON_ERA"
        item["review_status"] = "EXCLUDED"

    else:

        item["classification"] = "MANUAL_REVIEW"

    return item


# ==========================================
# 09. 실행
# ==========================================

def main():

    candidates = read_csv(CANDIDATES)
    qid_rows = read_csv(QID_CANDIDATES)

    (
        groups,
        alias_index,
        subperiod_index,
    ) = build_alias_indexes()

    qid_index = defaultdict(list)

    for row in qid_rows:

        qid_index[
            row["concept_id"]
        ].append(row)

    mappings = []
    group_members = defaultdict(list)

    for row in candidates:

        item = classify_candidate(
            row,
            groups,
            alias_index,
            subperiod_index,
        )

        mappings.append(item)

        lookup = item["lookup_era_code"]

        if lookup:

            group_members[lookup].append(item)

    # --------------------------------------
    # 대표 QID 검색 계획 생성
    # --------------------------------------

    search_plan = []
    grouped_qids = []

    for code, members in group_members.items():

        query, kind, aliases = groups[code]

        unique_qids = defaultdict(list)

        # 하위 시대의 검색 결과는 참고하되
        # 상위 시대 후보와 구별하여 보존

        for member in members:

            for row in qid_index.get(
                member["concept_id"], []
            ):

                unique_qids[row["qid"]].append({
                    **row,
                    "from_subperiod": (
                        member["is_subperiod"]
                    ),
                })

        parent_qids = {
            qid
            for qid, rows in unique_qids.items()
            if any(
                not r["from_subperiod"]
                for r in rows
            )
        }

        search_plan.append({
            "era_code": code,
            "era_kind": kind,
            "search_query": query,

            "expected_aliases": " | ".join(
                sorted(set(
                    [query] + aliases
                ))
            ),

            "member_count": len(members),

            "member_labels": " | ".join(
                m["concept_label"]
                for m in members
            ),

            "subperiod_count": sum(
                m["is_subperiod"]
                for m in members
            ),

            "cached_qid_count": len(unique_qids),
            "parent_cached_qid_count": len(
                parent_qids
            ),

            "search_required": (
                not bool(parent_qids)
            ),

            "selected_qid": "",
            "review_status": "PENDING",
        })

        for qid, rows in unique_qids.items():

            grouped_qids.append({
                "era_code": code,
                "search_query": query,
                "qid": qid,

                "labels": " | ".join(
                    sorted({
                        r["label"]
                        for r in rows
                        if r["label"]
                    })
                ),

                "descriptions": " | ".join(
                    sorted({
                        r["description"]
                        for r in rows
                        if r["description"]
                    })
                ),

                "matched_concepts": " | ".join(
                    sorted({
                        r["concept_label"]
                        for r in rows
                    })
                ),

                "parent_candidate": (
                    qid in parent_qids
                ),

                "p31": "",
                "type_validation": "NOT_CHECKED",
                "label_validation": "NOT_CHECKED",
                "review_status": "PENDING",
            })

    # --------------------------------------
    # 검토 대상 분리
    # --------------------------------------

    manual_review = [
        row for row in mappings
        if row["classification"] in {
            "AMBIGUOUS",
            "MANUAL_REVIEW",
            "NUMERIC_REVIEW",
        }
    ]

    search_plan.sort(
        key=lambda r: r["era_code"]
    )

    grouped_qids.sort(
        key=lambda r: (
            r["era_code"],
            r["qid"],
        )
    )

    # --------------------------------------
    # 결과 검증
    # --------------------------------------

    if len(mappings) != len(candidates):

        raise ValueError(
            "후보 개수 불일치"
        )

    if len({
        r["concept_id"] for r in mappings
    }) != len(mappings):

        raise ValueError(
            "중복 concept_id 발견"
        )

    for row in mappings:

        start = row["start_year"]
        end = row["end_year_exclusive"]

        if start is not None:

            if end is None or start >= end:

                raise ValueError(
                    f"잘못된 시간 범위: {row}"
                )

    # --------------------------------------
    # 결과 저장
    # --------------------------------------

    outputs = [

        (
            "02_v2_era_mapping.csv",
            mappings,
            list(mappings[0]),
        ),

        (
            "02_v2_era_search_plan.csv",
            search_plan,
            list(search_plan[0]),
        ),

        (
            "02_v2_grouped_qid_candidates.csv",
            grouped_qids,
            [
                "era_code", "search_query", "qid",
                "labels", "descriptions",
                "matched_concepts",
                "parent_candidate",
                "p31", "type_validation",
                "label_validation",
                "review_status",
            ],
        ),

        (
            "02_v2_manual_review.csv",
            manual_review,
            list(mappings[0]),
        ),
    ]

    report_path = (
        OUT / "02_v2_mapping_report.json"
    )

    if report_path.exists() or any(
        (OUT / name).exists()
        for name, _, _ in outputs
    ):

        raise FileExistsError(
            "기존 H02 v2 결과가 존재함"
        )

    for name, rows, fields in outputs:

        save_csv(
            OUT / name,
            rows,
            fields,
        )

    report = {

        "policy_version": POLICY_VERSION,

        "total_candidates": len(candidates),

        "classification_counts": dict(
            Counter(
                row["classification"]
                for row in mappings
            )
        ),

        "representative_eras": len(
            search_plan
        ),

        "groups_requiring_search": sum(
            row["search_required"]
            for row in search_plan
        ),

        "groups_with_parent_cached_qids": sum(
            row["parent_cached_qid_count"] > 0
            for row in search_plan
        ),

        "grouped_qid_candidates": len(
            grouped_qids
        ),

        "numeric_parsed_count": sum(
            row["start_year"] is not None
            for row in mappings
        ),

        "subperiod_count": sum(
            row["is_subperiod"]
            for row in mappings
        ),

        "manual_review_count": len(
            manual_review
        ),
    }

    report_path.write_text(
        json.dumps(
            report,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    print("\n=== 시대 매핑 준비 결과 ===")

    print(json.dumps(
        report,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n=== 추가 검색 대상 ===")

    for row in search_plan:

        if row["search_required"]:

            print(
                row["era_code"],
                "|", row["search_query"],
            )

    print("\n=== 수치형 시대 파싱 ===")

    for row in mappings:

        if row["start_year"] is not None:

            print(
                row["concept_label"],
                "|",
                f"[{row['start_year']}, "
                f"{row['end_year_exclusive']})",
                "| 하위 시대:",
                row["is_subperiod"],
            )

    print("\n저장 위치:", OUT)
    print("DB 변경 없음 / API 호출 없음")


if __name__ == "__main__":
    main()