
import csv
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "output"

INPUT = OUT / "05b_sense_review.csv"
OUTPUT = OUT / "05c_reviewed_senses.csv"
POLICY = OUT / "05c_term_policy.csv"

SPLIT = {
    "부자": {
        "S1": "재산이 많은 사람",
        "S2": "아버지와 아들",
    },
    "파리": {
        "S1": "프랑스의 수도 파리",
        "S2": "곤충 파리",
    },
}

KEEP = {
    "art", "brother", "chaebol", "간통",
    "독재", "미션", "보물", "성형외과",
    "웹드라마", "머리", "닭", "hero",
}

with INPUT.open(encoding="utf-8-sig", newline="") as f:
    reader = csv.DictReader(f)
    rows = list(reader)
    fields = list(reader.fieldnames)

terms = {r["term"] for r in rows}

expected = set(SPLIT) | KEEP

if terms != expected:
    raise ValueError(
        f"검토 대상 불일치\n"
        f"누락: {expected - terms}\n"
        f"추가: {terms - expected}"
    )

for term, senses in SPLIT.items():
    actual = {
        r["sense_id"] for r in rows
        if r["term"] == term
    }
    if actual != set(senses):
        raise ValueError(
            f"{term}: 의미 ID가 예상과 다름: {actual}"
        )

for row in rows:
    term = row["term"]
    sid = row["sense_id"]

    if term in SPLIT:
        row["review_decision"] = "SPLIT"
        row["review_note"] = SPLIT[term][sid]
    else:
        row["review_decision"] = "KEEP"
        row["review_note"] = (
            "탐색 목적상 기존의 넓은 개념 유지"
        )

with OUTPUT.open(
    "w", encoding="utf-8-sig", newline=""
) as f:
    writer = csv.DictWriter(f, fieldnames=fields)
    writer.writeheader()
    writer.writerows(rows)

policy_rows = [
    {
        "term": term,
        "decision": "SPLIT" if term in SPLIT else "KEEP",
        "review_basis": "MANUAL_POLICY_05C",
    }
    for term in sorted(expected)
]

with POLICY.open(
    "w", encoding="utf-8-sig", newline=""
) as f:
    writer = csv.DictWriter(
        f,
        fieldnames=[
            "term", "decision", "review_basis"
        ],
    )
    writer.writeheader()
    writer.writerows(policy_rows)

print("=== STEP 05-C 완료 ===")
print("검토 단어:", len(expected))
print("분리:", len(SPLIT))
print("유지:", len(KEEP))
print("의미 후보 기록:", len(rows))
print("결정 파일:", POLICY)
print("상세 검토표:", OUTPUT)
print("기존 사전 수정: 없음")
