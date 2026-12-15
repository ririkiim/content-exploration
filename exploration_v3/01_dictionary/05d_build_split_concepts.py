
#!/usr/bin/env python3
"""STEP 05-D: 승인한 두 단어의 의미 개념 생성 + 작품 매핑 후보."""

import csv
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "01_dictionary/output"

SPLIT_POLICY = OUT / "05c_term_policy.csv"
REVIEW = OUT / "05c_reviewed_senses.csv"
CONCEPTS = OUT / "dict_concepts_step05.csv"
TERM_MAP = OUT / "dict_term_concept.csv"
CONTENT_TERM = OUT / "dict_content_term.csv"

NEW_CONCEPTS = OUT / "dict_concepts_step05d.csv"
NEW_TERM_MAP = OUT / "dict_term_concept_step05d.csv"
NEW_CONTENT_MAP = OUT / "05d_content_concept_candidates.csv"
REPORT = OUT / "05d_report.json"

APPROVED_SPLITS = {
    "부자": {"S1", "S2"},
    "파리": {"S1", "S2"},
}


def read_csv(path, required=()):
    if not path.exists():
        raise FileNotFoundError(path)
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fields = reader.fieldnames or []
        missing = set(required) - set(fields)
        if missing:
            raise ValueError(f"{path.name}: 누락 컬럼 {missing}")
        return list(reader), fields


def write_csv(path, rows, fields):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def find_pilot():
    preferred = ROOT / "staging/entity/07_2/pilot_v2_4/07_2c"
    if (preferred / "07_2c_content_senses.csv").exists():
        return preferred

    found = list(ROOT.rglob("07_2c_content_senses.csv"))
    if len(found) != 1:
        raise ValueError(
            f"07-2C 파일 위치를 확인하세요: {found}"
        )
    return found[0].parent


def make_id(term, sense_id):
    value = f"{term}\x1f{sense_id}"
    digest = hashlib.sha256(
        value.encode("utf-8")
    ).hexdigest()[:20]
    return "E_S_" + digest


