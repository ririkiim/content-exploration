import csv
import io
import sys
import json
import hashlib
import subprocess

from pathlib import Path
from itertools import combinations

P = Path(sys.argv[1])

def read(name):
    return [
        json.loads(x)
        for x in (P / name).read_text().splitlines()
        if x.strip()
    ]

def load(name):
    return json.loads((P / name).read_text())

def write(name, rows):
    with (P / name).open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

PSQL = [
    "docker", "exec", "-i",
    "-e", "PGOPTIONS=-c max_parallel_workers_per_gather=0",
    "content-exploration-pgdatabase-1",
    "psql", "-U", "root",
    "-d", "content_exploration",
    "-X", "-q", "-v", "ON_ERROR_STOP=1",
    "-P", "pager=off"
]

def query(sql):
    return list(csv.DictReader(io.StringIO(
        subprocess.check_output(
            PSQL + ["-c", sql],
            text=True
        )
    )))

def literal(value):
    return "'" + json.dumps(
        value, ensure_ascii=False, sort_keys=True
    ).replace("'", "''") + "'::jsonb"

# 1. 현재 DB 개념 확인

catalogue = {
    r["concept_id"]: r
    for r in query("""
COPY (
    SELECT c.concept_id, c.concept_label, r.search_role
    FROM dictionary_v2.concept c
    LEFT JOIN dictionary_v2.v_concept_role_catalogue_v1 r
        USING (concept_id)
) TO STDOUT WITH CSV HEADER
""")
}

usage = {
    r["concept_id"]: int(r["total_df"])
    for r in read("../concept_policy_preview.jsonl")
}

approved = read("identity_all_approved.jsonl")
held = read("identity_all_held.jsonl")
role_plan = read("role_change_plan.jsonl")

group_inputs = {
    r["review_id"]: r
    for r in read("identity_group_blind_20.jsonl")
}

group_reviews = load(
    "identity_group_blind_20_review.json"
)

assert len(approved) + len(held) == 439
assert len(group_reviews) == 20
assert len({r["review_id"] for r in group_reviews}) == 20
assert {r["review_id"] for r in group_reviews} == set(group_inputs)

# 2. 기존 제외 및 보류 관계 확인

conflicts = {
    tuple(sorted((r["a"], r["b"])))
    for r in query("""
COPY (
    SELECT
        regexp_replace(source_key, '^concept:', '') AS a,
        regexp_replace(target_key, '^concept:', '') AS b
    FROM serving_v2.concept_relation_review_v1
    WHERE review_decision <> 'KEEP'
) TO STDOUT WITH CSV HEADER
""")
}

# 3. 완화된 통합 정책

policy = json.loads(
    Path(__file__).with_name(
        "identity_exploration_policy_v1.json"
    ).read_text()
)

blocked_labels = {
    x.casefold() for x in policy["hold_labels"]
}

blocked_pairs = {
    frozenset(x.casefold() for x in pair)
    for pair in policy["hold_pairs"]
}

explicit_allowed = {
    frozenset(x.casefold() for x in pair)
    for pair in policy["explicit_allowed_pairs"]
}

era_codes = {}

for r in query("""
COPY (
    SELECT DISTINCT concept_id, era_code
    FROM dictionary_v2.concept_era_v1
    WHERE era_code IS NOT NULL
) TO STDOUT WITH CSV HEADER
"""):
    era_codes.setdefault(
        r["concept_id"], set()
    ).add(r["era_code"])

relaxed = []

for r in held:
    pair = frozenset(
        r[k].casefold()
        for k in ("label_a", "label_b")
    )

    if (
        r["decision"] in policy["additional_allowed_decisions"]
        or pair in explicit_allowed
    ) and not (
        pair & blocked_labels or pair in blocked_pairs
    ):
        relaxed.append(r)

print("기존 승인:", len(approved))
print("완화 기준 추가 후보:", len(relaxed))

# 기존 승인 쌍

proposals = []

for r in approved:
    proposals.append({
        "members": [r["concept_a"], r["concept_b"]],
        "source": r["review_id"],
        "basis": "STRICT_EQUIVALENT"
    })

for r in relaxed:
    proposals.append({
        "members": [r["concept_a"], r["concept_b"]],
        "source": r["review_id"],
        "basis": "EXPLORATION_EQUIVALENT"
    })

