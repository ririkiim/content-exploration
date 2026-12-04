
import csv
import json
import hashlib
from pathlib import Path
from collections import Counter, defaultdict

# 파일 위치:
# exploration_v3/01_dictionary/scripts/04_build_content_term.py

ROOT = Path(__file__).resolve().parents[1]

SOURCE = ROOT / "content_keyword_export.csv"
TERMS = ROOT / "01_dictionary/output/dict_terms.csv"
OUTPUT = ROOT / "01_dictionary/output/dict_content_term.csv"
REPORT = ROOT / "01_dictionary/output/04_content_term_report.json"

EXPECTED_ROWS = 125152


def normalize(value):
    # 기존 07의 normalize_match와 동일한 방식
    return " ".join(str(value or "").split())

def make_content_term_id(row):
    # 원본 기록을 기준으로 재실행해도 동일한 ID 생성
    signature = "\x1f".join([
        row["source_name"].strip(),
        row["keyword_id"].strip(),
        row["content_id"].strip(),
        normalize(row["keyword_normalized"]),
    ])

    digest = hashlib.sha256(
        signature.encode("utf-8")
    ).hexdigest()[:20]

    return f"CT_{digest}"

def read_csv(path, required):
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)

        missing = required - set(reader.fieldnames or [])
        if missing:
            raise ValueError(
                f"{path.name}: 누락 컬럼 {sorted(missing)}"
            )

        return list(reader), reader.fieldnames


# --------------------------------------------------
# 1. 단어 사전 조회
# --------------------------------------------------

term_rows, _ = read_csv(
    TERMS,
    {"term_id", "term", "content_df"}
)

term_lookup = {}

for row in term_rows:
    key = normalize(row["normalized_term"] or row["term"])

    if not key:
        raise ValueError("빈 단어가 있습니다.")

    if key in term_lookup:
        raise ValueError(
            f"단어 정규화 키 중복: {key!r}"
        )

    term_lookup[key] = row


# --------------------------------------------------
# 2. 원본 작품-키워드 데이터 읽기
# --------------------------------------------------

raw_rows, raw_fields = read_csv(
    SOURCE,
    {
        "content_id",
        "keyword_id",
        "keyword_name",
        "keyword_normalized",
        "source_name",
    }
)

if len(raw_rows) != EXPECTED_ROWS:
    raise ValueError(
        f"원본 행 수 변경: 예상 {EXPECTED_ROWS}, "
        f"실제 {len(raw_rows)}"
    )


# --------------------------------------------------
# 3. 원본 행을 보존하며 term_id 연결
# --------------------------------------------------

results = []
unmapped = []
status_counts = Counter()

# 작품-단어 조합별 중복 검사
pair_counts = Counter()
pair_sources = defaultdict(set)

# 출처까지 포함한 중복 검사
source_pair_counts = Counter()

# 단어별 고유 작품 집합
term_contents = defaultdict(set)

for line_number, row in enumerate(raw_rows, start=2):
    content_id = row["content_id"].strip()
    source_name = row["source_name"].strip()

    keyword = normalize(row["keyword_normalized"])

    # 정규화 컬럼이 비었을 때만 원본 이름 사용
    if not keyword:
        keyword = normalize(row["keyword_name"])

    term = term_lookup.get(keyword)

    if term is None:
        term_id = ""
        mapping_status = "UNMAPPED"
        unmapped.append({
            "line": line_number,
            "keyword": keyword,
            "content_id": content_id,
            "source_name": source_name,
        })
    else:
        term_id = term["term_id"]
        mapping_status = "MAPPED"

    if not content_id:
        mapping_status = "MISSING_CONTENT_ID"

    status_counts[mapping_status] += 1

    # 원본 컬럼을 전부 보존
    output_row = {
        "content_term_id": make_content_term_id(row),
        "source_row_number": line_number,
        "content_id": content_id,
        "term_id": term_id,
        "source_name": source_name,
        "mapping_status": mapping_status,
    }

    for field in raw_fields:
        output_row[f"raw_{field}"] = row[field]

    results.append(output_row)

    if term_id and content_id:
        pair = (content_id, term_id)
        source_pair = (source_name, content_id, term_id)

        pair_counts[pair] += 1
        pair_sources[pair].add(source_name)
        source_pair_counts[source_pair] += 1

        term_contents[term_id].add(content_id)


# --------------------------------------------------
# 4. 중복 원인 분석
# --------------------------------------------------

duplicate_rows = sum(
    count - 1
    for count in pair_counts.values()
    if count > 1
)

