import os
import json
import hashlib
from pathlib import Path
from collections import Counter, defaultdict

ROOT = Path(__file__).resolve().parents[4]

BASE = (
    ROOT / "build_relations/serving/results"
    / "relation_review_full_v1"
)

OUT = BASE / "integration"

POLICY_VERSION = "concept-relation-review-policy-a-v1"

POSITIVE = {"DIRECT", "INDIRECT"}

LABELS = POSITIVE | {
    "IRRELEVANT", "UNCERTAIN"
}

RISKS = {
    "NONE",
    "FALSE_MATCH",
    "POLYSEMY",
    "ENTITY_CONFUSION",
    "BROAD_RELATION",
    "RELATION_MISMATCH",
    "OTHER",
}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def read_json(path):
    return json.loads(
        path.read_text(encoding="utf-8")
    )


def read_jsonl(path):
    with path.open(encoding="utf-8") as f:
        return [
            json.loads(line)
            for line in f
            if line.strip()
        ]


def sha256(path):
    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


def index_rows(rows):
    indexed = {
        r["review_id"]: r
        for r in rows
    }

    require(
        len(indexed) == len(rows),
        "중복 review_id"
    )

    return indexed


def validate_judgments(rows, expected):
    indexed = index_rows(rows)

    require(
        set(indexed) == set(expected),
        "평가 ID 범위 불일치"
    )

    for row in rows:
        require(
            row["label"] in LABELS,
            "잘못된 label"
        )

        require(
            row["risk_type"] in RISKS,
            "잘못된 risk_type"
        )

        require(
            isinstance(row["reason"], str)
            and row["reason"].strip(),
            "판정 근거 누락"
        )

    return indexed


def consensus(gpt, claude):

    if gpt in POSITIVE and claude in POSITIVE:
        return "KEEP"

    if gpt == claude == "IRRELEVANT":
        return "BLOCK_CANDIDATE"

    if gpt == claude == "UNCERTAIN":
        return "HOLD"

    return "DISAGREEMENT"


def atomic_jsonl(path, rows):

    temp = path.with_suffix(".jsonl.tmp")

    with temp.open("w", encoding="utf-8") as f:

        for row in rows:
            f.write(
                json.dumps(
                    row,
                    ensure_ascii=False
                ) + "\n"
            )

        f.flush()
        os.fsync(f.fileno())

    os.replace(temp, path)


# ==================================================
# 1. 원본 계획 검증
# ==================================================

plan = read_json(BASE / "plan.json")
progress = read_json(BASE / "progress.json")

require(
    progress["completed_batches"]
    == plan["batch_count"]
    and progress["pending_relations"] == 0,
    "전체 평가 미완료"
)

for name, field in {
    "relations_snapshot.jsonl": "snapshot_sha256",
    "batch_manifest.jsonl": "batch_manifest_sha256",
    "reused_judgments.jsonl": "reused_judgments_sha256",
    "holdout_manifest.jsonl": "holdout_manifest_sha256",
}.items():

    require(
        sha256(BASE / name) == plan[field],
        f"원본 해시 변경: {name}"
    )

snapshot = index_rows(
    read_jsonl(BASE / "relations_snapshot.jsonl")
)

require(
    len(snapshot) == plan["total_relations"],
    "원본 관계 수 불일치"
)

holdout = index_rows(
    read_jsonl(BASE / "holdout_manifest.jsonl")
)

reused = index_rows(
    read_jsonl(BASE / "reused_judgments.jsonl")
)

require(
    not set(holdout) & set(reused),
    "독립 표본과 재사용 평가 중복"
)

print("원본 입력 검증 통과")


# ==================================================
# 2. 복구 검토 대상
# ==================================================

repairs = {}

for path in sorted(
    (BASE / "risk_repairs").glob("*.json")
):

    data = read_json(path)

    for row in data.get("repairs", []):

        if row.get("review_required"):

            rid = row["original_review_id"]

            require(
                rid in snapshot,
                "복구 원본 ID 오류"
            )

            repairs[rid] = row


