import csv
import io
import json
import sys
import subprocess
import unicodedata

from pathlib import Path
from collections import Counter, defaultdict

BASE = Path(sys.argv[1])

def norm(value):
    return " ".join(
        unicodedata.normalize(
            "NFKC", value or ""
        ).casefold().split()
    )

def read_jsonl(path):
    with path.open(encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]

def write_jsonl(path, rows):
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(
                row, ensure_ascii=False
            ) + "\n")

def query(sql):
    return list(csv.DictReader(io.StringIO(
        subprocess.check_output(
            [
                "docker", "exec", "-i",
                "-e",
                "PGOPTIONS=-c max_parallel_workers_per_gather=0",
                "content-exploration-pgdatabase-1",
                "psql", "-U", "root",
                "-d", "content_exploration",
                "-X", "-q",
                "-v", "ON_ERROR_STOP=1",
                "-c", sql
            ],
            text=True
        )
    )))

rows = read_jsonl(
    BASE / "identity_review_candidates.jsonl"
)

# 1. Jina 유사도 및 상호 이웃 근거

jina = defaultdict(list)

for r in query("""
COPY (
    SELECT
        concept_a,
        concept_b,
        GREATEST(
            similarity_a_to_b,
            similarity_b_to_a
        ) AS similarity,
        is_mutual_neighbor
    FROM dictionary_v2.pair_evidence_jina
) TO STDOUT WITH CSV HEADER
"""):
    key = tuple(sorted((
        r["concept_a"], r["concept_b"]
    )))

    jina[key].append(r)

# 2. Luna 기존 DIRECT 판정 확보

direct_pairs = set()

for r in query("""
COPY (
    SELECT
        regexp_replace(source_key, '^concept:', '')
            AS concept_a,
        regexp_replace(target_key, '^concept:', '')
            AS concept_b
    FROM serving_v2.concept_relation_review_v1
    WHERE review_decision = 'KEEP'
      AND semantic_expansion_eligible IS TRUE
      AND luna_label = 'DIRECT'
) TO STDOUT WITH CSV HEADER
"""):
    direct_pairs.add(tuple(sorted((
        r["concept_a"], r["concept_b"]
    ))))

# 3. QID 정확 일치 검사
# 검색 결과에 포함된 것만으로는 인정하지 않음

def exact_match(evidence, label):
    label = norm(label)

    return any(
        1 <= e.get("rank", 999) <= 3
        and (
            norm(e.get("label")) == label
            or norm(
                (e.get("match") or {}).get("text")
            ) == label
        )
        for e in evidence
    )

selected = []
stats = Counter()

for r in rows:

    key = tuple(sorted((
        r["concept_a"], r["concept_b"]
    )))

    j = jina.get(key, [])

    similarity = max(
        (
            float(e["similarity"])
            for e in j
            if e["similarity"]
        ),
        default=0.0
    )

    mutual_jina = any(
        e["is_mutual_neighbor"] == "t"
        for e in j
    )

    direct = key in direct_pairs

    reviewed_keep = (
        "KEEP" in r["previous_review_decisions"]
    )

    mutual_cross = any(
        e.get("evidence_type") == "CROSS_OCCURRENCE"
        and e.get("evidence_status") == "MUTUAL_BEST"
        for e in r["evidence"]
    )

    exact_qids = []

    for e in r["evidence"]:

        if e["evidence_type"] != "SHARED_QID_CANDIDATE":
            continue

        if (
            exact_match(
                e["concept_a_evidence"],
                r["label_a"]
            )
            and exact_match(
                e["concept_b_evidence"],
                r["label_b"]
            )
        ):
            exact_qids.append(e["qid"])

    strong_jina = (
        similarity >= 0.90
        and mutual_jina
    )

    # 이 임계값은 후보 선별용이며 병합 기준이 아님

    if exact_qids and (strong_jina or direct):
        tier = "A"

    elif exact_qids or (strong_jina and direct):
        tier = "B"

    elif direct or (
        strong_jina and (reviewed_keep or mutual_cross)
    ):
        tier = "C"

    else:
        tier = "DEFER"

    stats[(r["review_lane"], tier)] += 1

    if tier == "DEFER":
        continue

    selected.append({
        **r,
        "identity_evidence_tier": tier,
        "jina_similarity": similarity,
        "jina_mutual_neighbor": mutual_jina,
        "luna_direct": direct,
        "mutual_cross": mutual_cross,
        "exact_shared_qids": sorted(set(exact_qids)),
    })

# 4. 근거 수준을 먼저 고려하고
# 같은 수준에서는 merge_gain 순으로 정렬

selected.sort(
    key=lambda r: (
        r["identity_evidence_tier"],
        -r["merge_gain_upper_bound"],
        r["concept_a"],
        r["concept_b"]
    )
)

topic = [
    r for r in selected
    if r["review_lane"] == "TOPIC_IDENTITY"
]

special = [
    r for r in selected
    if r["review_lane"] != "TOPIC_IDENTITY"
]

# 첫 100건은 기준 검증용.
# 위험 및 역할 충돌 후보는 별도 보존.

write_jsonl(
    BASE / "identity_topic_shortlist.jsonl",
    topic
)

write_jsonl(
    BASE / "identity_special_shortlist.jsonl",
    special
)

write_jsonl(
    BASE / "identity_pilot_100.jsonl",
    topic[:100]
)

print("=== 전체 후보 ===")
print(len(rows))

print("\n=== 근거 및 검토 유형별 분포 ===")

for (lane, tier), count in sorted(stats.items()):
    print(lane, tier, count)

print("\n=== 선별 결과 ===")
print("TOPIC:", len(topic))
print("SPECIAL:", len(special))
print("PILOT:", len(topic[:100]))

print("\n=== TOPIC 동일성 검토 상위 50개 ===")

for r in topic[:50]:
    print(
        r["identity_evidence_tier"],
        r["label_a"], "<->", r["label_b"],
        "| gain:", r["merge_gain_upper_bound"],
        "| jina:", round(r["jina_similarity"], 4),
        "| direct:", r["luna_direct"],
        "| qids:", ",".join(r["exact_shared_qids"])
    )

print("\n=== 저장 완료 ===")
print(BASE)

