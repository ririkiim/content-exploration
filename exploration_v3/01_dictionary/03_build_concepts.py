
import csv
import json
from pathlib import Path
from collections import Counter

ROOT = Path(__file__).resolve().parents[1]

SOURCE = (
    ROOT
    / "experiments/keyword_relations/results"
    / "07_provisional_entities/07_entities.csv"
)

TERMS = ROOT / "01_dictionary/output/dict_terms.csv"
OUTPUT = ROOT / "01_dictionary/output/dict_concepts.csv"

EXPECTED_COUNT = 19233

FIELDS = [
    "concept_id",
    "concept_name",
    "concept_type",
    "concept_status",
    "member_count",
    "member_terms",
    "creation_basis",
    "search_role",
    "role_basis",
    "definition",
    "definition_source",
    "source_wikidata_qid",
]

FORM_EXACT = {
    "실화바탕",
    "remake",
    "sequel",
    "시리즈",
    "woman director",
    "흑백",
    "컬러",
    "흑백영화",
    "흑백애니메이션",
    "컬러시대흑백영화",
}

FORM_TOKENS = (
    "3d",
    "4dx",
    "imax",
    "35mm",
    "16mm",
    "시네마스코프",
    "스탠다드",
)

TOPIC_EXCEPTIONS = {
    "흑백사진",
    "다큐멘터리",
    "옴니버스",
    "anthology",
}


def is_form(term):
    t = term.strip().lower()

    if t in TOPIC_EXCEPTIONS:
        return False

    if t in FORM_EXACT:
        return True

    if t.startswith("based on "):
        return True

    if t.endswith("원작"):
        return True

    if any(token in t for token in FORM_TOKENS):
        return True

    return False


def get_role(row, member_terms):
    entity_type = row["entity_type"]

    # 기존 07 분류 최우선
    if entity_type == "METADATA":
        return "FORM", "SOURCE_07"

    if entity_type == "TIME_PERIOD":
        return "SETTING", "SOURCE_07"

    # KEYWORD에서만 규칙 추가 적용
    terms = [row["entity_name"]] + member_terms

    if any(is_form(term) for term in terms):
        return "FORM", "RULE"

    return "TOPIC", "DEFAULT"


with SOURCE.open(encoding="utf-8-sig", newline="") as f:
    rows = list(csv.DictReader(f))

if len(rows) != EXPECTED_COUNT:
    raise ValueError(
        f"예상 개념 {EXPECTED_COUNT}, 실제 {len(rows)}"
    )

ids = [r["entity_uid"] for r in rows]

if len(set(ids)) != len(ids):
    raise ValueError("중복된 entity_uid가 있습니다.")

if any(not uid for uid in ids):
    raise ValueError("비어 있는 entity_uid가 있습니다.")

results = []

for row in rows:
    member_terms = json.loads(row["member_terms"])

    if not isinstance(member_terms, list):
        raise ValueError(
            f"member_terms 형식 오류: {row['entity_uid']}"
        )

    if int(row["member_count"]) != len(member_terms):
        raise ValueError(
            f"member_count 불일치: {row['entity_uid']}"
        )

    search_role, role_basis = get_role(row, member_terms)

    results.append({
        "concept_id": row["entity_uid"],
        "concept_name": row["entity_name"],
        "concept_type": row["entity_type"],
        "concept_status": row["entity_status"],
        "member_count": row["member_count"],
        "member_terms": row["member_terms"],
        "creation_basis": row["creation_basis"],
        "search_role": search_role,
        "role_basis": role_basis,
        "definition": "",
        "definition_source": "",
        "source_wikidata_qid": row["wikidata_qid"],
    })

# 핵심 분류 검증
cross = Counter(
    (
        r["concept_type"],
        r["search_role"],
        r["role_basis"],
    )
    for r in results
)

assert cross[("METADATA", "FORM", "SOURCE_07")] == 91
assert cross[("TIME_PERIOD", "SETTING", "SOURCE_07")] == 59

# Wikidata QID 보존 확인
source_qids = sum(
    bool(r["wikidata_qid"].strip()) for r in rows
)
output_qids = sum(
    bool(r["source_wikidata_qid"].strip())
    for r in results
)

assert source_qids == output_qids

# 상위 300개 단어에서 FORM 분류 확인
with TERMS.open(encoding="utf-8-sig", newline="") as f:
    term_rows = list(csv.DictReader(f))

top300 = sorted(
    term_rows,
    key=lambda r: int(r["content_df"]),
    reverse=True,
)[:300]

role_by_term = {}

for r in results:
    for term in json.loads(r["member_terms"]):
        role_by_term[term] = r["search_role"]

top300_form = [
    (r["term"], r["content_df"], role_by_term.get(r["term"]))
    for r in top300
    if (
        is_form(r["term"])
        or role_by_term.get(r["term"]) == "FORM"
    )
]

# 저장
OUTPUT.parent.mkdir(parents=True, exist_ok=True)

with OUTPUT.open("w", encoding="utf-8-sig", newline="") as f:
    writer = csv.DictWriter(f, fieldnames=FIELDS)
    writer.writeheader()
    writer.writerows(results)

print("=== STEP 03 개념표 생성 완료 ===")
print("전체 개념:", len(results))

print("\n[유형 × 역할 × 근거]")
for key, count in sorted(cross.items()):
    print(*key, count, sep=" | ")

print("\n[역할별 개수]")
print(dict(Counter(r["search_role"] for r in results)))

print("\n[Wikidata QID 보존]")
print("원본 QID 보유 개념:", source_qids)
print("출력 QID 보유 개념:", output_qids)

print("\n[작품 수 상위 300개 중 FORM 분류 대상]")
for term, df, role in top300_form:
    print(f"{term} | 작품 수 {df} | {role}")

print("\n저장 위치:", OUTPUT)
