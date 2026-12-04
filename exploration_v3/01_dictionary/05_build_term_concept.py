
#!/usr/bin/env python3
"""STEP 05-A: 기존 07 매핑 + DEFERRED 임시 개념 연결."""

import csv
import hashlib
import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "01_dictionary"
OUT = BASE / "output"

TERMS = OUT / "dict_terms.csv"
CONCEPTS = OUT / "dict_concepts.csv"
CONTENT_TERMS = OUT / "dict_content_term.csv"

SRC = (
    ROOT / "experiments/keyword_relations/results"
    / "07_provisional_entities"
)
SOURCE_MAP = SRC / "07_term_entity_map.csv"

NEW_CONCEPTS = OUT / "dict_concepts_step05.csv"
NEW_MAP = OUT / "dict_term_concept.csv"
REPORT = OUT / "05a_report.json"


def norm(value):
    return " ".join(str(value or "").split())


def read_rows(path, required):
    if not path.exists():
        raise FileNotFoundError(path)

    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fields = list(reader.fieldnames or [])

        missing = set(required) - set(fields)
        if missing:
            raise ValueError(f"{path.name}: 누락 {missing}")

        return list(reader), fields


def write_rows(path, rows, fields):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def deferred_id(term):
    digest = hashlib.sha256(
        norm(term).encode("utf-8")
    ).hexdigest()[:20]
    return f"E_{digest}"


