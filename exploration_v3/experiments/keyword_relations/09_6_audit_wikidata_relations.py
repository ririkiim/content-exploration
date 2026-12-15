
import csv
import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "staging" / "poc_entity"
OUT = ROOT / "staging" / "poc_entity" / "09_6_relation_audit"
OUT.mkdir(parents=True, exist_ok=True)

RELATIONS = SOURCE / "06_candidate_relations.csv"
QUALITY = SOURCE / "09_relation_quality_review.csv"
TERM_PAIRS = SOURCE / "12_strict_relation_term_pairs.csv"


def read_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write_rows(path, rows):
    if not rows:
        return
    fields = list(dict.fromkeys(
        k for row in rows for k in row
    ))
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def terms(value):
    return {
        x.strip().casefold()
        for x in (value or "").split("|")
        if x.strip()
    }


def key(row):
    return (
        row["source_qid"],
        row["property"],
        row["target_qid"],
    )


def label_check(term_values, ko, en):
    labels = {
        x.strip().casefold()
        for x in (ko, en)
        if x and x.strip()
    }
    return "LABEL_MATCH" if terms(term_values) & labels else "NEEDS_MAPPING_CHECK"


relations = read_rows(RELATIONS)
quality = read_rows(QUALITY)
pairs = read_rows(TERM_PAIRS)

quality_lookup = {}
for row in quality:
    k = key(row)
    if k in quality_lookup:
        raise ValueError(f"중복 QID 관계: {k}")
    quality_lookup[k] = row

relation_lookup = {}
audit = []

for row in relations:
    k = key(row)
    if k in relation_lookup:
        raise ValueError(f"중복 원본 관계: {k}")

    relation_lookup[k] = row
    q = quality_lookup.get(k)

    if q is None:
        raise ValueError(f"검토 메타데이터 없음: {k}")

    source_match = label_check(
        row["source_terms"],
        q["source_label_ko"],
        q["source_label_en"],
    )
    target_match = label_check(
        row["target_terms"],
        q["target_label_ko"],
        q["target_label_en"],
    )

    prop = row["property"]

    if prop == "P279":
        suggested = "NARROWER"
    elif prop == "P361":
        suggested = "PART_OF"
    else:
        suggested = "UNSUPPORTED"

    issues = []

    if row.get("skip_reason"):
        issues.append("SOURCE_EXCLUDED")
    if source_match != "LABEL_MATCH":
        issues.append("SOURCE_MAPPING_CHECK")
    if target_match != "LABEL_MATCH":
        issues.append("TARGET_MAPPING_CHECK")
    if q.get("flags"):
        issues.append("EXISTING_RISK_FLAGS")
    if suggested == "UNSUPPORTED":
        issues.append("UNKNOWN_PROPERTY")

    audit.append({
        **row,
        "source_label_ko": q["source_label_ko"],
        "source_label_en": q["source_label_en"],
        "source_description_ko": q["source_description_ko"],
        "source_description_en": q["source_description_en"],
        "target_label_ko": q["target_label_ko"],
        "target_label_en": q["target_label_en"],
        "target_description_ko": q["target_description_ko"],
        "target_description_en": q["target_description_en"],
        "existing_flags": q.get("flags", ""),
        "source_mapping_signal": source_match,
        "target_mapping_signal": target_match,
        "qid_direction_relation": suggested,
        "audit_flags": "|".join(issues),
        "audit_status": (
            "EXCLUDED" if row.get("skip_reason")
            else "REVIEW_REQUIRED"
        ),
        "mapping_review": "PENDING",
        "relation_review": "PENDING",
        "review_note": "",
    })


pair_audit = []

for row in pairs:
    try:
        evidence = json.loads(row["evidence"])
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"근거 JSON 오류: {row['source_term']} → "
            f"{row['target_term']}"
        ) from exc

    evidence_status = []
    matched = []

    for ev in evidence:
        k = (
            ev.get("source_qid"),
            ev.get("property"),
            ev.get("target_qid"),
        )
        rel = relation_lookup.get(k)

        if rel is None:
            evidence_status.append("EVIDENCE_NOT_FOUND")
            continue

        a = row["source_term"].strip().casefold()
        b = row["target_term"].strip().casefold()

        if (
            a not in terms(rel["source_terms"])
            or b not in terms(rel["target_terms"])
        ):
            evidence_status.append("TERM_DIRECTION_OR_MAPPING_MISMATCH")
        else:
            evidence_status.append("MATCHED")

        matched.append(k)

    # 근거가 여러 개이거나 기존 위험 플래그가 있는 경우 보류.
    if (
        not evidence_status
        or any(x != "MATCHED" for x in evidence_status)
    ):
        status = "EVIDENCE_REVIEW"
    else:
        status = "REVIEW_REQUIRED"

    pair_audit.append({
        **row,
        "evidence_check": "|".join(evidence_status),
        "linked_qid_relations": json.dumps(
            matched, ensure_ascii=False
        ),
        "audit_status": status,
        "mapping_review": "PENDING",
        "relation_review": "PENDING",
        "review_note": "",
    })


write_rows(
    OUT / "01_qid_relation_audit.csv", audit
)
write_rows(
    OUT / "02_term_pair_audit.csv", pair_audit
)

report = {
    "qid_relations": len(audit),
    "term_pairs": len(pair_audit),
    "qid_relation_status": dict(Counter(
        r["audit_status"] for r in audit
    )),
    "qid_direction": dict(Counter(
        r["qid_direction_relation"] for r in audit
    )),
    "source_mapping_signal": dict(Counter(
        r["source_mapping_signal"] for r in audit
    )),
    "target_mapping_signal": dict(Counter(
        r["target_mapping_signal"] for r in audit
    )),
    "term_pair_status": dict(Counter(
        r["audit_status"] for r in pair_audit
    )),
    "auto_approved": 0,
    "database_modified": False,
    "note": (
        "Label matching is only a mapping signal, "
        "not semantic validation."
    ),
}

(OUT / "03_audit_report.json").write_text(
    json.dumps(report, ensure_ascii=False, indent=2),
    encoding="utf-8"
)

print(json.dumps(report, ensure_ascii=False, indent=2))
print("결과 폴더:", OUT)
