
#!/usr/bin/env python3
"""07: 단어 보존, 보수적 표기 묶음, 임시 개념 엔터티 생성."""

import csv
import hashlib
import json
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
V3 = HERE.parents[1]
STAGING = V3 / "staging/entity"
RESULTS = HERE / "results"
OUT = RESULTS / "07_provisional_entities"

TERMS = RESULTS / "dictionary_terms.csv"
VARIANTS = STAGING / "03_variant_candidates.csv"
MALFORMED = STAGING / "03_malformed_keywords.csv"
WIKIDATA = STAGING / "06_2/06_2_ranked_candidates.csv"
FEATURES = RESULTS / "jina_candidate_features.csv"
CONTENT = V3 / "content_keyword_export.csv"

# 임의의 의미 통합 금지
MAX_GROUP_SIZE = 3

# 허브 판정은 확정 기준이 아니라 실험용 위험 플래그
HUB_THRESHOLD = 50

# 명확한 콘텐츠 형식 태그만 우선 지정.
# 추후 규칙 확장 가능
METADATA_TERMS = {
    "컬러시네마스코프",
    "흑백시네마스코프",
    "단편영화",
    "독립영화",
    "short film",
    "소설원작",
}

KNOWN_DATA_ERRORS = {
    "실화바탕바탕",
    "옴니버스영화영화",
    "인형애니메이션메이션",
    "페이크다큐멘터리멘터리",
    "tvtv드라마원작",
    "공동경비구역(jsa)(jsa)",
}

BLOCKED_SPACING_GROUPS = {
    frozenset(("run away", "runaway")),
}

TEMPORAL_PATTERN = re.compile(
    r"^(?:\d{3,4}년(?:대)?|\d{1,2}세기|\d{4}s)$",
    re.IGNORECASE,
)


def normalize_match(value):
    # 매칭용. 원본 문자열은 수정하지 않는다.
    return " ".join(str(value or "").split())


def normalize_variant(value):
    # 명백한 공백 차이를 확인할 때만 사용
    text = unicodedata.normalize("NFKC", str(value))
    return re.sub(r"\s+", "", text)


def stable_id(prefix, value):
    digest = hashlib.sha256(
        value.encode("utf-8")
    ).hexdigest()[:20]
    return f"{prefix}_{digest}"


def read_csv(path, required=(), optional=False):
    if not path.exists():
        if optional:
            print(f"[선택 파일 없음] {path.name}")
            return []
        raise FileNotFoundError(path)

    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = set(required) - set(reader.fieldnames or [])
        if missing:
            raise ValueError(
                f"{path.name}: 누락 컬럼 {sorted(missing)}"
            )
        return list(reader)


def write_csv(path, rows, fields):
    with path.open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        writer = csv.DictWriter(
            f, fieldnames=fields, extrasaction="ignore"
        )
        writer.writeheader()
        writer.writerows(rows)


