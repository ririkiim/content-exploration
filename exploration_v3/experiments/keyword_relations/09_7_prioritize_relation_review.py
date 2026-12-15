
import csv
import json
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / "staging/poc_entity"
PREV = BASE / "09_6_relation_audit"
OUT = BASE / "09_7_relation_priority"
OUT.mkdir(parents=True, exist_ok=True)

QID_FILE = PREV / "01_qid_relation_audit.csv"
PAIR_FILE = PREV / "02_term_pair_audit.csv"

HIGH_FLAGS = {
    "HUB", "HIGH_CONTENT_COUNT",
    "EVIDENCE_NOT_FOUND",
    "TERM_DIRECTION_OR_MAPPING_MISMATCH",
}
REVIEW_FLAGS = {
    "MULTI_CANDIDATE", "OVERLAPPING_TERMS",
    "META_TERM", "UNKNOWN_TYPE",
}


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path, rows):
    if not rows:
        return
    fields = list(dict.fromkeys(
        k for row in rows for k in row
    ))
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def normalize(s):
    return " ".join((s or "").casefold().split())


def split_flags(value):
    return {
        s.strip()
        for s in (value or "").split("|")
        if s.strip()
    }


def check_label(term, ko, en):
    """해당 개별 키워드와 QID 표준 레이블 비교."""
    t = normalize(term)
    labels = {normalize(ko), normalize(en)}
    labels.discard("")

    return "EXACT" if t in labels else "NOT_EXACT"


qid_rows = read_csv(QID_FILE)
pairs = read_csv(PAIR_FILE)

qid_map = defaultdict(list)
for r in qid_rows:
    k = (
        r["source_qid"],
        r["property"],
        r["target_qid"],
    )
    qid_map[k].append(r)

results = []

for pair in pairs:
    reasons = []
    evidence_checks = []
    evidence = json.loads(pair["evidence"])

    if not evidence:
        reasons.append("NO_EVIDENCE")

    for ev in evidence:
        k = (
            ev["source_qid"],
            ev["property"],
            ev["target_qid"],
        )
        linked = qid_map.get(k, [])

        if len(linked) != 1:
            reasons.append("EVIDENCE_LOOKUP_AMBIGUOUS")
            continue

        q = linked[0]

        # 개별 키워드의 레이블을 검사.
        source_match = check_label(
            pair["source_term"],
            q["source_label_ko"],
            q["source_label_en"],
        )
        target_match = check_label(
            pair["target_term"],
            q["target_label_ko"],
            q["target_label_en"],
        )

        evidence_checks.append({
            "qid": list(k),
            "source_match": source_match,
            "target_match": target_match,
            "source_description": (
                q.get("source_description_ko")
                or q.get("source_description_en", "")
            ),
            "target_description": (
                q.get("target_description_ko")
                or q.get("target_description_en", "")
            ),
        })

        if q["audit_status"] == "EXCLUDED":
            reasons.append("QID_RELATION_EXCLUDED")

        if source_match != "EXACT":
            reasons.append("SOURCE_NOT_EXACT_LABEL")
        if target_match != "EXACT":
            reasons.append("TARGET_NOT_EXACT_LABEL")

        qflags = split_flags(q.get("existing_flags"))

        for flag in sorted(qflags):
            if flag in HIGH_FLAGS:
                reasons.append(flag)
            elif flag in REVIEW_FLAGS:
                reasons.append(flag)

        if pair["source_staging_id"] == pair["target_staging_id"]:
            reasons.append("SAME_TERM_ID")

    pair_flags = split_flags(pair.get("flags"))
    reasons.extend(sorted(pair_flags))

    checks = [
        value.strip()
        for value in (pair.get("evidence_check") or "").split("|")
        if value.strip()
    ]

    if not checks or any(value != "MATCHED" for value in checks):
        reasons.append("EVIDENCE_CHECK_REQUIRED")

    reasons = list(dict.fromkeys(reasons))

    if any(x in reasons for x in [
        "NO_EVIDENCE",
        "EVIDENCE_LOOKUP_AMBIGUOUS",
        "QID_RELATION_EXCLUDED",
        "EVIDENCE_CHECK_REQUIRED",
        "SAME_TERM_ID",
        "HUB",
        "HIGH_CONTENT_COUNT",
    ]):
        priority = "HIGH_RISK"
    elif reasons:
        priority = "REVIEW"
    else:
        priority = "LOW_RISK"

    # 영향도는 검토 순서용이며, 승인 근거가 아님.
    potential = int(float(
        pair.get("potential_pairs") or 0
    ))

    results.append({
        **pair,
        "priority": priority,
        "reason_codes": "|".join(reasons),
        "evidence_details": json.dumps(
            evidence_checks, ensure_ascii=False
        ),
        "potential_content_pairs": potential,
        "mapping_review": "PENDING",
        "relation_review": "PENDING",
        "auto_approved": 0,
    })


# 위험 그룹 안에서는 예상 연결 영향이 큰 순서로 검토.
results.sort(
    key=lambda r: (
        {
            "HIGH_RISK": 0,
            "REVIEW": 1,
            "LOW_RISK": 2,
        }[r["priority"]],
        -r["potential_content_pairs"],
    )
)

write_csv(OUT / "01_all_prioritized.csv", results)

for name in ["HIGH_RISK", "REVIEW", "LOW_RISK"]:
    subset = [r for r in results if r["priority"] == name]
    write_csv(
        OUT / f"02_{name.lower()}.csv",
        subset
    )

report = {
    "total_pairs": len(results),
    "priority_counts": dict(Counter(
        r["priority"] for r in results
    )),
    "top_reason_codes": dict(
        Counter(
            code
            for r in results
            for code in split_flags(r["reason_codes"])
        ).most_common(20)
    ),
    "auto_approved": 0,
    "database_modified": False,
    "note": (
        "LOW_RISK means no detected heuristic flags. "
        "It does not mean a semantically verified relation. "
        "Potential content pairs are not new connections."
    ),
}

(OUT / "03_priority_report.json").write_text(
    json.dumps(report, ensure_ascii=False, indent=2),
    encoding="utf-8"
)

print(json.dumps(report, ensure_ascii=False, indent=2))
print("Saved to:", OUT)
