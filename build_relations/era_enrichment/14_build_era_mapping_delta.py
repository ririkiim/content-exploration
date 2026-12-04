"""
시대 개념 증분 매핑 v2.

- 기존 역사 사전 및 숫자 규칙 재사용
- 일반 개념 매핑과 작품별 문맥 매핑 분리
- 동일 작품의 역사 개념을 문맥 근거로 활용
- 기존 삼국시대 매핑의 도서 적용 재검토
- 기존 TOPIC / SETTING / FORM 역할 유지
- 신규 시대 표현 탐지
- 한국어 UI 표시 명칭 보강
- API 호출 없음
- DB 변경 없음
"""

import json
import re
import runpy
import hashlib

from pathlib import Path
from collections import Counter, defaultdict

from era_rules import (
    normalize,
    numeric_era,
    register_numeric,
)


ROOT = Path(__file__).resolve().parents[2]

BASE = ROOT / "data/enrichment/era_enrichment"
OUT = BASE / "08_era_extension_v1"

BUILD_ID = "20261127T095456Z_b8187880"

BASE_BUILD = (
    BASE / "05_era_dictionary_v1" / BUILD_ID
)

VERSION = "era-incremental-mapping-v2"


# ==================================================
# 1. 기존 검증 모듈 재사용
# ==================================================

PREVIEW_PATH = (
    Path(__file__).parent
    / "13_preview_era_concept_mapping.py"
)

preview = runpy.run_path(str(PREVIEW_PATH))

DICTIONARY = preview["DICTIONARY"]

read_json = preview["read_json"]
read_jsonl = preview["read_jsonl"]
query_json = preview["query_json"]

load_concepts = preview["load_concepts"]
load_impact = preview["load_impact"]

build_indexes = preview["build_indexes"]
build_class_index = preview["build_class_index"]
classify_concepts = preview["classify_concepts"]


# ==================================================
# 2. 작품별 문맥 확인 정책
# ==================================================

# 모호한 개념은 전체 concept에 시대를 부여하지 않음.
# 동일 작품의 다른 개념을 근거로 판단함.

CONTEXT_POLICIES = {

    "조선": {
        "candidate_eras": ["JOSEON"],
        "media_defaults": {},
    },

    "joseon": {
        "candidate_eras": ["JOSEON"],
        "media_defaults": {
            "movie": "JOSEON",
            "tv": "JOSEON",
        },
    },

    "고려": {
        "candidate_eras": ["GORYEO"],
        "media_defaults": {},
    },

    "goryeo": {
        "candidate_eras": ["GORYEO"],
        "media_defaults": {},
    },

    "신라": {
        "candidate_eras": ["SILLA"],
        "media_defaults": {
            "movie": "SILLA",
            "tv": "SILLA",
        },
    },

    "silla": {
        "candidate_eras": ["SILLA"],
        "media_defaults": {
            "movie": "SILLA",
            "tv": "SILLA",
        },
    },

    "6.25": {
        "candidate_eras": ["KOREAN_WAR"],
        "media_defaults": {
            "movie": "KOREAN_WAR",
        },
    },

    "6·25": {
        "candidate_eras": ["KOREAN_WAR"],
        "media_defaults": {
            "movie": "KOREAN_WAR",
        },
    },

    "남북전쟁": {
        "candidate_eras": [
            "KOREAN_WAR",
            "AMERICAN_CIVIL_WAR",
        ],
        "media_defaults": {},
    },

    "러시아혁명": {
        "candidate_eras": [
            "RUSSIAN_REVOLUTION",
        ],
        "media_defaults": {},
    },

    "Russian Revolution": {
        "candidate_eras": [
            "RUSSIAN_REVOLUTION",
        ],
        "media_defaults": {},
    },

    "삼국시대": {
        "candidate_eras": [
            "THREE_KINGDOMS_KOREA",
        ],
        "media_defaults": {},
        "existing_preserve_media": [
            "movie", "tv",
        ],
    },
}


# ==================================================
# 3. 작품 내부의 문맥 판단 근거
# ==================================================

# 현재 개념 사전에 실제 존재하는 표현만 사용됨.
# 해당 작품에 이미 붙은 개념만 근거로 사용함.
# 제목, 출판 연도, 개봉 연도만으로 시대를 추정하지 않음.