# ==================================================
# 3. Luna 평가 및 실행 이력 검증
# ==================================================

luna = {}
execution = {}
usage_status = Counter()
validation_issues = []

manifest = read_jsonl(
    BASE / "batch_manifest.jsonl"
)

require(
    len(manifest) == plan["batch_count"],
    "배치 수 오류"
)

for batch in manifest:

    no = batch["batch_no"]
    filename = f"batch_{no:04d}.json"

    rows = validate_judgments(
        read_json(BASE / "judgments" / filename),
        batch["review_ids"]
    )

    require(
        len(rows) == batch["relation_count"],
        f"배치 관계 수 오류: {filename}"
    )

    require(
        not set(luna) & set(rows),
        "Luna 배치 중복"
    )

    usage = read_json(
        BASE / "usage" / filename
    )

    require(
        usage["prompt_sha256"]
        == plan["prompt_sha256"],
        f"프롬프트 해시 오류: {filename}"
    )

    validated = usage.get("output_validated")

    usage_status[str(validated)] += 1

    if validated is not True:
        validation_issues.append({
            "batch": filename,
            "output_validated": validated,
            "repair_file_exists": (
                BASE / "risk_repairs" / filename
            ).exists(),
        })

    protocol = (
        "STRUCTURED_COMPACT"
        if (
            BASE / "response_schemas" / filename
        ).exists()
        else "COMPACT_ID"
        if (
            BASE / "id_mappings" / filename
        ).exists()
        else "FULL_ID"
    )

    for rid, row in rows.items():

        luna[rid] = row

        execution[rid] = {
            "batch_no": no,
            "input_protocol": protocol,
            "response_id": usage.get("response_id"),
            "output_validated": validated,
        }

require(
    len(luna) == plan["pending_relations"],
    "신규 평가 수 불일치"
)

for rid, row in reused.items():

    require(
        rid not in luna,
        "재사용 평가 중복"
    )

    validate_judgments(
        [row["luna"]], [rid]
    )

    luna[rid] = row["luna"]

    execution[rid] = {
        "batch_no": None,
        "input_protocol": "CALIBRATION_REUSED",
        "response_id": None,
        "output_validated": None,
    }

require(
    set(luna) == set(snapshot),
    "최종 Luna 평가 범위 오류"
)

print("\n=== 실행 결과 검증 상태 ===")
print(dict(usage_status))

for row in validation_issues:
    print(row)

require(
    all(
        row["repair_file_exists"]
        for row in validation_issues
    ),
    "복구 이력이 없는 실행 검증 문제 확인 필요"
)


# ==================================================
# 4. 독립 모델 판정 로드
# ==================================================

models = {
    "gpt": {},
    "claude": {},
}

for i in range(1, 8):

    blind = read_json(
        BASE / "holdout_blind"
        / f"blind_batch_{i:03d}.json"
    )

    expected = [
        r["review_id"]
        for r in blind
    ]

    for row in blind:

        rid = row["review_id"]

        require(
            row["relations"]
            == holdout[rid]["relations"],
            "블라인드 입력 변경"
        )

    for model in models:

        rows = validate_judgments(
            read_json(
                BASE / f"holdout_{model}"
                / f"batch_{i:03d}.json"
            ),
            expected
        )

        require(
            not set(models[model]) & set(rows),
            "독립 평가 배치 중복"
        )

        models[model].update(rows)

for model in models:

    require(
        set(models[model]) == set(holdout),
        f"{model} 평가 범위 오류"
    )


# ==================================================
# 5. 최종 정책 적용
# ==================================================