def main():
    policies, _ = read_csv(
        SPLIT_POLICY, {"term", "decision"}
    )
    reviews, _ = read_csv(
        REVIEW,
        {"term", "term_id", "sense_id",
         "sense_label", "sense_meaning", "review_decision"}
    )
    concepts, concept_fields = read_csv(
        CONCEPTS, {"concept_id"}
    )
    mappings, map_fields = read_csv(
        TERM_MAP, {"term_id", "concept_id"}
    )
    content_rows, _ = read_csv(
        CONTENT_TERM,
        {"content_term_id", "content_id", "term_id"}
    )

    selected = {
        r["term"] for r in policies
        if r["decision"] == "SPLIT"
    }
    if selected != set(APPROVED_SPLITS):
        raise ValueError(f"SPLIT 정책 불일치: {selected}")

    # 1. 분리할 의미 후보 4개 확인
    selected_senses = {}
    term_ids = {}

    for r in reviews:
        term = r["term"]
        if term not in selected:
            continue

        sid = r["sense_id"]
        key = (term, sid)

        if sid not in APPROVED_SPLITS[term]:
            raise ValueError(f"예상 외 의미: {key}")
        if r["review_decision"] != "SPLIT":
            raise ValueError(f"검토 결정 불일치: {key}")
        if key in selected_senses:
            raise ValueError(f"중복 의미: {key}")

        selected_senses[key] = r

        if term in term_ids and term_ids[term] != r["term_id"]:
            raise ValueError(f"단어 ID 충돌: {term}")
        term_ids[term] = r["term_id"]

    if len(selected_senses) != 4:
        raise ValueError(
            f"의미 후보 4개가 필요함: {len(selected_senses)}"
        )

    old_concept_ids = {r["concept_id"] for r in concepts}
    old_term_ids = {r["term_id"] for r in mappings}

    if not set(term_ids.values()).issubset(old_term_ids):
        raise ValueError("기존 단어 매핑이 없음")

    new_concept_rows = []
    new_mapping_rows = []

    # 2. 새 의미 개념 생성
    for (term, sid), r in sorted(selected_senses.items()):
        cid = make_id(term, sid)

        if cid in old_concept_ids:
            raise ValueError(f"개념 ID 충돌: {cid}")

        concept = {field: "" for field in concept_fields}
        concept.update({
            "concept_id": cid,
            "concept_name": f"{term} ({r['sense_label']})",
            "concept_type": "KEYWORD",
            "concept_status": "PROVISIONAL",
            "member_count": "1",
            "member_terms": json.dumps(
                [term], ensure_ascii=False
            ),
            "creation_basis": "MANUAL_SENSE_SPLIT",
            "search_role": "TOPIC",
            "role_basis": "MANUAL_POLICY_05C",
            "definition": r["sense_meaning"],
        })
        new_concept_rows.append(concept)

        new_mapping_rows.append({
            "term_id": term_ids[term],
            "concept_id": cid,
            "mapping_basis": "MANUAL_SENSE_SPLIT",
            "mapping_status": "PROVISIONAL",
            "review_status": "SENSE_POLICY_REVIEWED",
            "link_role": "SENSE_CANDIDATE",
        })

    # 3. 기존 매핑 보존
    updated_mappings = []

    for r in mappings:
        row = dict(r)
        if row["term_id"] in term_ids.values():
            row["link_role"] = "UNRESOLVED_PLACEHOLDER"
        else:
            row["link_role"] = "BASE"
        updated_mappings.append(row)

    updated_mappings.extend(new_mapping_rows)

    # 4. 작품-단어 기록 인덱스
    content_by_key = defaultdict(list)

    for r in content_rows:
        if r["term_id"] in term_ids.values():
            content_by_key[
                (r["term_id"], r["content_id"])
            ].append(r)

    # 5. 기존 LLM 작품 판정과 연결
    pilot = find_pilot()
    senses, _ = read_csv(
        pilot / "07_2c_content_senses.csv",
        {"term", "content_id", "status", "sense_id"}
    )

    verdicts = defaultdict(set)
    unresolved = Counter()

    for r in senses:
        term = r["term"].strip()
        if term not in selected:
            continue

        status = r["status"].strip().upper()

        if status in {"AMBIGUOUS", "INSUFFICIENT"}:
            unresolved[status] += 1
            continue

        if status != "RESOLVED":
            raise ValueError(
                f"알 수 없는 판정 상태: {term}/{r['content_id']}: {status}"
            )

        sid = r["sense_id"].strip()

        if (term, sid) not in selected_senses:
            raise ValueError(f"알 수 없는 의미: {term}/{sid}")

        verdicts[(term, r["content_id"].strip())].add(sid)

    if len(verdicts) != 30:
        raise ValueError(
            f"예상 작품 문맥 30건, 실제 {len(verdicts)}건"
        )

    candidates = []
    counts = Counter()

    for (term, content_id), sids in sorted(verdicts.items()):
        if len(sids) != 1:
            raise ValueError(
                f"한 작품에 복수 의미: {term}/{content_id}"
            )

        sid = next(iter(sids))
        tid = term_ids[term]
        links = content_by_key.get((tid, content_id), [])

        if not links:
            raise ValueError(
                f"작품-단어 기록 없음: {term}/{content_id}"
            )

        for link in links:
            candidates.append({
                "content_term_id": link["content_term_id"],
                "content_id": content_id,
                "term_id": tid,
                "concept_id": make_id(term, sid),
                "term": term,
                "sense_id": sid,
                "source_name": link.get("source_name", ""),
                "evidence_source": "07_2C_LLM",
                "assignment_status": "CANDIDATE_UNVERIFIED",
            })
            counts[term] += 1

    # 6. 원본 검증
    if len(concepts) != 19394:
        raise ValueError("기존 개념 수 변경")
    if len(mappings) != 19433:
        raise ValueError("기존 매핑 수 변경")
    if len(new_concept_rows) != 4:
        raise ValueError("신규 개념 수 불일치")

    all_concepts = concepts + new_concept_rows

    write_csv(
        NEW_CONCEPTS, all_concepts, concept_fields
    )
    write_csv(
        NEW_TERM_MAP,
        updated_mappings,
        map_fields + ["link_role"],
    )
    write_csv(
        NEW_CONTENT_MAP,
        candidates,
        [
            "content_term_id", "content_id",
            "term_id", "concept_id", "term",
            "sense_id", "source_name",
            "evidence_source", "assignment_status",
        ],
    )

    report = {
        "split_terms": sorted(selected),
        "new_sense_concepts": len(new_concept_rows),
        "total_concepts": len(all_concepts),
        "total_term_concept_mappings": len(updated_mappings),
        "resolved_content_contexts": len(verdicts),
        "unresolved_content_contexts": dict(unresolved),
        "candidate_content_term_rows": len(candidates),
        "candidate_rows_by_term": dict(counts),
        "auto_approved_assignments": 0,
        "original_files_modified": False,
    }

    REPORT.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