ERA_CONTEXT_ANCHORS = {

    "JOSEON": [
        "조선시대",
        "조선왕조",
        "Joseon dynasty",
        "Joseon period",
    ],

    "GORYEO": [
        "고려시대",
        "고려왕조",
        "Goryeo dynasty",
        "Kingdom of Goryeo",
    ],

    "SILLA": [
        "신라시대",
        "신라왕조",
        "통일신라",
        "통일신라시대",
        "Silla dynasty",
        "Kingdom of Silla",
        "Unified Silla",
        "한국삼국시대",
        "한국의삼국시대",
        "Three Kingdoms of Korea",
    ],

    "KOREAN_WAR": [
        "한국전쟁",
        "Korean War",
        "6.25전쟁",
        "6·25전쟁",
        "육이오전쟁",
        "6.25동란",
    ],

    "AMERICAN_CIVIL_WAR": [
        "미국남북전쟁",
        "미국내전",
        "American Civil War",
        "US Civil War",
        "U.S. Civil War",
    ],

    "RUSSIAN_REVOLUTION": [
        "1917년러시아혁명",
        "Russian Revolution of 1917",
        "10월혁명",
        "October Revolution",
        "2월혁명",
        "February Revolution",
    ],

    "THREE_KINGDOMS_KOREA": [
        "고구려",
        "백제",
        "신라시대",
        "고구려시대",
        "백제시대",
        "한국삼국시대",
        "Three Kingdoms of Korea",
    ],
}


# 해당 표현이 같이 등장하면
# 단일 시대로 확정하지 않고 HOLD 처리함.

CONFLICT_ANCHORS = {

    "삼국시대": [
        "삼국지",
        "중국삼국시대",
        "Three Kingdoms of China",
        "위촉오",
        "조조",
        "유비",
    ],

    "러시아혁명": [
        "1905년러시아혁명",
        "Russian Revolution of 1905",
        "1905년혁명",
    ],

    "Russian Revolution": [
        "1905년러시아혁명",
        "Russian Revolution of 1905",
        "1905년혁명",
    ],
}


# ==================================================
# 4. UI 표시 명칭
# ==================================================

# 기존 canonical_label은 변경하지 않음.
# 통합 시 display_label_ko로 별도 사용.

DISPLAY_LABEL_KO = {

    "ANCIENT_GREECE": "고대 그리스",
    "ANCIENT_ROME": "고대 로마",
    "GREAT_DEPRESSION": "대공황",
    "MEDIEVAL_EUROPE": "중세 유럽",
    "MONGOL_EMPIRE": "몽골제국",
    "ROMAN_EMPIRE": "로마제국",
    "US_PROHIBITION": "미국 금주법 시대",
}


# ==================================================
# 5. 미등록 시대 표현 탐지
# ==================================================

ERA_PATTERNS = [

    r"^(?:기원전|서기)?\d{1,4}년(?:대)?$",

    r"^\d{1,2}세기(?:초|중|말|초반|중반|후반)?$",

    r"^\d{2,4}년대(?:초|중|말|초반|중반|후반)?$",

    r"^\d{4}s$",

    r"^\d{1,2}(?:st|nd|rd|th)century$",

    r"^.{1,40}(?:시대|왕조|제국|왕국|전쟁|혁명|사변)$",

    r"^.{1,60}(?:dynasty|empire|kingdom|war|revolution|period)$",
]

PATTERNS = [
    re.compile(pattern)
    for pattern in ERA_PATTERNS
]

DETECTOR_EXCLUDED = {

    "현대", "현대사회",
    "시대", "과거", "현재", "미래",

    "전쟁", "혁명",
    "제국", "왕국", "왕조", "내전",

    "전쟁영화", "소녀시대",

    "war", "civil war",
    "revolution", "empire",
    "kingdom", "dynasty",
}


# ==================================================
# 6. 공통 함수
# ==================================================

def sha256(path):

    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


def write_json(path, value):

    temp = path.with_suffix(".json.tmp")

    temp.write_text(
        json.dumps(
            value,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ) + "\n",
        encoding="utf-8",
    )

    temp.replace(path)


def looks_like_era(label):

    key = normalize(label)

    excluded = {
        normalize(x)
        for x in DETECTOR_EXCLUDED
    }

    if key in excluded:
        return False

    return any(
        p.fullmatch(key)
        for p in PATTERNS
    )