def resolve_decision(rid):

    gpt = None
    claude = None
    reference = None
    source = "LUNA_FULL_REVIEW"

    if rid in reused:

        row = reused[rid]

        gpt = row["previous_gpt"]
        claude = row["previous_claude"]

        reference = row["previous_consensus"]

        source = "CALIBRATION_CONSENSUS"

    elif rid in holdout:

        gpt = models["gpt"][rid]
        claude = models["claude"][rid]

        reference = consensus(
            gpt["label"],
            claude["label"]
        )

        source = "HOLDOUT_CONSENSUS"

    if rid in repairs:

        decision = "HOLD_REPAIR"

    elif reference is not None:

        decision = {
            "KEEP": "KEEP",
            "BLOCK_CANDIDATE": "BLOCK_CANDIDATE",
            "DISAGREEMENT": "HOLD_DISAGREEMENT",
            "HOLD": "HOLD_UNCERTAIN",
        }[reference]

    else:

        decision = {
            "DIRECT": "KEEP",
            "INDIRECT": "KEEP",
            "IRRELEVANT": "SOFT_EXCLUDE",
            "UNCERTAIN": "HOLD_UNCERTAIN",
        }[luna[rid]["label"]]

    return decision, source, reference, gpt, claude


rows = []

for rid, original in snapshot.items():

    decision, source, reference, gpt, claude = (
        resolve_decision(rid)
    )

    rows.append({
        "review_id": rid,

        "previous_review_id": (
            reused[rid]["previous_review_id"]
            if rid in reused else None
        ),

        "decision_source": (
            "REPAIR"
            if rid in repairs
            else "CONSENSUS_220"
            if rid in reused
            else "CONSENSUS_HOLDOUT"
            if rid in holdout
            else "LUNA"
        ),

        "input_protocol":
            execution[rid]["input_protocol"],

        "batch_no":
            execution[rid]["batch_no"],

        "observed_issue": (
            "KINSHIP_RELATION_MISMATCH"
            if {
                original["label_a"].casefold(),
                original["label_b"].casefold(),
            } == {"sister", "시동생"}
            else None
        ),

        "source_key":
            original["original_source_key"],

        "target_key":
            original["original_target_key"],

        "relation_type":
            original["relation_type"],

        "rule_id":
            original["rule_id"],

        "luna_label":
            luna[rid]["label"],

        "luna_risk_type":
            luna[rid]["risk_type"],

        "luna_reason":
            luna[rid]["reason"],

        "gpt_label":
            gpt["label"] if gpt else None,

        "claude_label":
            claude["label"] if claude else None,

        "consensus":
            reference,

        "review_source":
            source,

        "review_decision":
            decision,

        "semantic_expansion_eligible":
            decision == "KEEP",

        "hard_block":
            False,

        "policy_version":
            POLICY_VERSION,

        "prompt_sha256":
            plan["prompt_sha256"],

        "snapshot_sha256":
            plan["snapshot_sha256"],

        "review_evidence": {
            "luna": luna[rid],
            "gpt": gpt,
            "claude": claude,
            "repair": repairs.get(rid),
            "execution": execution[rid],
        },
    })


# ==================================================
# 6. 최종 결과 검증
# ==================================================

require(
    len(rows) == len(snapshot),
    "최종 적재 수량 오류"
)

pair_keys = {
    (
        r["source_key"],
        r["target_key"],
        r["relation_type"],
    )
    for r in rows
}

require(
    len(pair_keys) == len(rows),
    "원본 관계 키 중복"
)

require(
    all(
        r["source_key"] != r["target_key"]
        for r in rows
    ),
    "자기 참조 관계 발견"
)

# 정규화된 무방향 개념 쌍의 고유성 검증

canonical_pairs = {
    tuple(sorted((
        r["source_key"],
        r["target_key"],
    )))
    for r in rows
}

require(
    len(canonical_pairs) == len(rows),
    "정규화 개념 쌍 중복"
)

require(
    len(reused) == plan["reused_relations"],
    "재사용 평가 수량 오류"
)

require(
    len(holdout) == plan["holdout_total"],
    "Holdout 평가 수량 오류"
)

require(
    all(
        r["semantic_expansion_eligible"]
        == (r["review_decision"] == "KEEP")
        for r in rows
    ),
    "최종 판정과 확장 플래그 불일치"
)

require(
    not any(r["hard_block"] for r in rows),
    "예상하지 않은 영구 차단 발견"
)

# 판정 근거 분포

decision_sources = Counter(
    r["decision_source"]
    for r in rows
)