def main():
    OUT.mkdir(parents=True, exist_ok=True)

    terms = read_csv(TERMS, {"term_id", "term"})
    variants = read_csv(
        VARIANTS, {"term_a", "term_b", "evidence"}
    )
    malformed = read_csv(
        MALFORMED, {"term"}, optional=True
    )
    wikidata = read_csv(
        WIKIDATA, {"term", "qid"}, optional=True
    )
    features = read_csv(
        FEATURES,
        {"query", "candidate", "candidate_indegree"},
        optional=True,
    )
    contents = read_csv(
        CONTENT,
        {"keyword_normalized", "content_id"},
    )

    # 1. 내부 단어 목록
    by_key = {}
    by_id = {}

    for row in terms:
        key = normalize_match(row["term"])
        tid = row["term_id"]

        if not key:
            raise ValueError("빈 단어 발견")
        if key in by_key:
            raise ValueError(f"정규화 키 충돌: {key!r}")
        if tid in by_id:
            raise ValueError(f"term_id 중복: {tid}")

        by_key[key] = row
        by_id[tid] = row

    # 2. 작품 수(df): 대표 이름 선정에만 사용
    content_sets = defaultdict(set)

    for row in contents:
        key = normalize_match(row["keyword_normalized"])
        if key in by_key and row["content_id"]:
            content_sets[key].add(row["content_id"])

    # 3. 기존 위험 근거
    malformed_keys = {
        normalize_match(row["term"])
        for row in malformed
    }

    qids_by_key = defaultdict(set)
    for row in wikidata:
        key = normalize_match(row["term"])
        qid = row["qid"].strip()
        if key in by_key and re.fullmatch(r"Q[1-9]\d*", qid):
            qids_by_key[key].add(qid)

    indegree = defaultdict(int)

    for row in features:
        key = normalize_match(row["candidate"])
        try:
            value = int(float(row["candidate_indegree"]))
        except (TypeError, ValueError):
            continue
        indegree[key] = max(indegree[key], value)

    term_info = {}

    for key, row in by_key.items():
        original = row["term"]
        compact = normalize_variant(original)
        flags = []

        if re.fullmatch(r"[가-힣]", compact):
            flags.append("SINGLE_HANGUL")
        elif re.fullmatch(r"[가-힣]{2}", compact):
            flags.append("SHORT_HANGUL_2")

        if re.fullmatch(r"[A-Za-z]{1,3}", compact):
            flags.append("SHORT_LATIN")

        if len(qids_by_key[key]) > 1:
            flags.append("MULTIPLE_QID_CANDIDATES")

        if indegree[key] >= HUB_THRESHOLD:
            flags.append("HIGH_EMBEDDING_INDEGREE")

        if key in malformed_keys or key in KNOWN_DATA_ERRORS:
            flags.append("MALFORMED")

        is_metadata = (
            key.casefold() in METADATA_TERMS
            or "원작" in key
        )

        if is_metadata:
            flags.append("METADATA_PATTERN")

        is_temporal = bool(
            TEMPORAL_PATTERN.fullmatch(key)
        )

        if is_temporal:
            flags.append("TEMPORAL_PATTERN")

        # 위험 없음 = 의미가 확정됨, 은 절대 아니다.
        # 다의 위험이 높은 일부만 자동 엔터티 생성 보류.
        deferred = "SINGLE_HANGUL" in flags
        erroneous = "MALFORMED" in flags

        if erroneous:
            status = "DATA_ERROR"
        elif deferred:
            status = "DEFERRED"
        elif is_metadata:
            status = "METADATA"
        elif is_temporal:
            status = "TEMPORAL"
        else:
            status = "SINGLETON"

        term_info[key] = {
            "source_term_id": row["term_id"],
            "term_uid": stable_id("T", key),
            "term": original,
            "match_key": key,
            "content_df": len(content_sets[key]),
            "risk_flags": flags,
            "status": status,
            "eligible": not deferred and not erroneous,
            "entity_type": (
                "METADATA" if is_metadata
                else "TIME_PERIOD" if is_temporal
                else "KEYWORD"
            ),
            "qid_candidate_count": len(qids_by_key[key]),
        }

    # 4. 명백한 공백 표기 변형 쌍만 승인 대상
    allowed_pairs = set()

    for row in variants:
        if row["evidence"] != "SPACING_ONLY":
            continue

        a = normalize_match(row["term_a"])
        b = normalize_match(row["term_b"])

        if a not in term_info or b not in term_info or a == b:
            continue

        if not (
            term_info[a]["eligible"]
            and term_info[b]["eligible"]
        ):
            continue

        # 의미 유사도 또는 LLM 판단은 사용하지 않는다.
        if normalize_variant(a) != normalize_variant(b):
            continue

        # 엔터티 유형 충돌 방지
        if term_info[a]["entity_type"] != term_info[b]["entity_type"]:
            continue

        if frozenset((a, b)) in BLOCKED_SPACING_GROUPS:
            continue

        allowed_pairs.add(frozenset((a, b)))

    # 5. 연쇄 통합 방지: 모든 내부 쌍에 근거가 있어야 함
    # 연결된 성분을 무조건 합치는 Union-Find는 사용하지 않음.
    groups = [[key] for key in sorted(term_info)
              if term_info[key]["eligible"]]

    # 작은 표기 묶음부터 확장
    group_index = {
        group[0]: index for index, group in enumerate(groups)
    }

    for pair in sorted(
        allowed_pairs, key=lambda x: tuple(sorted(x))
    ):
        a, b = sorted(pair)
        ia = group_index[a]
        ib = group_index[b]

        if ia == ib:
            continue

        ga = groups[ia]
        gb = groups[ib]

        if not ga or not gb:
            continue

        combined = sorted(ga + gb)

        if len(combined) > MAX_GROUP_SIZE:
            continue

        # A-B와 B-C만으로 A-C가 통합되지 않도록.
        if not all(
            frozenset((x, y)) in allowed_pairs
            for i, x in enumerate(combined)
            for y in combined[i + 1:]
        ):
            continue

        groups[ia] = combined
        groups[ib] = []

        for key in combined:
            group_index[key] = ia

    groups = [g for g in groups if g]

    # 6. 임시 엔터티 생성
    entities = []
    mappings = []
    assigned = set()

    def name_priority(key):
        item = term_info[key]
        is_korean = bool(
            re.search(r"[가-힣]", item["term"])
        )
        return (
            -int(is_korean),
            -item["content_df"],
            len(item["term"]),
            item["term"],
        )

    for group in groups:
        # 구성원 정렬이 달라져도 같은 ID
        signature = "\x1f".join(sorted(group))
        entity_uid = stable_id("E", signature)

        representative_key = sorted(
            group, key=name_priority
        )[0]
        rep = term_info[representative_key]

        entities.append({
            "entity_uid": entity_uid,
            "entity_name": rep["term"],
            "entity_type": rep["entity_type"],
            "entity_status": "PROVISIONAL",
            "member_count": len(group),
            "member_terms": json.dumps(
                [term_info[k]["term"] for k in group],
                ensure_ascii=False,
            ),
            "wikidata_qid": "",
            "creation_basis": (
                "SPACING_ONLY"
                if len(group) > 1
                else "SINGLETON"
            ),
        })

        for key in group:
            assigned.add(key)
            item = term_info[key]
            item["status"] = (
                "GROUPED" if len(group) > 1
                else item["status"]
            )
            mappings.append({
                "term_uid": item["term_uid"],
                "term": item["term"],
                "entity_uid": entity_uid,
                "mapping_basis": (
                    "SPACING_ONLY"
                    if len(group) > 1
                    else "PROVISIONAL_SINGLETON"
                ),
                "mapping_status": (
                    "ACCEPTED_SURFACE"
                    if len(group) > 1
                    else "PROVISIONAL"
                ),
            })

    # 7. 보류 또는 오류는 엔터티 없이 원본만 유지
    term_rows = []

    for key, item in sorted(term_info.items()):
        term_rows.append({
            "source_term_id": item["source_term_id"],
            "term_uid": item["term_uid"],
            "term": item["term"],
            "content_df": item["content_df"],
            "term_status": item["status"],
            "entity_type_candidate": item["entity_type"],
            "risk_flags": "|".join(item["risk_flags"]),
            "qid_candidate_count": item["qid_candidate_count"],
            "has_provisional_entity": int(key in assigned),
        })

    write_csv(
        OUT / "07_terms.csv", term_rows,
        [
            "source_term_id", "term_uid", "term",
            "content_df", "term_status",
            "entity_type_candidate", "risk_flags",
            "qid_candidate_count",
            "has_provisional_entity",
        ],
    )

    write_csv(
        OUT / "07_entities.csv", entities,
        [
            "entity_uid", "entity_name", "entity_type",
            "entity_status", "member_count",
            "member_terms", "wikidata_qid",
            "creation_basis",
        ],
    )

    write_csv(
        OUT / "07_term_entity_map.csv", mappings,
        [
            "term_uid", "term", "entity_uid",
            "mapping_basis", "mapping_status",
        ],
    )

    counts = Counter(
        row["term_status"] for row in term_rows
    )

    report = {
        "total_terms": len(term_rows),
        "provisional_entities": len(entities),
        "mapped_terms": len(mappings),
        "unmapped_terms": len(term_rows) - len(mappings),
        "multi_term_groups": sum(
            e["member_count"] > 1 for e in entities
        ),
        "status_counts": dict(counts),
        "allowed_spacing_pairs": len(allowed_pairs),
        "database_modified": False,
        "semantic_merges_performed": False,
    }

    with (OUT / "07_report.json").open(
        "w", encoding="utf-8"
    ) as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print("\n=== 07 임시 엔터티 구축 완료 ===")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print("결과:", OUT.resolve())


if __name__ == "__main__":
    main()
