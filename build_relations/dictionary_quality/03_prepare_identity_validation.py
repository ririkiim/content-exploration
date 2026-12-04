import json
import sys
import random
import hashlib

from pathlib import Path
from collections import Counter, defaultdict

BASE = Path(sys.argv[1])
OUT = BASE / "identity_validation_v1"
OUT.mkdir(parents=True, exist_ok=True)

def read(name):
    with (BASE / name).open(encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]

def write(name, rows):
    with (OUT / name).open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(
                row, ensure_ascii=False
            ) + "\n")

topic = read("identity_topic_shortlist.jsonl")
special = read("identity_special_shortlist.jsonl")
policy = read("concept_policy_preview.jsonl")

all_rows = topic + special

# 1. 신뢰도 높은 경쟁 후보 그래프
# A 전체 및 B 중 정확 일치 공유 QID가 있는 후보

adj = defaultdict(set)

for r in all_rows:
    tier = r["identity_evidence_tier"]

    if tier == "A" or (
        tier == "B" and r["exact_shared_qids"]
    ):
        a = r["concept_a"]
        b = r["concept_b"]

        adj[a].add(b)
        adj[b].add(a)

# 2. 연결 요소 생성

component_by_id = {}
visited = set()

for start in sorted(adj):

    if start in visited:
        continue

    stack = [start]
    members = set()

    while stack:
        node = stack.pop()

        if node in members:
            continue

        members.add(node)
        stack.extend(adj[node] - members)

    visited.update(members)
    members = sorted(members)

    for cid in members:
        component_by_id[cid] = members

# 3. 역할 및 다의어 위험

risk_actions = {
    "CONTEXT_REVIEW",
    "PLACE_REVIEW",
    "NOISE_REVIEW",
    "PROPOSE_ROLE_CHANGE",
}

risk_ids = {
    r["concept_id"]
    for r in policy
    if r["action"] in risk_actions
}

conflict_ids = {
    r[k]
    for r in special
    if r["review_lane"] == "PREVIOUS_REVIEW_CONFLICT"
    for k in ("concept_a", "concept_b")
}

ambiguous_labels = {
    "youth", "청년", "청소년",
    "investigation", "탐구",
    "검사", "prosecutor",
    "space", "우주",
    "배우", "actor", "actress",
    "doctor", "박사",
    "이별", "break-up",
    "police", "경찰",
    "go", "바둑",
    "복수", "revenge",
    "tragedy", "비극",
    "suspense", "서스펜스",
    "medical", "의학",
}

safe = []
review = []
stats = Counter()

# 4. A등급 안전군 분리

for r in topic:

    if r["identity_evidence_tier"] != "A":
        continue

    a = r["concept_a"]
    b = r["concept_b"]

    members = component_by_id.get(a, [a, b])
    reasons = []

    if r["jina_similarity"] < 0.80:
        reasons.append("LOW_OR_MISSING_JINA")

    if len(members) > 2:
        reasons.append("MULTI_CONCEPT_COMPONENT")

    if len(r["exact_shared_qids"]) != 1:
        reasons.append("QID_AMBIGUITY")

    if {a, b} & risk_ids:
        reasons.append("ROLE_OR_CONTEXT_RISK")

    if {a, b} & conflict_ids:
        reasons.append("COMPETING_REVIEW_CONFLICT")

    if {
        r["label_a"].casefold(),
        r["label_b"].casefold()
    } & ambiguous_labels:
        reasons.append("KNOWN_AMBIGUITY")

    row = {
        **r,
        "component_members": members,
        "validation_risks": reasons,
        "decision": "PENDING",
    }

    if reasons:
        review.append(row)
        stats.update(reasons)
    else:
        safe.append(row)

safe.sort(key=lambda r: (
    -r["merge_gain_upper_bound"],
    r["concept_a"],
    r["concept_b"],
))

review.sort(key=lambda r: (
    -r["merge_gain_upper_bound"],
    r["concept_a"],
    r["concept_b"],
))

# 5. 안전군에서 재현 가능한 무작위 표본 추출

rng = random.Random(20261202)

pilot = rng.sample(
    safe,
    min(100, len(safe))
)

blind = []
answer_key = []

for i, r in enumerate(pilot, 1):

    review_id = f"IDENTITY-{i:04d}"

    blind.append({
        "review_id": review_id,
        "label_a": r["label_a"],
        "label_b": r["label_b"],
    })

    answer_key.append({
        "review_id": review_id,
        **r
    })

write("a_auto_candidate_pool.jsonl", safe)
write("a_risk_review_pool.jsonl", review)
write("identity_blind_pilot.jsonl", blind)
write("identity_blind_pilot_key.jsonl", answer_key)

# 6. 역할 변경 승인 예정 목록
# DB에는 아직 적용하지 않음

role_changes = [
    r for r in policy
    if r["action"] == "PROPOSE_ROLE_CHANGE"
]

write("role_change_plan.jsonl", role_changes)

manifest = {
    "policy_version": "identity-validation-v1",
    "random_seed": 20261202,
    "a_total": len(safe) + len(review),
    "a_auto_candidates": len(safe),
    "a_risk_review": len(review),
    "blind_sample_count": len(blind),
    "role_changes": len(role_changes),
    "risk_counts": dict(stats),
    "database_modified": False,
    "identity_applied": False,
    "input_sha256": {
        name: hashlib.sha256(
            (BASE / name).read_bytes()
        ).hexdigest()
        for name in [
            "identity_topic_shortlist.jsonl",
            "identity_special_shortlist.jsonl",
            "concept_policy_preview.jsonl",
        ]
    },
}

(OUT / "manifest.json").write_text(
    json.dumps(
        manifest,
        ensure_ascii=False,
        indent=2
    ),
    encoding="utf-8"
)

print("=== A등급 검증 대상 ===")
print("전체:", len(safe) + len(review))
print("자동 적용 검토군:", len(safe))
print("위험 검토군:", len(review))

print("\n=== 위험 사유 (중복 포함) ===")
for reason, count in stats.most_common():
    print(reason, count)

print("\n=== 자동 적용 검토군 상위 20개 ===")
for r in safe[:20]:
    print(
        r["label_a"], "<->", r["label_b"],
        "| gain:", r["merge_gain_upper_bound"]
    )

print("\n=== 위험군 상위 20개 ===")
for r in review[:20]:
    print(
        r["label_a"], "<->", r["label_b"],
        "|", r["validation_risks"]
    )

print("\n=== 검토 입력 생성 완료 ===")
print("블라인드 표본:", len(blind))
print("역할 변경 예정:", len(role_changes))
print("저장:", OUT)