same_source_duplicates = sum(
    count - 1
    for count in source_pair_counts.values()
    if count > 1
)

cross_source_pairs = {
    pair: sorted(sources)
    for pair, sources in pair_sources.items()
    if len(sources) > 1
}

duplicate_examples = []

for (content_id, term_id), count in pair_counts.most_common():
    if count <= 1:
        break

    duplicate_examples.append({
        "content_id": content_id,
        "term_id": term_id,
        "rows": count,
        "sources": sorted(pair_sources[(content_id, term_id)]),
    })

    if len(duplicate_examples) >= 20:
        break


# --------------------------------------------------
# 5. 기존 content_df와 실제 고유 작품 수 비교
# --------------------------------------------------

df_mismatches = []
old_df_sum = 0
new_df_sum = 0

for row in term_rows:
    term_id = row["term_id"]

    old_df = int(row["content_df"])
    new_df = len(term_contents[term_id])

    old_df_sum += old_df
    new_df_sum += new_df

    if old_df != new_df:
        df_mismatches.append({
            "term": row["term"],
            "term_id": term_id,
            "old_df": old_df,
            "new_df": new_df,
            "difference": new_df - old_df,
        })

# --------------------------------------------------
# 5-1. content_term_id 고유성 검증
# --------------------------------------------------

content_term_ids = [
    row["content_term_id"]
    for row in results
]

unique_content_term_ids = set(content_term_ids)

if len(unique_content_term_ids) != len(results):
    raise ValueError(
        "content_term_id 중복 발견: "
        f"전체 {len(results)}, "
        f"고유 {len(unique_content_term_ids)}"
    )

print("\n[content_term_id 검증]")
print("전체 ID:", len(content_term_ids))
print("고유 ID:", len(unique_content_term_ids))
print("중복 ID:", len(results) - len(unique_content_term_ids))


# --------------------------------------------------
# 6. 결과 저장
# --------------------------------------------------

OUTPUT.parent.mkdir(parents=True, exist_ok=True)

output_fields = [
    "content_term_id",
    "source_row_number",
    "content_id",
    "term_id",
    "source_name",
    "mapping_status",
] + [f"raw_{field}" for field in raw_fields]

with OUTPUT.open(
    "w", encoding="utf-8-sig", newline=""
) as f:
    writer = csv.DictWriter(
        f, fieldnames=output_fields
    )
    writer.writeheader()
    writer.writerows(results)

if len(results) != len(raw_rows):
    raise RuntimeError("원본 행 보존 실패")

report = {
    "raw_rows": len(raw_rows),
    "output_rows": len(results),
    "mapping_status_counts": dict(status_counts),
    "unique_content_term_pairs": len(pair_counts),
    "duplicate_content_term_rows": duplicate_rows,
    "duplicate_same_source_rows": same_source_duplicates,
    "cross_source_content_term_pairs": len(cross_source_pairs),
    "old_content_df_sum": old_df_sum,
    "new_content_df_sum": new_df_sum,
    "df_difference": new_df_sum - old_df_sum,
    "df_mismatch_terms": len(df_mismatches),
    "df_mismatch_examples": df_mismatches[:20],
    "duplicate_examples": duplicate_examples,
    "unmapped_examples": unmapped[:20],
}

REPORT.write_text(
    json.dumps(report, ensure_ascii=False, indent=2),
    encoding="utf-8",
)

print("=== STEP 04 작품-단어 연결표 생성 완료 ===")

print("\n[행 수]")
print("원본:", len(raw_rows))
print("출력:", len(results))

print("\n[단어 ID 매핑]")
print(dict(status_counts))

print("\n[중복 분석]")
print("고유 작품-단어 쌍:", len(pair_counts))
print("중복 행 수:", duplicate_rows)
print("동일 출처 내 중복 행 수:", same_source_duplicates)
print("여러 출처에 존재하는 작품-단어 쌍:", len(cross_source_pairs))

print("\n[기존 content_df 비교]")
print("기존 작품 수 합계:", old_df_sum)
print("새 작품 수 합계:", new_df_sum)
print("차이:", new_df_sum - old_df_sum)
print("작품 수가 달라진 단어 수:", len(df_mismatches))

print("\n[중복 예시]")
for item in duplicate_examples[:10]:
    print(item)

print("\n[작품 수 불일치 예시]")
for item in df_mismatches[:10]:
    print(item)

print("\n[매핑 실패 예시]")
for item in unmapped[:10]:
    print(item)

print("\n저장 위치:", OUTPUT)
print("검증 보고서:", REPORT)