def numeric_hold_reason(label):

    key = normalize(label)

    # 1900년대, 2000년대:
    # 10년대와 100년 범위의 모호성.

    m = re.fullmatch(
        r"(\d{4})년대",
        key,
    )

    if m and int(m.group(1)) % 100 == 0:

        return "CENTURY_OR_DECADE_AMBIGUITY"

    # 80년대, 90년대:
    # 세기를 임의로 추정하지 않음.

    if re.fullmatch(r"\d{2}년대", key):

        return "SHORT_DECADE_AMBIGUITY"

    # 역사 사전에 명시된 BCE 범위와
    # 숫자 표현 파싱을 구분함.

    if key.startswith("기원전"):

        return "BCE_NUMERIC_RULE_REVIEW"

    return None


# ==================================================
# 7. 기원전 좌표 및 범위 검증
# ==================================================

def check_coordinates(
    base_nodes,
    historical_nodes,
    dictionary,
):

    if dictionary["year_coordinate"] != (
        "ASTRONOMICAL_YEAR_NUMBERING"
    ):

        raise RuntimeError(
            "역사 사전의 연도 좌표 불일치"
        )

    if dictionary["interval_type"] != "HALF_OPEN":

        raise RuntimeError(
            "반열린 구간 정책 불일치"
        )

    existing_nonpositive = []

    for code, row in base_nodes.items():

        for field in (
            "start_year",
            "end_year_exclusive",
        ):

            value = row.get(field)

            if value is not None and value <= 0:

                existing_nonpositive.append({
                    "era_code": code,
                    "field": field,
                    "value": value,
                })

    new_bce_nodes = []

    for code, row in historical_nodes.items():

        start = row["start_year"]
        end = row["end_year_exclusive"]

        if (start is None) != (end is None):

            raise RuntimeError(
                f"불완전한 범위: {code}"
            )

        if start is not None:

            if start >= end:

                raise RuntimeError(
                    f"잘못된 구간: {code}"
                )

        historical_start = row.get(
            "historical_start_year"
        )

        historical_end = row.get(
            "historical_end_year"
        )

        if historical_start is not None:

            if historical_start == 0:

                raise RuntimeError(
                    f"역사적 표기에 0년 존재: {code}"
                )

            expected_start = (

                historical_start + 1

                if historical_start < 0

                else historical_start
            )

            if start != expected_start:

                raise RuntimeError(
                    f"BCE 시작 변환 오류: {code}"
                )

        if historical_end is not None:

            if historical_end == 0:

                raise RuntimeError(
                    f"역사적 표기에 0년 존재: {code}"
                )

            expected_end = (

                historical_end + 1

                if historical_end < 0

                else historical_end
            ) + 1

            if end != expected_end:

                raise RuntimeError(
                    f"BCE 종료 변환 오류: {code}"
                )

        if start is not None and start <= 0:

            new_bce_nodes.append(code)

    return {

        "year_coordinate":
            dictionary["year_coordinate"],

        "interval_type":
            dictionary["interval_type"],

        "existing_nonpositive_boundaries":
            existing_nonpositive,

        "new_bce_nodes":
            sorted(new_bce_nodes),

        "coordinate_status": (

            "REVIEW_EXISTING_BCE_CONVENTION"

            if existing_nonpositive

            else "NO_EXISTING_BCE_BOUNDARY_CONFLICT"
        ),

        # 실제 DB 및 SQL 제약 검증은
        # 통합 단계에서 별도로 수행함.

        "db_constraint_verified": False,
    }


# ==================================================
# 8. 문맥 관련 개념의 작품 membership 조회
# ==================================================

def load_context_memberships(concept_ids):

    if not concept_ids:
        return []

    payload = json.dumps(
        sorted(set(concept_ids)),
        ensure_ascii=False,
    ).replace("'", "''")

    return query_json(f"""

        WITH wanted AS MATERIALIZED (

            SELECT
                jsonb_array_elements_text(
                    '{payload}'::jsonb
                ) AS concept_id

        ),

        memberships AS MATERIALIZED (

            SELECT
                c.content_id,
                c.concept_id

            FROM dictionary_v2
                .v_content_concept_catalogue_v1 c

            JOIN wanted w
              ON w.concept_id = c.concept_id

            UNION

            SELECT
                c.content_id,
                c.concept_id

            FROM dictionary_v2
                .book_concept_setting_association_v1 c

            JOIN wanted w
              ON w.concept_id = c.concept_id

        )

        SELECT json_build_object(

            'content_id', m.content_id,

            'concept_id', m.concept_id,

            'content_type', c.content_type,

            'title', c.title

        )::text

        FROM memberships m

        JOIN serving_v1.content c
          ON c.content_id = m.content_id

        ORDER BY
            m.content_id,
            m.concept_id;

    """)


# ==================================================
# 9. 작품별 문맥 관계 생성
# ==================================================