print("\\n=== 최종 판정 결정 근거 ===")
print(dict(decision_sources))

require(
    sum(decision_sources.values()) == len(rows),
    "판정 근거 수량 불일치"
)

# 기존 Luna 정책 A와 최종 합의 정책 비교

def baseline_policy_a(rid):

    if rid in repairs:
        return "HOLD_REPAIR"

    return {
        "DIRECT": "KEEP",
        "INDIRECT": "KEEP",
        "IRRELEVANT": "SOFT_EXCLUDE",
        "UNCERTAIN": "HOLD_UNCERTAIN",
    }[luna[rid]["label"]]


transitions = defaultdict(Counter)
transitions_by_source = defaultdict(Counter)

changed = 0

for row in rows:

    before = baseline_policy_a(
        row["review_id"]
    )

    after = row["review_decision"]

    transitions[before][after] += 1

    transitions_by_source[
        row["decision_source"]
    ][f"{before} -> {after}"] += 1

    if before != after:
        changed += 1


print("\\n=== 정책 A -> 최종 정책 교차표 ===")

for before, counts in sorted(
    transitions.items()
):
    print(before, dict(counts))

print("전체 판정 변경:", changed)

print("\\n=== 결정 근거별 판정 변경 ===")

for name, counts in sorted(
    transitions_by_source.items()
):
    print(name, dict(counts))


# 독립 평가 합의 결과 검증

holdout_consensus = Counter(
    r["consensus"]
    for r in rows
    if r["review_id"] in holdout
)

require(
    dict(holdout_consensus) == {
        "KEEP": 257,
        "BLOCK_CANDIDATE": 36,
        "DISAGREEMENT": 47,
    },
    "독립 합의 결과 불일치"
)

print("\\nHoldout 합의:", dict(holdout_consensus))

print(
    "이전 REL ID 보존:",
    sum(
        r["previous_review_id"] is not None
        for r in rows
    )
)

print(
    "GPT 판정 보존:",
    sum(r["gpt_label"] is not None for r in rows)
)

print(
    "Claude 판정 보존:",
    sum(r["claude_label"] is not None for r in rows)
)

print(
    "관찰 사항:",
    dict(Counter(
        r["observed_issue"]
        for r in rows
        if r["observed_issue"] is not None
    ))
)

decisions = Counter(
    r["review_decision"]
    for r in rows
)

sources = Counter(
    r["review_source"]
    for r in rows
)

by_rule = defaultdict(Counter)

for row in rows:

    by_rule[row["rule_id"]][
        row["review_decision"]
    ] += 1

print("\n=== 최종 리뷰 출처 ===")
print(dict(sources))

print("\n=== 최종 판정 분포 ===")
print(dict(decisions))

print("\n=== 규칙별 최종 판정 ===")

for rule, counts in sorted(by_rule.items()):
    print(rule, dict(counts))

print("\n=== Holdout 불일치 처리 ===")

disagreement_rows = [
    r for r in rows
    if r["review_source"] == "HOLDOUT_CONSENSUS"
    and r["consensus"] == "DISAGREEMENT"
]

print("전체:", len(disagreement_rows))

print("기존 Luna 라벨:", dict(Counter(
    r["luna_label"]
    for r in disagreement_rows
)))

print("최종 처리:", dict(Counter(
    r["review_decision"]
    for r in disagreement_rows
)))


# ==================================================
# 7. 적재용 파일 저장
# ==================================================

OUT.mkdir(parents=True, exist_ok=True)

output = OUT / "concept_relation_review_v1.jsonl"

atomic_jsonl(output, rows)

print("\n=== 최종 적재 데이터 ===")

print("전체 관계:", len(rows))

print(
    "확장 허용:",
    sum(
        r["semantic_expansion_eligible"]
        for r in rows
    )
)

print(
    "확장 제외/보류:",
    sum(
        not r["semantic_expansion_eligible"]
        for r in rows
    )
)

print("영구 차단:", 0)
print("파일 SHA256:", sha256(output))
print("저장:", output)
print("API 호출 없음")
print("DB 변경 없음")