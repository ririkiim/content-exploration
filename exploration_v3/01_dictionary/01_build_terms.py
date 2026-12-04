
import csv
from pathlib import Path
from collections import Counter

ROOT = Path(__file__).resolve().parents[1]

SOURCE = (
    ROOT
    / "experiments/keyword_relations/results"
    / "07_provisional_entities/07_terms.csv"
)

OUTPUT = (
    ROOT
    / "01_dictionary/output/dict_terms.csv"
)

OUTPUT.parent.mkdir(parents=True, exist_ok=True)

fields = [
    "term_id",
    "source_term_id",
    "term",
    "normalized_term",
    "content_df",
    "term_status",
    "entity_type_candidate",
    "risk_flags",
    "qid_candidate_count",
    "has_provisional_entity",
    "polysemy_flag",
]

with SOURCE.open(encoding="utf-8-sig", newline="") as f:
    rows = list(csv.DictReader(f))

if len(rows) != 19442:
    raise ValueError(
        f"예상 키워드 수 19442, 실제 {len(rows)}"
    )

ids = [row["term_uid"] for row in rows]

if len(set(ids)) != len(ids):
    raise ValueError("중복된 term_uid가 있습니다.")

# 단어 표현 중복 검사 (추가)
terms = [row["term"] for row in rows]

if len(set(terms)) != len(terms):
    raise ValueError("중복된 단어 표현이 있습니다.")

if any(not row["term_uid"] or not row["term"] for row in rows):
    raise ValueError("단어 ID 또는 표현이 비어 있습니다.")

with OUTPUT.open("w", encoding="utf-8-sig", newline="") as f:
    writer = csv.DictWriter(f, fieldnames=fields)
    writer.writeheader()

    for row in rows:
        writer.writerow({
            "term_id": row["term_uid"],
            "source_term_id": row["source_term_id"],
            "term": row["term"],
            "normalized_term": row["term"],
            "content_df": row["content_df"],
            "term_status": row["term_status"],
            "entity_type_candidate": row["entity_type_candidate"],
            "risk_flags": row["risk_flags"],
            "qid_candidate_count": row["qid_candidate_count"],
            "has_provisional_entity": row["has_provisional_entity"],
            "polysemy_flag": "",
        })

print("=== 단어표 생성 완료 ===")
print("전체 단어:", len(rows))
print("상태별 개수:", dict(Counter(r["term_status"] for r in rows)))
print("개념 미연결 단어:", sum(
    r["has_provisional_entity"] == "0" for r in rows
))
print("저장 위치:", OUTPUT)