def build_scoped_decisions(
    concepts,
    valid_codes,
):

    policies = {

        normalize(label): policy

        for label, policy

        in CONTEXT_POLICIES.items()
    }

    anchors = {

        code: {
            normalize(x)
            for x in labels
        }

        for code, labels

        in ERA_CONTEXT_ANCHORS.items()
    }

    conflicts = {

        normalize(label): {
            normalize(x)
            for x in labels
        }

        for label, labels

        in CONFLICT_ANCHORS.items()
    }

    for policy in policies.values():

        if not set(
            policy["candidate_eras"]
        ) <= valid_codes:

            raise RuntimeError(
                "문맥 정책의 시대 코드 오류"
            )

    wanted_labels = set(policies)

    for values in anchors.values():

        wanted_labels.update(values)

    for values in conflicts.values():

        wanted_labels.update(values)

    concept_index = {

        c["concept_id"]: c

        for c in concepts

        if normalize(
            c["concept_label"]
        ) in wanted_labels
    }

    memberships = load_context_memberships(
        list(concept_index)
    )

    by_work = defaultdict(dict)

    for row in memberships:

        by_work[
            row["content_id"]
        ][row["concept_id"]] = row

    decisions = []

    for content_id, members in by_work.items():

        for concept_id, membership in members.items():

            concept = concept_index[concept_id]

            key = normalize(
                concept["concept_label"]
            )

            policy = policies.get(key)

            if policy is None:
                continue

            if concept["search_role"] == "FORM":
                continue

            # 자기 자신의 개념은
            # 문맥 근거로 사용할 수 없음.

            other_concepts = {

                cid: concept_index[cid][
                    "concept_label"
                ]

                for cid in members

                if cid != concept_id
            }

            matched_anchors = {}

            for code in policy["candidate_eras"]:

                evidence = [

                    {
                        "concept_id": cid,
                        "concept_label": label,
                    }

                    for cid, label
                    in other_concepts.items()

                    if normalize(label)
                    in anchors.get(code, set())
                ]

                if evidence:

                    matched_anchors[code] = evidence

            conflict_evidence = [

                {
                    "concept_id": cid,
                    "concept_label": label,
                }

                for cid, label
                in other_concepts.items()

                if normalize(label)
                in conflicts.get(key, set())
            ]

            media = membership["content_type"]

            current = concept["existing_era_code"]

            chosen = None

            # --------------------------------------
            # A. 복수 의미 또는 상충 근거
            # --------------------------------------

            if conflict_evidence:

                status = "HOLD_CONFLICT_EVIDENCE"

                reason = "다른 역사적 문맥의 근거 존재"

            elif len(matched_anchors) > 1:

                status = "HOLD_MULTIPLE_ERAS"

                reason = "복수 시대의 문맥 근거 존재"

            # --------------------------------------
            # B. 작품 내부 역사 개념 근거
            # --------------------------------------

            elif len(matched_anchors) == 1:

                chosen = next(
                    iter(matched_anchors)
                )

                status = "CONTEXT_SUPPORTED"

                reason = "동일 작품의 다른 역사 개념 일치"

            # --------------------------------------
            # C. 기존 영화/TV 매핑 유지
            # --------------------------------------

            elif (

                current is not None

                and current in policy[
                    "candidate_eras"
                ]

                and media in policy.get(
                    "existing_preserve_media", []
                )
            ):

                chosen = current

                status = "EXISTING_MEDIA_PRESERVED"

                reason = "기존 매핑 보존 정책"

            # --------------------------------------
            # D. 제한적인 매체별 관련 관계
            # --------------------------------------

            elif media in policy.get(
                "media_defaults", {}
            ):

                chosen = policy[
                    "media_defaults"
                ][media]

                status = "MEDIA_ASSOCIATION"

                reason = "대표 작품 검토 기반 매체 정책"

            # --------------------------------------
            # E. 근거 부족
            # --------------------------------------

            else:

                status = "HOLD_NO_CONTEXT"

                reason = "시대를 확정할 추가 근거 없음"

            # 기존 개념 매핑을 자동으로 다른
            # 시대에 변경하지 않음.

            if (

                current is not None

                and chosen is not None

                and chosen != current
            ):

                chosen = None

                status = "HOLD_EXISTING_CONFLICT"

                reason = "기존 매핑과 문맥 결과 불일치"

            # 기존 concept->era에서 해당 작품의
            # 시대 관계가 자동 생성되는 것을 막기 위한
            # 후속 통합 정책.

            suppress_legacy = (

                current is not None

                and chosen is None
                and status == "HOLD_CONFLICT_EVIDENCE"
            )

            decisions.append({

                "content_id": content_id,

                "content_type": media,

                "title": membership["title"],

                "concept_id": concept_id,

                "concept_label":
                    concept["concept_label"],

                "original_search_role":
                    concept["search_role"],

                "existing_era_code":
                    current,

                "era_code":
                    chosen,

                "candidate_eras":
                    policy["candidate_eras"],

                "mapping_scope":
                    "CONTENT_CONCEPT",

                "mapping_status":
                    status,

                "mapping_reason":
                    reason,

                "context_evidence":
                    matched_anchors,

                "conflict_evidence":
                    conflict_evidence,

                "suppress_legacy_content_era":
                    suppress_legacy,

                "content_role":
                    "ERA_ASSOCIATION",

                "role_changed": False,

                "setting_filter_eligible": False,

                "temporal_conflict_eligible": False,

                "general_traversal_eligible": False,

                "service_activated": False,
            })

    # 동일 작품 + 개념에 복수 판정 방지.

    keys = [

        (
            r["content_id"],
            r["concept_id"],
        )

        for r in decisions
    ]

    if len(keys) != len(set(keys)):

        raise RuntimeError(
            "작품별 문맥 판정 중복"
        )

    return decisions


