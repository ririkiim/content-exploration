
#!/usr/bin/env python3
"""STEP 05 정식 결과 검증.

입력: 기존 STEP 05 CSV + 07-2C 실험
출력: 감사 JSON
DB 수정, 개념 생성, LLM 호출 없음
"""

import csv
import json
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OUT = HERE / "output"

FILES = {
    "terms": OUT / "dict_terms.csv",
    "concepts": OUT / "dict_concepts_step05.csv",
    "mapping": OUT / "dict_term_concept.csv",
    "content": OUT / "dict_content_term.csv",
}

REPORT = OUT / "05_final_audit.json"


def load(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        return list(reader), reader.fieldnames or []


def require(fields, names, filename):
    missing = set(names) - set(fields)
    if missing:
        raise ValueError(f"{filename}: 누락 컬럼 {missing}")


def find_column(fields, candidates):
    return next((x for x in candidates if x in fields), None)


def count_by(rows, column):
    return dict(Counter(
        r.get(column, "").strip() or "(EMPTY)"
        for r in rows
    ))


def find_pilot():
    preferred = (
        ROOT / "staging/entity/07_2/pilot_v2_4/07_2c"
        / "07_2c_content_senses.csv"
    )
    if preferred.exists():
        return preferred

    matches = list(
        ROOT.rglob("07_2c_content_senses.csv")
    )
    if len(matches) == 1:
        return matches[0]
    return None


def main():
    data = {}

    for name, path in FILES.items():
        if not path.exists():
            raise FileNotFoundError(path)
        data[name] = load(path)

    terms, tf = data["terms"]
    concepts, cf = data["concepts"]
    mappings, mf = data["mapping"]
    content, ctf = data["content"]

    require(tf, ["term_id"], "dict_terms")
    require(cf, ["concept_id"], "dict_concepts")
    require(mf, ["term_id", "concept_id"], "dict_term_concept")
    require(
        ctf,
        ["content_id", "term_id"],
        "dict_content_term",
    )

    text_col = find_column(
        tf,
        ["term", "term_text", "term_name",
         "keyword_normalized", "normalized_term"],
    )
    status_col = find_column(
        tf, ["status", "term_status", "review_status"]
    )

    if not text_col or not status_col:
        raise ValueError(
            "dict_terms.csv의 단어/상태 컬럼 확인 필요: "
            + str(tf)
        )

    # 1. ID 및 참조 무결성
    term_by_id = {r["term_id"]: r for r in terms}
    concept_ids = {r["concept_id"] for r in concepts}
    map_pairs = {
        (r["term_id"], r["concept_id"])
        for r in mappings
    }

    dangling_map_terms = [
        r for r in mappings
        if r["term_id"] not in term_by_id
    ]
    dangling_map_concepts = [
        r for r in mappings
        if r["concept_id"] not in concept_ids
    ]
    dangling_content_terms = [
        r for r in content
        if r["term_id"] not in term_by_id
    ]

    term_status = {
        tid: r[status_col].strip().upper()
        for tid, r in term_by_id.items()
    }
    term_text = {
        tid: r[text_col].strip()
        for tid, r in term_by_id.items()
    }

    map_by_status = Counter(
        term_status.get(r["term_id"], "UNKNOWN")
        for r in mappings
    )

    mapped_tids = {r["term_id"] for r in mappings}
    deferred_tids = {
        tid for tid, status in term_status.items()
        if status == "DEFERRED"
    }
    error_tids = {
        tid for tid, status in term_status.items()
        if status == "DATA_ERROR"
    }

    # 2. 작품 기록 집계
    unique_content_term = {
        (r["content_id"], r["term_id"])
        for r in content
    }

    content_status = Counter(
        term_status.get(r["term_id"], "UNKNOWN")
        for r in content
    )

    unique_by_status = Counter()
    for cid, tid in unique_content_term:
        unique_by_status[
            term_status.get(tid, "UNKNOWN")
        ] += 1

    source_col = find_column(
        ctf, ["source_name", "source"]
    )

    source_counts = (
        count_by(content, source_col)
        if source_col else {}
    )

    content_state_col = find_column(
        ctf, [
            "mapping_status",
            "status",
            "review_status",
        ]
    )

    content_state_counts = (
        count_by(content, content_state_col)
        if content_state_col else {}
    )

    # 3. 기존 07-2C 연결 확인
    pilot_path = find_pilot()
    pilot_report = {
        "found": bool(pilot_path)
    }

    if pilot_path:
        pilot, pf = load(pilot_path)
        require(
            pf,
            ["term", "content_id", "status", "sense_id"],
            "07_2c_content_senses",
        )

        available = {
            (term_text.get(tid, ""), cid)
            for cid, tid in unique_content_term
        }

        pilot_contexts = {
            (r["term"].strip(), r["content_id"].strip())
            for r in pilot
        }

        missing = sorted(pilot_contexts - available)

        pilot_report = {
            "found": True,
            "path": str(pilot_path),
            "source_rows": len(pilot),
            "unique_content_contexts": len(
                pilot_contexts
            ),
            "status_counts": count_by(
                pilot, "status"
            ),
            "matched_contexts": (
                len(pilot_contexts) - len(missing)
            ),
            "unmatched_contexts": len(missing),
            "unmatched_examples": missing[:20],
        }

    # 4. 최종 보고서
    report = {
        "base_dictionary": {
            "terms": len(terms),
            "unique_term_ids": len(term_by_id),
            "concepts": len(concepts),
            "unique_concept_ids": len(concept_ids),
            "mapping_rows": len(mappings),
            "unique_mapping_pairs": len(map_pairs),
            "term_status_counts": dict(
                Counter(term_status.values())
            ),
            "mapping_rows_by_term_status": dict(
                map_by_status
            ),
            "deferred_term_count": len(
                deferred_tids
            ),
            "deferred_with_mapping": len(
                deferred_tids & mapped_tids
            ),
            "data_error_term_count": len(
                error_tids
            ),
            "data_error_with_mapping": len(
                error_tids & mapped_tids
            ),
        },
        "content_terms": {
            "raw_rows": len(content),
            "unique_content_term_pairs": len(
                unique_content_term
            ),
            "duplicate_pair_rows": (
                len(content) - len(unique_content_term)
            ),
            "raw_rows_by_term_status": dict(
                content_status
            ),
            "unique_pairs_by_term_status": dict(
                unique_by_status
            ),
            "rows_by_source": source_counts,
            "mapping_status_column": (
                content_state_col
            ),
            "mapping_status_counts": (
                content_state_counts
            ),
            "reference_count_123375_difference": (
                len(content) - 123375
            ),
        },
        "pilot_07_2c": pilot_report,
        "integrity": {
            "dangling_mapping_term_ids": len(
                dangling_map_terms
            ),
            "dangling_mapping_concept_ids": len(
                dangling_map_concepts
            ),
            "dangling_content_term_ids": len(
                dangling_content_terms
            ),
            "duplicate_term_ids": (
                len(terms) - len(term_by_id)
            ),
            "duplicate_concept_ids": (
                len(concepts) - len(concept_ids)
            ),
            "duplicate_mapping_pairs": (
                len(mappings) - len(map_pairs)
            ),
        },
        "original_files_modified": False,
        "llm_calls": 0,
        "new_concepts": 0,
    }

    REPORT.write_text(
        json.dumps(
            report, ensure_ascii=False, indent=2
        ),
        encoding="utf-8"
    )

    print(json.dumps(
        report, ensure_ascii=False, indent=2
    ))


if __name__ == "__main__":
    main()