# 4. 완화된 콘텐츠 탐색 기준
# 기존 묶음 안에서만 적용

overrides = [
    {"청소년", "청소년기", "adolescence"},
    {"대학", "대학교", "university"},
    {"살인", "살해", "murder", "homicide"},
    {"배우", "탤런트", "actor", "actress"},
    {"의사", "doctor", "physician"},
    {"납치", "유괴", "kidnapping", "abduction"},
    {"시골", "농촌", "countryside", "rural area"},
    {"우주", "space", "outer space"},
    {"탐정", "사립탐정", "detective",
     "private detective", "private investigator"},
]

audit = []

for r in group_reviews:
    rid = r["review_id"]
    original = group_inputs[rid]["concepts"]

    labels = {
        x["label"]: x["concept_id"]
        for x in original
    }

    reviewed_labels = [
        label
        for s in r["merge_sets"]
        for label in s["labels"]
    ] + [
        x["label"] for x in r["unmerged"]
    ]

    # 원본 입력과 평가 결과 대조
    if (
        len(labels) != len(original)
        or sorted(reviewed_labels) != sorted(labels)
    ):
        audit.append({
            "source": rid,
            "status": "HOLD_INPUT_MISMATCH"
        })
        continue

    sets = [
        set(s["labels"])
        for s in r["merge_sets"]
    ]

    for override in overrides:
        if override.issubset(labels):
            sets = [
                s - override
                for s in sets
            ]
            sets.append(override)

    for s in sets:
        s = {
            label for label in s
            if label.casefold() not in blocked_labels
        }

        if len(s) >= 2:
            proposals.append({
                "members": sorted(labels[x] for x in s),
                "source": rid,
                "basis": "EXPLORATION_EQUIVALENCE"
            })

# 5. 대표 개념 결정

mapping = []
accepted_groups = []
used = set()

for group in proposals:
    members = sorted(set(group["members"]))
    reason = None

    if len(members) < 2:
        reason = "INVALID_GROUP"

    elif any(cid not in catalogue for cid in members):
        reason = "UNKNOWN_CONCEPT_ID"

    elif any(
        catalogue[cid]["search_role"] != "TOPIC"
        for cid in members
    ):
        reason = "ROLE_CONFLICT"

    elif any(
        tuple(sorted(pair)) in conflicts
        for pair in combinations(members, 2)
    ):
        reason = "PREVIOUS_REVIEW_CONFLICT"

    elif any(
        catalogue[cid]["concept_label"].casefold()
        in blocked_labels
        for cid in members
    ):
        reason = "EXPLORATION_POLICY_EXCEPTION"

    elif any(
        frozenset(
            catalogue[cid]["concept_label"].casefold()
            for cid in pair
        ) in blocked_pairs
        for pair in combinations(members, 2)
    ):
        reason = "EXPLORATION_PAIR_EXCEPTION"

    elif any(
        era_codes.get(a)
        and era_codes.get(b)
        and era_codes[a] != era_codes[b]
        for a, b in combinations(members, 2)
    ):
        reason = "ERA_CODE_CONFLICT"

    elif used.intersection(members):
        reason = "OVERLAPPING_GROUP"

    if reason:
        audit.append({
            **group,
            "status": "HOLD",
            "reason": reason
        })
        continue

    # 한국어 우선, 사용량 높은 개념 우선
    canonical = min(
        members,
        key=lambda cid: (
            not any(
                "가" <= ch <= "힣"
                for ch in catalogue[cid]["concept_label"]
            ),
            -usage.get(cid, 0),
            cid
        )
    )

    label = catalogue[canonical]["concept_label"]

    accepted_groups.append({
        **group,
        "canonical_concept_id": canonical,
        "display_label": label
    })

    for cid in members:
        mapping.append({
            "concept_id": cid,
            "canonical_concept_id": canonical,
            "display_label": label,
            "basis": group["basis"],
            "source": group["source"]
        })

    used.update(members)

# 6. 장르 역할 변경 계획

roles = []

for r in role_plan:
    cid = r["concept_id"]

    assert cid in catalogue

    if catalogue[cid]["search_role"] != r["old_role"]:
        raise RuntimeError(
            f"역할 스냅샷 변경: {cid}"
        )

    assert cid not in used

    roles.append({
        "concept_id": cid,
        "old_role": r["old_role"],
        "new_role": r["proposed_role"],
        "reason": "GENRE_LABEL"
    })