# ==================================================
# 10. 전체 개념 매핑
# ==================================================

def main():

    dictionary = read_json(DICTIONARY)

    if dictionary["base_build_id"] != BUILD_ID:

        raise RuntimeError(
            "기준 시대 빌드 불일치"
        )

    base_nodes_path = (
        BASE_BUILD / "era_nodes.jsonl"
    )

    base_nodes = {

        r["era_code"]: r

        for r in read_jsonl(base_nodes_path)
    }

    historical_nodes = {

        r["era_code"]: r

        for r in dictionary["eras"]
    }

    valid_codes = (
        set(base_nodes)
        | set(historical_nodes)
    )

    coordinate_report = check_coordinates(

        base_nodes,

        historical_nodes,

        dictionary,
    )

    raw, curated, old = build_indexes(
        dictionary
    )

    class_index, missing_types = (
        build_class_index()
    )

    concepts = load_concepts()

    preview_rows = classify_concepts(

        concepts,

        dictionary,

        raw,

        curated,

        old,

        class_index,
    )

    preview_index = {

        r["concept_id"]: r

        for r in preview_rows
    }

    excluded = {

        normalize(label)

        for label
        in dictionary["excluded_aliases"]
    }

    excluded.update(
        normalize(x)
        for x in preview["COUNTRY_NAMES"]
    )

    excluded.update(
        normalize(x)
        for x in preview["GENERIC_TYPES"]
    )

    held = {

        normalize(label): reason

        for label, reason

        in dictionary[
            "context_required_aliases"
        ].items()
    }

    held.update({

        normalize(label): reason

        for label, reason

        in preview[
            "CONTEXT_REQUIRED"
        ].items()
    })

    scoped_labels = {

        normalize(label)

        for label in CONTEXT_POLICIES
    }

    generated_nodes = {}

    new_mappings = []

    preserved = []

    unresolved = []

    decisions = Counter()
    excluded_decisions = []

    for concept in concepts:

        concept_id = concept["concept_id"]

        label = concept["concept_label"]

        key = normalize(label)

        current = concept["existing_era_code"]

        reviewed = preview_index.get(
            concept_id, {}
        )

        status = reviewed.get(
            "mapping_status"
        )

        record = {

            "concept_id":
                concept_id,

            "concept_label":
                label,

            "normalized_label":
                key,

            "original_search_role":
                concept["search_role"],

            "role_changed": False,
        }

        # ------------------------------------------
        # A. 기존 매핑 보존
        # ------------------------------------------

        if current:

            preserved.append({

                **record,

                "era_code": current,

                "requires_scoped_policy":
                    key in scoped_labels,

                "review_required": (

                    status == "EXISTING_REVIEW"

                    or key in scoped_labels
                ),
            })

            decisions[
                "PRESERVE_EXISTING"
            ] += 1

            continue

        # ------------------------------------------
        # B. 일반 개념 및 작품 형식 제외
        # ------------------------------------------

        if (

            key in excluded

            or status in {

                "EXCLUDED_ALIAS",

                "EXCLUDED_CLASS_LABEL",
            }
        ):

            excluded_decisions.append({
                **record,
                "reason": (
                    reviewed.get("mapping_reason")
                    or "GLOBAL_EXCLUSION_POLICY"
                ),
            })

            decisions[
                "EXCLUDED_ALIAS"
            ] += 1

            continue

        if concept["search_role"] == "FORM":

            decisions[
                "FORM_SKIPPED"
            ] += 1

            continue

        # ------------------------------------------
        # C. 문맥 의존 개념
        # ------------------------------------------

        # 기존 13번의 남북전쟁 소유권 설정을
        # 전역 매핑에 사용하지 않음.

        if key in scoped_labels:

            decisions[
                "SCOPED_CONTEXT_POLICY"
            ] += 1

            continue

        # ------------------------------------------
        # D. 숫자 및 다의적 표현 보류
        # ------------------------------------------

        hold_reason = numeric_hold_reason(
            label
        )

        if key in held:

            hold_reason = held[key]

        elif status in {

            "CONTEXT_REQUIRED",

            "ALIAS_COLLISION",

            "UNAPPROVED_ALIAS",
        }:

            hold_reason = reviewed.get(
                "mapping_reason", status
            )

        if hold_reason:

            unresolved.append({

                **record,

                "status": "HOLD",

                "reason": hold_reason,

                "proposed_era_code":
                    reviewed.get(
                        "proposed_era_code"
                    ),
            })

            decisions["HOLD"] += 1

            continue

        era_code = None

        method = None

        # ------------------------------------------
        # E. 수동 관리 역사 사전 별칭
        # ------------------------------------------

        if status == "NEW_EXACT_CANDIDATE":

            era_code = reviewed[
                "proposed_era_code"
            ]

            method = "CURATED_HISTORICAL_ALIAS"

        # ------------------------------------------
        # F. 숫자 시대 규칙
        # ------------------------------------------

        if era_code is None:

            parsed = numeric_era(label)

            if parsed:

                code, _, start, end, precision = (
                    parsed
                )

                if code in base_nodes:

                    existing = base_nodes[code]

                    actual = (

                        existing["start_year"],

                        existing[
                            "end_year_exclusive"
                        ],

                        existing["precision"],
                    )

                    expected = (
                        start, end, precision
                    )

                    if actual != expected:

                        raise RuntimeError(
                            f"숫자 시대 충돌: {code}"
                        )

                else:

                    register_numeric(
                        generated_nodes,
                        parsed,
                    )

                era_code = code

                method = "NUMERIC_RULE"

        # ------------------------------------------
        # G. 기존 승인 별칭 재사용
        # ------------------------------------------

        if era_code is None:

            old_codes = old.get(
                key, set()
            )

            combined = (

                old_codes

                | curated.get(key, set())

                | raw.get(key, set())
            )

            if (

                len(old_codes) == 1

                and len(combined) == 1
            ):

                candidate = next(
                    iter(old_codes)
                )

                if key not in class_index.get(
                    candidate, set()
                ):

                    era_code = candidate

                    method = (
                        "EXISTING_APPROVED_ALIAS"
                    )

        # ------------------------------------------
        # H. 신규 개념 단위 매핑
        # ------------------------------------------

        if era_code is not None:

            if era_code not in (

                valid_codes
                | set(generated_nodes)
            ):

                raise RuntimeError(
                    f"시대 코드 없음: {era_code}"
                )

            new_mappings.append({

                **record,

                "era_code": era_code,

                "mapping_scope":
                    "GLOBAL_CONCEPT",

                "mapping_method":
                    method,

                "mapping_status":
                    "DELTA_CANDIDATE",

                "content_role":
                    "ERA_ASSOCIATION",

                "setting_filter_eligible":
                    False,

                "temporal_conflict_eligible":
                    False,

                "general_traversal_eligible":
                    False,

                "service_activated":
                    False,
            })

            decisions[method] += 1

            continue

        # ------------------------------------------
        # I. 미등록 시대 표현 탐지
        # ------------------------------------------

        if looks_like_era(label):

            unresolved.append({

                **record,

                "status":
                    "UNREGISTERED_CANDIDATE",

                "reason":
                    "ERA_PATTERN_MATCH",

                "proposed_era_code":
                    None,
            })

            decisions[
                "UNREGISTERED_CANDIDATE"
            ] += 1

        else:

            decisions[
                "NO_ERA_CANDIDATE"
            ] += 1

    # ==================================================
    # 11. 작품별 문맥 매핑 실행
    # ==================================================

    scoped = build_scoped_decisions(

        concepts,

        valid_codes,
    )

    scoped_mapped = [

        r for r in scoped

        if r["era_code"] is not None
    ]

    scoped_held = [

        r for r in scoped

        if r["era_code"] is None
    ]

    legacy_suppression = [

        r for r in scoped

        if r[
            "suppress_legacy_content_era"
        ]
    ]

    # ==================================================
    # 12. 무결성 검사
    # ==================================================

    mapped_ids = {

        r["concept_id"]

        for r in new_mappings
    }

    preserved_ids = {

        r["concept_id"]

        for r in preserved
    }

    unresolved_ids = {

        r["concept_id"]

        for r in unresolved
    }

    scoped_ids = {

        r["concept_id"]

        for r in scoped
    }

    if len(mapped_ids) != len(new_mappings):

        raise RuntimeError(
            "신규 개념 매핑 중복"
        )

    if mapped_ids & preserved_ids:

        raise RuntimeError(
            "기존 매핑 변경 위험"
        )

    if mapped_ids & unresolved_ids:

        raise RuntimeError(
            "보류 개념 자동 매핑 위험"
        )

    if mapped_ids & scoped_ids:

        raise RuntimeError(
            "문맥 의존 개념의 전역 매핑 위험"
        )

    if any(

        r["normalized_label"]
        in scoped_labels

        for r in new_mappings
    ):

        raise RuntimeError(
            "문맥 의존 별칭의 전역 매핑 금지"
        )

    if set(generated_nodes) & valid_codes:

        raise RuntimeError(
            "시대 노드 코드 중복"
        )

    if sum(decisions.values()) != len(concepts):

        raise RuntimeError(
            "전체 개념 처리 수 불일치"
        )

    if any(

        r["setting_filter_eligible"]

        or r["temporal_conflict_eligible"]

        or r["role_changed"]

        for r in new_mappings + scoped
    ):

        raise RuntimeError(
            "시대 연결의 역할 자동 승격 금지"
        )

    # ==================================================
    # 13. 신규 매핑과 미등록 후보 DF 집계
    # ==================================================

    impacts = load_impact(

        sorted(
            mapped_ids | unresolved_ids
        )
    )

    df_index = defaultdict(dict)

    for r in impacts:

        df_index[
            r["concept_id"]
        ][r["content_type"]] = r["df"]

    for r in new_mappings + unresolved:

        df = df_index.get(
            r["concept_id"], {}
        )

        r["df_by_content_type"] = df

        r["df_total"] = sum(df.values())

    new_mappings.sort(

        key=lambda r: (

            -r["df_total"],

            r["concept_id"],
        )
    )

    unresolved.sort(

        key=lambda r: (

            -r["df_total"],

            r["concept_id"],
        )
    )

    # ==================================================
    # 14. 작품별 문맥 결과 집계
    # ==================================================

    scoped_counts = Counter()

    for r in scoped:

        scoped_counts[(

            r["concept_label"],

            r["content_type"],

            r["era_code"] or "HOLD",

            r["mapping_status"],

        )] += 1

    scoped_summary = [

        {

            "concept_label": label,

            "content_type": media,

            "era_code": era,

            "status": status,

            "membership_count": count,
        }

        for (
            label, media, era, status
        ), count in sorted(
            scoped_counts.items()
        )
    ]

    print("=== 1. 연도 좌표 검증 ===")

    print(json.dumps(

        coordinate_report,

        ensure_ascii=False,

        indent=2,
    ))

    print("\n=== 2. 신규 숫자 시대 노드 ===")

    for code, r in sorted(
        generated_nodes.items()
    ):

        print(

            code,

            "|", r["canonical_label"],

            "|", r["start_year"],

            "|", r["end_year_exclusive"],
        )

    print("\n=== 3. 신규 개념 매핑 ===")

    for r in new_mappings:

        print(

            r["concept_label"],

            "->", r["era_code"],

            "|", r["mapping_method"],

            "| DF:", r["df_total"],
        )

    print("\n=== 4. 작품별 문맥 매핑 ===")

    for r in scoped_summary:

        print(

            r["concept_label"],

            "|", r["content_type"],

            "|", r["era_code"],

            "|", r["status"],

            "|", r["membership_count"],
        )

    print("\n=== 5. 기존 시대 연결 보류 ===")

    for r in legacy_suppression[:20]:

        print(

            r["content_id"],

            "|", r["title"],

            "|", r["concept_label"],

            "|", r["existing_era_code"],

            "|", r["mapping_status"],
        )

    print("\n=== 6. 미등록 및 보류 후보 상위 30 ===")

    for r in unresolved[:30]:

        print(

            r["concept_label"],

            "|", r["status"],

            "| DF:", r["df_total"],

            "|", r["reason"],
        )

    # ==================================================
    # 15. 결과 저장
    # ==================================================

    print("\n=== 제외 별칭 전체 목록 ===")

    for row in sorted(
        excluded_decisions,
        key=lambda r: r["concept_label"]
    ):
        print(
            row["concept_label"],
            "|", row["reason"],
        )

    report = {

        "policy_revision": "R1",

        "excluded_alias_decisions":
            excluded_decisions,


        "policy_version":
            VERSION,

        "base_build_id":
            BUILD_ID,

        "dictionary_sha256":
            sha256(DICTIONARY),

        "base_nodes_sha256":
            sha256(base_nodes_path),

        "preview_policy_sha256":
            sha256(PREVIEW_PATH),

        "mapping_policy_sha256":
            sha256(Path(__file__)),

        "numeric_rules_sha256":
            sha256(
                Path(__file__).parent
                / "era_rules.py"
            ),

        "total_concepts":
            len(concepts),

        "base_era_nodes":
            len(base_nodes),

        "historical_dictionary_nodes":
            len(historical_nodes),

        "new_historical_nodes":
            len(
                set(historical_nodes)
                - set(base_nodes)
            ),

        "new_numeric_nodes":
            len(generated_nodes),

        "projected_era_nodes":
            len(
                valid_codes
                | set(generated_nodes)
            ),

        "existing_mappings_preserved":
            len(preserved),

        "existing_mappings_review_required":
            sum(
                r["review_required"]
                for r in preserved
            ),

        "new_global_mappings":
            len(new_mappings),

        "new_global_mapping_methods":
            dict(Counter(

                r["mapping_method"]

                for r in new_mappings
            )),

        "new_global_mapping_memberships":
            sum(
                r["df_total"]
                for r in new_mappings
            ),

        "scoped_concepts":
            len(scoped_ids),

        "scoped_memberships_reviewed":
            len(scoped),

        "scoped_mapped_memberships":
            len(scoped_mapped),

        "scoped_held_memberships":
            len(scoped_held),

        "scoped_status":
            dict(Counter(

                r["mapping_status"]

                for r in scoped
            )),

        "scoped_unique_mapped_works":
            len({

                r["content_id"]

                for r in scoped_mapped
            }),

        "legacy_content_era_suppression_candidates":
            len(legacy_suppression),

        "unresolved_candidates":
            len(unresolved),

        "unresolved_status":
            dict(Counter(

                r["status"]

                for r in unresolved
            )),

        "decisions":
            dict(decisions),

        "coordinate_validation":
            coordinate_report,

        "display_label_overrides":
            len(DISPLAY_LABEL_KO),

        "missing_class_qids":
            sorted(missing_types),

        "role_changed": 0,

        "db_changed": False,

        "wikidata_api_called": False,

        "llm_api_called": False,

        "service_activated": False,
    }

    delta = {

        "policy_version": VERSION,

        "base_build_id": BUILD_ID,

        "dictionary_sha256":
            sha256(DICTIONARY),

        "new_numeric_nodes": [

            generated_nodes[code]

            for code in sorted(
                generated_nodes
            )
        ],

        "new_mappings":
            new_mappings,

        "scoped_content_mappings":
            scoped_mapped,

        "legacy_content_era_suppression":
            legacy_suppression,

        "display_label_ko":
            DISPLAY_LABEL_KO,

        "context_policies":
            CONTEXT_POLICIES,

        "context_anchors":
            ERA_CONTEXT_ANCHORS,

        "conflict_anchors":
            CONFLICT_ANCHORS,

        "service_activated": False,
    }

    outputs = {

        "14_era_mapping_delta_v2.json":
            delta,

        "14_scoped_context_decisions_v2.json":
            scoped,

        "14_scoped_context_summary_v2.json":
            scoped_summary,

        "14_unresolved_era_candidates_v2.json":
            unresolved,

        "14_preserved_era_mappings_v2.json":
            preserved,

        "14_mapping_delta_summary_v2.json":
            report,
    }

    for filename, value in outputs.items():

        path = OUT / filename

        write_json(path, value)

        print("\n저장:", path)

    print("\n=== SUMMARY ===")

    print(json.dumps(

        report,

        ensure_ascii=False,

        indent=2,
    ))


if __name__ == "__main__":

    main()