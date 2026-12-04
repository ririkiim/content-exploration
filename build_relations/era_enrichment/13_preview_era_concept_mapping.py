"""
역사적 시대 개념 매핑 및 영향 범위 검증.

- 확정 역사 지식 사전 재사용
- 기존 개념 역할 및 시대 매핑 보존
- 국가명 및 일반 클래스명 차단
- 별칭 소유권 정책 적용
- 다의적 별칭 별도 검토
- 기존 및 신규 별칭 충돌 검사
- 영화·드라마·도서별 DF 집계
- 검토용 대표 작품 출력
- API 호출 없음
- DB 변경 없음
"""

import json
import hashlib
import subprocess

from pathlib import Path
from collections import defaultdict, Counter

from era_rules import normalize


ROOT = Path(__file__).resolve().parents[2]

BASE = ROOT / "data/enrichment/era_enrichment"
OUT = BASE / "08_era_extension_v1"

BUILD_ID = "20261127T095456Z_b8187880"

DICTIONARY = (
    ROOT / "build_relations/era_enrichment"
    / "curated/historical_eras_v1.json"
)

DRAFT = OUT / "10_historical_era_draft.json"

BASE_ALIASES = (
    BASE / "05_era_dictionary_v1"
    / BUILD_ID / "era_aliases.jsonl"
)

CACHE_DIRS = [
    OUT / "wikidata_entity_cache",
    BASE / "wikidata_entity_cache",
]

VERSION = "historical-era-concept-mapping-v1"


# ==================================================
# 1. 별칭 소유권 정책
# ==================================================

# 특정 별칭의 우선 역사적 엔터티를 지정함.
# 소유권 지정은 자동 매핑 승인을 의미하지 않음.

ALIAS_OWNER_OVERRIDE = {

    "조선": "JOSEON",
    "joseon": "JOSEON",

    "고려": "GORYEO",
    "goryeo": "GORYEO",

    "신라": "SILLA",
    "silla": "SILLA",

    "남북전쟁": "AMERICAN_CIVIL_WAR",
}


# ==================================================
# 2. 자동 시대 매핑 제외 정책
# ==================================================

# 일반 개념 탐색에는 아무런 영향을 주지 않음.
# 특정 시대 노드로의 자동 매핑만 제한함.

COUNTRY_NAMES = {

    "한국", "korea",
    "대한민국", "south korea",
    "북한", "north korea",

    "중국", "china",
    "일본", "japan",

    "영국", "united kingdom",
    "great britain",

    "미국", "united states",
    "usa",

    "러시아", "russia",
    "프랑스", "france",
    "독일", "germany",

    "베트남", "vietnam",
    "몽골", "mongolia",

    "그리스", "greece",
    "이탈리아", "italy",
    "튀르키예", "turkey",
}


GENERIC_TYPES = {

    "civil war", "내전",

    "war", "전쟁",

    "world war", "세계대전",

    "revolution", "혁명",

    "empire", "제국",

    "dynasty", "왕조",

    "kingdom", "왕국",

    "historical period", "시대",

    "historical event", "역사적 사건",
}


# ==================================================
# 3. 문맥 확인 필요 별칭
# ==================================================