def main():
    terms, _ = read_rows(
        TERMS, {"term_id", "term", "term_status"}
    )
    concepts, concept_fields = read_rows(
        CONCEPTS,
        {"concept_id", "concept_name", "concept_type",
         "concept_status", "search_role", "role_basis"},
    )
    old_map, _ = read_rows(
        SOURCE_MAP, {"term_uid", "term", "entity_uid",
                     "mapping_basis", "mapping_status"}
    )
    content_terms, _ = read_rows(
        CONTENT_TERMS,
        {"content_term_id", "content_id", "term_id"}
    )

    # 1. 기존 단어와 개념 인덱스
    term_by_id = {}
    term_by_text = {}

    for row in terms:
        tid = row["term_id"]
        key = norm(row["term"])

        if tid in term_by_id or key in term_by_text:
            raise ValueError(f"중복 단어: {tid}, {key}")

        term_by_id[tid] = row
        term_by_text[key] = row

    concept_ids = {r["concept_id"] for r in concepts}

    if len(concept_ids) != len(concepts):
        raise ValueError("기존 개념 ID 중복")

    mappings = []
    mapped_ids = set()

    # 2. 기존 07 매핑 보존
    for row in old_map:
        key = norm(row["term"])
        term = term_by_text.get(key)

        if term is None:
            raise ValueError(f"07 단어를 찾을 수 없음: {key}")

        tid = term["term_id"]
        cid = row["entity_uid"]

        if row["term_uid"] != tid:
            raise ValueError(
                f"07 term_uid 불일치: {key}"
            )

        if cid not in concept_ids:
            raise ValueError(
                f"07 개념 ID 누락: {cid}"
            )

        if tid in mapped_ids:
            raise ValueError(f"기존 단어 중복 매핑: {tid}")

        mapped_ids.add(tid)

        mappings.append({
            "term_id": tid,
            "concept_id": cid,
            "mapping_basis": row["mapping_basis"],
            "mapping_status": row["mapping_status"],
            "review_status": "SOURCE_07",
        })

    old_count = len(mappings)

    # 3. DEFERRED 단어별 임시 개념 생성
    new_rows = []

    for term in terms:
        if term["term_status"] != "DEFERRED":
            continue

        tid = term["term_id"]

        if tid in mapped_ids:
            raise ValueError(
                f"DEFERRED가 이미 매핑됨: {term['term']}"
            )

        cid = deferred_id(term["term"])

        if cid in concept_ids:
            raise ValueError(f"개념 ID 충돌: {cid}")

        concept_ids.add(cid)
        mapped_ids.add(tid)

        new_concept = {
            "concept_id": cid,
            "concept_name": term["term"],
            "concept_type": "KEYWORD",
            "concept_status": "PROVISIONAL",
            "member_count": "1",
            "member_terms": json.dumps(
                [term["term"]], ensure_ascii=False
            ),
            "creation_basis": "DEFERRED_PLACEHOLDER",
            "search_role": "TOPIC",
            "role_basis": "DEFAULT",
            "definition": "",
            "definition_source": "",
            "source_wikidata_qid": "",
        }

        new_rows.append(new_concept)

        mappings.append({
            "term_id": tid,
            "concept_id": cid,
            "mapping_basis": "DEFERRED_PLACEHOLDER",
            "mapping_status": "PROVISIONAL",
            "review_status": "SENSE_UNRESOLVED",
        })

    # 4. 미연결 단어 검증
    unmapped = [
        row for row in terms
        if row["term_id"] not in mapped_ids
    ]

    unexpected = [
        row for row in unmapped
        if row["term_status"] != "DATA_ERROR"
    ]

    if unexpected:
        raise ValueError(
            "예상하지 못한 미연결 단어: "
            + str([x["term"] for x in unexpected[:20]])
        )

    # 5. 작품 기록까지 연결 가능 여부 검사
    status_by_term = {
        row["term_id"]: row["term_status"]
        for row in terms
    }

    content_counts = Counter()
    unique_ct_ids = set()

    for row in content_terms:
        ctid = row["content_term_id"]
        tid = row["term_id"]

        if ctid in unique_ct_ids:
            raise ValueError(f"content_term_id 중복: {ctid}")

        unique_ct_ids.add(ctid)

        if tid not in term_by_id:
            raise ValueError(f"사전에 없는 term_id: {tid}")

        if tid in mapped_ids:
            if status_by_term[tid] == "DEFERRED":
                content_counts["DEFERRED_PLACEHOLDER"] += 1
            else:
                content_counts["SOURCE_07"] += 1
        else:
            content_counts["DATA_ERROR"] += 1

    # 6. 핵심 불변 조건 검사
    if len(terms) != 19442:
        raise ValueError("단어 총수 변경")

    if len(concepts) != 19233:
        raise ValueError("기존 개념 총수 변경")

    if old_count != 19272:
        raise ValueError(
            f"기존 07 매핑 수 불일치: {old_count}"
        )

    if len(new_rows) != 161:
        raise ValueError(
            f"DEFERRED 수 불일치: {len(new_rows)}"
        )

    if len(unmapped) != 9:
        raise ValueError(
            f"DATA_ERROR 미연결 수 불일치: {len(unmapped)}"
        )

    if len(content_terms) != 125152:
        raise ValueError("작품 기록 총수 변경")

    all_concepts = concepts + new_rows

    if len(all_concepts) != 19394:
        raise ValueError("최종 개념 수 불일치")

    if len(mappings) != 19433:
        raise ValueError("최종 매핑 수 불일치")

    # 7. 저장
    map_fields = [
        "term_id",
        "concept_id",
        "mapping_basis",
        "mapping_status",
        "review_status",
    ]

    write_rows(NEW_CONCEPTS, all_concepts, concept_fields)
    write_rows(NEW_MAP, mappings, map_fields)

    report = {
        "original_terms": len(terms),
        "original_concepts": len(concepts),
        "original_07_mappings": old_count,
        "deferred_concepts_added": len(new_rows),
        "total_concepts": len(all_concepts),
        "total_term_concept_mappings": len(mappings),
        "unmapped_data_error_terms": len(unmapped),
        "unmapped_examples": [
            r["term"] for r in unmapped
        ],
        "content_rows": len(content_terms),
        "content_mapping_counts": dict(content_counts),
        "content_rows_accounted_for": sum(
            content_counts.values()
        ),
        "llm_senses_imported": 0,
        "auto_approved_senses": 0,
    }

    REPORT.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print("\n=== STEP 05-A 완료 ===")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print("\n개념표:", NEW_CONCEPTS)
    print("단어-개념표:", NEW_MAP)


if __name__ == "__main__":
    main()