# 7. 버전 및 판정 기록

payload = {
    "policy_version": "identity-exploration-v1",
    "identity_mapping": mapping,
    "accepted_groups": accepted_groups,
    "original_held_pairs": held,
    "original_approved_pairs": approved,
    "relaxed_candidates": relaxed,
    "exploration_policy": policy,
    "group_reviews": group_reviews,
    "validation_holds": audit,
    "role_overrides": roles,
}

release_id = hashlib.sha256(
    json.dumps(
        payload, ensure_ascii=False, sort_keys=True
    ).encode()
).hexdigest()[:16]

write("final_identity_mapping.jsonl", mapping)
write("final_identity_groups.jsonl", accepted_groups)
write("final_role_overrides.jsonl", roles)
write("final_validation_holds.jsonl", audit)

# 8. PostgreSQL에 버전별 결과 저장
# 기존 서비스 테이블과 뷰는 아직 변경하지 않음

sql = f"""
BEGIN;

SET LOCAL lock_timeout = '5s';

CREATE SCHEMA IF NOT EXISTS dictionary_quality_v1;

CREATE TABLE IF NOT EXISTS dictionary_quality_v1.release (
    release_id text PRIMARY KEY,
    policy_version text NOT NULL,
    payload jsonb NOT NULL,
    created_at timestamptz DEFAULT now()
);

CREATE TABLE IF NOT EXISTS dictionary_quality_v1.identity_mapping (
    release_id text NOT NULL
        REFERENCES dictionary_quality_v1.release(release_id),
    concept_id text NOT NULL,
    canonical_concept_id text NOT NULL,
    display_label text NOT NULL,
    basis text NOT NULL,
    source text NOT NULL,
    PRIMARY KEY (release_id, concept_id)
);

CREATE TABLE IF NOT EXISTS dictionary_quality_v1.role_override (
    release_id text NOT NULL
        REFERENCES dictionary_quality_v1.release(release_id),
    concept_id text NOT NULL,
    old_role text NOT NULL,
    new_role text NOT NULL,
    reason text NOT NULL,
    PRIMARY KEY (release_id, concept_id)
);

INSERT INTO dictionary_quality_v1.release
    (release_id, policy_version, payload)
VALUES (
    '{release_id}',
    'identity-exploration-v1',
    {literal(payload)}
)
ON CONFLICT DO NOTHING;

INSERT INTO dictionary_quality_v1.identity_mapping
SELECT '{release_id}', x.*
FROM jsonb_to_recordset({literal(mapping)}) AS x(
    concept_id text,
    canonical_concept_id text,
    display_label text,
    basis text,
    source text
)
ON CONFLICT DO NOTHING;

INSERT INTO dictionary_quality_v1.role_override
SELECT '{release_id}', x.*
FROM jsonb_to_recordset({literal(roles)}) AS x(
    concept_id text,
    old_role text,
    new_role text,
    reason text
)
ON CONFLICT DO NOTHING;

COMMIT;

SELECT
    release_id,
    COUNT(*) AS mapped_concepts,
    COUNT(DISTINCT canonical_concept_id) AS canonical_groups,
    COUNT(*) FILTER (
        WHERE concept_id <> canonical_concept_id
    ) AS reduction
FROM dictionary_quality_v1.identity_mapping
WHERE release_id = '{release_id}'
GROUP BY release_id;

SELECT *
FROM dictionary_quality_v1.role_override
WHERE release_id = '{release_id}';
"""

subprocess.run(
    PSQL,
    input=sql,
    text=True,
    check=True
)

print("\n=== 사전 통합 버전 저장 완료 ===")
print("release_id:", release_id)
print("통합 그룹:", len(accepted_groups))
print("매핑 개념:", len(mapping))
print("개념 중복 감소:", len(mapping) - len(accepted_groups))
print("역할 변경:", len(roles))
print("추가 보류:", len(audit))

for g in accepted_groups:
    if g["source"].startswith("GROUP-"):
        print(
            " / ".join(
                catalogue[cid]["concept_label"]
                for cid in g["members"]
            ),
            "->", g["display_label"]
        )

print("\n=== 보류 사유 ===")
for r in audit:
    print(r)

print("\nDB 저장 완료")
print("서비스 뷰 적용: 아직 안 함")