CONTEXT_REQUIRED = {

    "조선":
        "역사적 국가와 다른 의미 구분",

    "joseon":
        "역사적 시대 범위 확인",

    "고려":
        "역사적 국가와 일반적 표현 구분",

    "goryeo":
        "역사적 국가 문맥 확인",

    "신라":
        "역사적 국가 문맥 확인",

    "silla":
        "다국어 동음이의어 확인",

    "남북전쟁":
        "미국 남북전쟁 여부 확인",

    "6.25":
        "한국전쟁 또는 일반 숫자 표현",

    "6·25":
        "한국전쟁 또는 일반 날짜 표현",

    "러시아혁명":
        "1905년과 1917년 혁명 구분",

    "Russian Revolution":
        "혁명의 범위 확인",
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


def write_json(path, value):

    temp = path.with_suffix(".json.tmp")

    temp.write_text(
        json.dumps(
            value,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )

    temp.replace(path)


def query_json(sql):

    # 모든 SQL 조회는 READ ONLY 트랜잭션으로 실행.

    sql = (
        "BEGIN READ ONLY;\n"
        "SET LOCAL statement_timeout = '60s';\n"
        + sql
        + "\nROLLBACK;\n"
    )

    raw = subprocess.check_output(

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
    )

    return [
        json.loads(line)
        for line in raw.splitlines()
        if line.strip()
    ]


# ==================================================
# 5. P31 클래스 라벨 로드
# ==================================================

def load_entity(qid):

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
        ):

            return entity

    return None


def build_class_index():

    drafts = read_json(DRAFT)

    class_index = defaultdict(set)

    missing_types = set()

    for row in drafts:

        code = row["era_code"]

        for qid in row["p31"]:

            entity = load_entity(qid)

            if entity is None:

                missing_types.add(qid)

                continue

            labels = entity.get("labels", {})

            for lang in ("ko", "en"):

                value = labels.get(
                    lang, {}
                ).get("value")

                if value:

                    class_index[code].add(
                        normalize(value)
                    )

    return class_index, missing_types


# ==================================================
# 6. 기존 및 신규 별칭 인덱스
# ==================================================

def build_indexes(dictionary):

    raw_index = defaultdict(set)

    curated_index = defaultdict(set)

    old_index = defaultdict(set)

    for row in dictionary["eras"]:

        code = row["era_code"]

        # 검토용 Wikidata 원본 별칭.

        for alias in [
            row["canonical_label"],
            *row["alias_candidates"],
        ]:

            key = normalize(alias)

            if key:
                raw_index[key].add(code)

        # 자동 매핑에 사용할 승인 별칭.

        for alias in row["approved_aliases"]:

            key = normalize(alias)

            if key:

                curated_index[key].add(code)

    for row in read_jsonl(BASE_ALIASES):

        if not row.get("searchable"):
            continue

        key = normalize(
            row["normalized_alias"]
        )

        old_index[key].add(
            row["era_code"]
        )

    return raw_index, curated_index, old_index


# ==================================================
# 7. 실제 DB 개념 조회
# ==================================================

def load_concepts():

    return query_json(f"""
        SELECT json_build_object(

            'concept_id', c.concept_id,

            'concept_label', c.concept_label,

            'search_role', c.search_role,

            'existing_era_code', m.era_code

        )::text

        FROM serving_v1.concept c

        LEFT JOIN dictionary_v2.concept_era_v1 m

            ON m.concept_id = c.concept_id

           AND m.build_id = '{BUILD_ID}'

        ORDER BY c.concept_id;
    """)


# ==================================================
# 8. 개념별 시대 매핑 후보 분류
# ==================================================

def classify_concepts(
    concepts,
    dictionary,
    raw_index,
    curated_index,
    old_index,
    class_index,
):

    owners = {

        normalize(alias): code

        for alias, code
        in ALIAS_OWNER_OVERRIDE.items()
    }

    excluded = {

        normalize(alias): reason

        for alias, reason

        in dictionary["excluded_aliases"].items()
    }

    for name in COUNTRY_NAMES:

        excluded[normalize(name)] = (
            "MODERN_COUNTRY_NAME"
        )

    for name in GENERIC_TYPES:

        excluded[normalize(name)] = (
            "GENERIC_ENTITY_CLASS"
        )

    held = {

        normalize(alias): reason

        for alias, reason

        in dictionary[
            "context_required_aliases"
        ].items()
    }

    held.update({

        normalize(alias): reason

        for alias, reason
        in CONTEXT_REQUIRED.items()
    })

    rows = []

    for concept in concepts:

        key = normalize(
            concept["concept_label"]
        )

        raw_codes = raw_index.get(
            key, set()
        )

        approved_codes = curated_index.get(
            key, set()
        )

        old_codes = old_index.get(
            key, set()
        )

        owner = owners.get(key)

        current = concept["existing_era_code"]

        if not (
            raw_codes
            or approved_codes
            or owner
        ):

            continue

        combined = (
            raw_codes
            | approved_codes
            | old_codes
        )

        candidate = None

        if owner:

            candidate = owner

        elif len(combined) == 1:

            candidate = next(iter(combined))

        class_matches = sorted({

            code

            for code in combined

            if key in class_index.get(
                code, set()
            )
        })

        # 기존 매핑은 변경하지 않고
        # 새 정책과의 차이만 표시함.

        if current:

            if (
                key in excluded
                or key in held
                or class_matches
                or (
                    candidate is not None
                    and candidate != current
                )
                or len(combined) > 1
            ):

                status = "EXISTING_REVIEW"

                reason = (
                    "기존 매핑 유지 및 신규 정책 비교"
                )

            else:

                status = "EXISTING_PRESERVED"

                reason = "기존 매핑 유지"

        elif key in excluded:

            status = "EXCLUDED_ALIAS"

            reason = excluded[key]

        elif class_matches:

            status = "EXCLUDED_CLASS_LABEL"

            reason = (
                "특정 역사 엔터티가 아닌 "
                "P31 일반 클래스명"
            )

        elif key in held:

            status = "CONTEXT_REQUIRED"

            reason = held[key]

        elif len(combined) > 1:

            status = "ALIAS_COLLISION"

            reason = (
                "복수 시대 후보 존재"
            )

        elif len(approved_codes) == 1:

            candidate = next(
                iter(approved_codes)
            )

            status = "NEW_EXACT_CANDIDATE"

            reason = (
                "수동 관리 별칭 정확 일치"
            )

        else:

            status = "UNAPPROVED_ALIAS"

            reason = (
                "Wikidata 원본 별칭만 존재"
            )

        rows.append({

            **concept,

            "normalized_label": key,

            "raw_candidate_eras":
                sorted(raw_codes),

            "curated_candidate_eras":
                sorted(approved_codes),

            "existing_alias_eras":
                sorted(old_codes),

            "alias_owner_override": owner,

            "proposed_era_code": candidate,

            "class_label_matches":
                class_matches,

            "mapping_status": status,

            "mapping_reason": reason,

            "original_search_role":
                concept["search_role"],

            # 이번 단계에서는 변경하지 않음.

            "role_changed": False,

            "mapping_approved": False,

            "setting_filter_eligible": False,

            "temporal_conflict_eligible": False,
        })

    return rows


# ==================================================
# 9. 개념별 작품 DF 및 대표 작품 조회
# ==================================================

def load_impact(concept_ids):

    if not concept_ids:

        return []

    # JSON 입력을 SQL 문자열에 안전하게 전달.

    payload = json.dumps(
        sorted(set(concept_ids)),
        ensure_ascii=False,
    ).replace("'", "''")

    sql = f"""
        WITH wanted AS MATERIALIZED (

            SELECT jsonb_array_elements_text(
                '{payload}'::jsonb
            ) AS concept_id

        ),

        memberships AS MATERIALIZED (

            SELECT
                c.concept_id,
                c.content_id

            FROM dictionary_v2
                .v_content_concept_catalogue_v1 c

            JOIN wanted w
              ON w.concept_id = c.concept_id

            UNION

            SELECT
                c.concept_id,
                c.content_id

            FROM dictionary_v2
                .book_concept_setting_association_v1 c

            JOIN wanted w
              ON w.concept_id = c.concept_id

        ),

        ranked AS MATERIALIZED (

            SELECT
                m.concept_id,

                c.content_id,

                c.content_type,

                c.title,

                c.release_year,

                ROW_NUMBER() OVER (

                    PARTITION BY
                        m.concept_id,
                        c.content_type

                    ORDER BY c.content_id

                ) AS sample_rank

            FROM memberships m

            JOIN serving_v1.content c

              ON c.content_id = m.content_id

        )

        SELECT json_build_object(

            'concept_id', concept_id,

            'content_type', content_type,

            'df', COUNT(*),

            'sample_contents',

                COALESCE(

                    jsonb_agg(

                        jsonb_build_object(

                            'content_id',
                                content_id,

                            'title', title,

                            'release_year',
                                release_year

                        )

                        ORDER BY sample_rank

                    ) FILTER (
                        WHERE sample_rank <= 5
                    ),

                    '[]'::jsonb

                )

        )::text

        FROM ranked

        GROUP BY
            concept_id,
            content_type

        ORDER BY
            concept_id,
            content_type;
    """

    return query_json(sql)


# ==================================================
# 10. 실행
# ==================================================

def main():

    dictionary = read_json(DICTIONARY)

    if dictionary["base_build_id"] != BUILD_ID:

        raise RuntimeError(
            "기존 시대 빌드 ID 불일치"
        )

    valid_codes = {

        r["era_code"]

        for r in dictionary["eras"]
    }

    if not set(
        ALIAS_OWNER_OVERRIDE.values()
    ) <= valid_codes:

        raise RuntimeError(
            "별칭 소유권 시대 코드 오류"
        )

    raw, curated, old = build_indexes(
        dictionary
    )

    class_index, missing_types = (
        build_class_index()
    )

    print("=== 1. 원본 Wikidata 별칭 충돌 ===")

    raw_collisions = []

    for alias, codes in sorted(raw.items()):

        if len(codes) <= 1:
            continue

        record = {

            "normalized_alias": alias,

            "candidate_eras":
                sorted(codes),
        }

        raw_collisions.append(record)

        print(json.dumps(
            record,
            ensure_ascii=False,
        ))

    print("\n=== 2. P31 클래스 캐시 ===")

    print(
        "클래스 정보 보유 시대:",
        len(class_index)
    )

    print(
        "미수집 클래스 QID:",
        sorted(missing_types)
    )

    concepts = load_concepts()

    rows = classify_concepts(

        concepts,

        dictionary,

        raw,

        curated,

        old,

        class_index,
    )

    impacts = load_impact([

        row["concept_id"]

        for row in rows

        if row["mapping_status"]
        != "EXISTING_PRESERVED"
    ])

    impact_index = defaultdict(dict)

    for row in impacts:

        impact_index[
            row["concept_id"]
        ][row["content_type"]] = {

            "df": row["df"],

            "sample_contents":
                row["sample_contents"],
        }

    for row in rows:

        impact = impact_index.get(
            row["concept_id"]
        )

        row["impact"] = impact

        row["df_total"] = (

            sum(
                value["df"]
                for value in impact.values()
            )

            if impact is not None

            else (
                None
                if row["mapping_status"]
                == "EXISTING_PRESERVED"
                else 0
            )
        )

    rows.sort(

        key=lambda row: (

            -(row["df_total"] or 0),

            row["concept_id"],
        )
    )

    print("\n=== 3. 매핑 후보 및 영향 범위 ===")

    for row in rows:

        if row["mapping_status"] == (
            "EXISTING_PRESERVED"
        ):
            continue

        impact = row["impact"] or {}

        print(

            row["concept_label"],

            "|", row["proposed_era_code"],

            "|", row["mapping_status"],

            "| DF:", row["df_total"],

            "| 영화:", impact.get(
                "movie", {}
            ).get("df", 0),

            "| 드라마:", impact.get(
                "tv", {}
            ).get("df", 0),

            "| 도서:", impact.get(
                "book", {}
            ).get("df", 0),

            "|", row["mapping_reason"],
        )

    print("\n=== 4. 문맥 확인 대상 대표 작품 ===")

    for row in rows:

        if row["mapping_status"] not in {

            "CONTEXT_REQUIRED",

            "ALIAS_COLLISION",

            "EXCLUDED_ALIAS",

            "EXCLUDED_CLASS_LABEL",

            "EXISTING_REVIEW",

        }:

            continue

        print(
            "\n",
            row["concept_label"],
            "|", row["mapping_status"],
        )

        for media, info in (
            row["impact"] or {}
        ).items():

            print(
                " ", media,
                "| DF:", info["df"]
            )

            for work in info["sample_contents"]:

                print(
                    "    ",
                    work["content_id"],
                    "|", work["title"],
                    "|", work["release_year"],
                )

    new_candidates = [

        row

        for row in rows

        if row["mapping_status"]
        == "NEW_EXACT_CANDIDATE"
    ]

    print("\n=== 5. 신규 정확 일치 후보 ===")

    for row in new_candidates:

        print(

            row["concept_label"],

            "->", row["proposed_era_code"],

            "| DF:", row["df_total"],

            "| role:", row["search_role"],
        )

    report = {

        "policy_version": VERSION,

        "base_build_id": BUILD_ID,

        "dictionary_sha256":
            sha256(DICTIONARY),

        "policy_sha256":
            sha256(Path(__file__)),

        "draft_sha256":
            sha256(DRAFT),

        "total_concepts": len(concepts),

        "matched_concepts": len(rows),

        "raw_alias_collisions":
            raw_collisions,

        "missing_class_qids":
            sorted(missing_types),

        "mapping_status": dict(Counter(

            row["mapping_status"]

            for row in rows

        )),

        "new_exact_candidates":
            len(new_candidates),

        "new_candidate_memberships": sum(

            row["df_total"] or 0

            for row in new_candidates
        ),

        "alias_owner_override":
            ALIAS_OWNER_OVERRIDE,

        "role_changed": 0,

        "approved_mappings": 0,

        "db_changed": False,

        "wikidata_api_called": False,

        "llm_api_called": False,
    }

    write_json(

        OUT / "13_era_concept_mapping_preview.json",

        rows,
    )

    write_json(

        OUT / "13_era_concept_mapping_summary.json",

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