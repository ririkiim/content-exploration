import csv
import re
import sys
import json
import hashlib
import subprocess
from pathlib import Path
from collections import defaultdict, Counter
from itertools import combinations

root, base = map(Path, sys.argv[1:])

parent = "6e297fa368bc213d"
prep = root / "freeze_preparation_v1"
out = root / "final_rule_release"

def load(name):
    return json.loads((prep / name).read_text())

def save(name, data):
    (out / name).write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )

def sql_json(data):
    s = json.dumps(data, ensure_ascii=False)
    return "'" + s.replace("'", "''") + "'::jsonb"

with (
    root / "inventory_runs/20261202_202227/concept_inventory.csv"
).open() as f:
    inventory = {
        r["concept_id"]: r
        for r in csv.DictReader(f)
    }

role_plan = {
    r["concept_id"]: r
    for r in load("role_policy.json")
}

spacing = load("spacing_merge_plan.json")
short_plan = load("short_label_policy.json")

# ==================================================
# 1. 기존 릴리스 및 리뷰 근거 재사용
# ==================================================

query = f"""
SELECT jsonb_build_object(
    'mapping', (
        SELECT jsonb_agg(to_jsonb(m))
        FROM dictionary_quality_v1.identity_mapping m
        WHERE release_id = '{parent}'
    ),
    'roles', (
        SELECT jsonb_agg(to_jsonb(r))
        FROM dictionary_quality_v1.role_override r
        WHERE release_id = '{parent}'
    ),
    'exceptions', (
        SELECT jsonb_agg(to_jsonb(x))
        FROM dictionary_quality_v1.content_identity_exception x
        WHERE release_id = '{parent}'
    ),
    'review_conflicts', (
        SELECT jsonb_agg(jsonb_build_object(
            'a', substring(source_key from 9),
            'b', substring(target_key from 9)
        ))
        FROM serving_v2.concept_relation_review_v1
        WHERE review_decision IS DISTINCT FROM 'KEEP'
           OR hard_block
    ),
    'eras', (
        SELECT jsonb_agg(jsonb_build_object(
            'concept_id', concept_id,
            'era_code', era_code
        ))
        FROM dictionary_v2.concept_era_v1
    )
);
"""

data = json.loads(subprocess.check_output([
    "docker", "exec",
    "content-exploration-pgdatabase-1",
    "psql", "-U", "root",
    "-d", "content_exploration",
    "-X", "-Atq", "-v", "ON_ERROR_STOP=1",
    "-c", query
], text=True))

mapping = {
    r["concept_id"]: r
    for r in data["mapping"]
}

assert len(mapping) == 911

roles = {
    r["concept_id"]: r
    for r in data["roles"]
}

exceptions = data["exceptions"]

def old_root(cid):
    return mapping.get(cid, {}).get(
        "canonical_concept_id", cid
    )

members = defaultdict(set)

for cid in inventory:
    members[old_root(cid)].add(cid)

conflicts = {
    frozenset((r["a"], r["b"]))
    for r in data["review_conflicts"] or []
}

eras = defaultdict(set)

for r in data["eras"] or []:
    if r["era_code"]:
        eras[r["concept_id"]].add(r["era_code"])

def effective_role(cid):
    return role_plan.get(cid, {}).get(
        "new_role",
        inventory[cid]["effective_role"]
    )

# ==================================================
# 2. 역할 변경
# 기존 별칭에도 동일한 역할 정책 적용
# ==================================================

for cid, r in role_plan.items():

    assert old_root(cid) == cid

    for member in members[cid]:

        old_role = inventory[member]["original_role"]

        if old_role == r["new_role"]:
            continue

        roles[member] = {
            "concept_id": member,
            "old_role": old_role,
            "new_role": r["new_role"],
            "reason": r["reason"]
        }

# ==================================================
# 3. 공백 중복 통합
# ==================================================

accepted = []
held = []

for key, group in sorted(spacing.items()):

    ids = sorted({
        r["concept_id"] for r in group
    })

    assert all(old_root(cid) == cid for cid in ids)

    group_roles = {
        effective_role(cid) for cid in ids
    }

    all_members = set().union(
        *(members[cid] for cid in ids)
    )

    era_codes = set().union(
        *(eras[cid] for cid in all_members)
    )

    reasons = []

    if len(group_roles) != 1:
        reasons.append("MIXED_ROLE")

    if len(era_codes) > 1:
        reasons.append("ERA_CONFLICT")

    for a, b in combinations(ids, 2):

        if any(
            frozenset((x, y)) in conflicts
            for x in members[a]
            for y in members[b]
        ):
            reasons.append("PREVIOUS_REVIEW_CONFLICT")
            break

    if reasons:
        held.append({
            "normalized": key,
            "members": ids,
            "reasons": reasons
        })
        continue

    # DF가 큰 기존 대표 개념을 유지
    winner = sorted(
        ids,
        key=lambda cid: (
            -int(inventory[cid]["after_df"]),
            cid
        )
    )[0]

    display = inventory[winner]["effective_label"]

    for cid in all_members:

        mapping[cid] = {
            "concept_id": cid,
            "canonical_concept_id": winner,
            "display_label": display,
            "basis": "STRICT_EQUIVALENT",
            "source": "SPACING_NORMALIZATION"
        }

    accepted.append({
        "normalized": key,
        "canonical_concept_id": winner,
        "display_label": display,
        "members": sorted(all_members)
    })

def new_root(cid):
    return mapping.get(cid, {}).get(
        "canonical_concept_id", cid
    )

# ==================================================
# 4. 다의어 및 잡음 접근 정책
# ==================================================

access = {}

for r in short_plan:

    if r["action"] not in {
        "BLOCK", "EXPLICIT_ONLY"
    }:
        continue

    cid = new_root(r["concept_id"])

    assert cid not in access

    access[cid] = {
        "concept_id": cid,
        "action": r["action"],
        "reason": r["reason"],
        "label": r["label"]
    }

# ==================================================
# 5. 기존 관계 감사 결과로 한영 연결 확인
# 추가 임베딩 및 API 호출 없음
# ==================================================

neighbors = defaultdict(list)

with (
    root / "inventory_runs/20261202_202227/relation_delta.csv"
).open() as f:

    for r in csv.DictReader(f):

        if int(r["after_active"]) == 0:
            continue

        a = r["s"].removeprefix("concept:")
        b = r["t"].removeprefix("concept:")

        score = float(r["after_score"] or 0)

        neighbors[a].append((b, score))
        neighbors[b].append((a, score))

effective = {
    cid: r for cid, r in inventory.items()
    if cid == r["effective_id"]
}

print("=== 기존 한영 의미 관계 ===")

pair_audit = []

for pair in load("additional_identity_candidates.json"):

    labels = pair["labels"]
    ids = sorted({
        m["concept_id"] for m in pair["members"]
    })

    scores = [
        score
        for a, b in combinations(ids, 2)
        for target, score in neighbors[a]
        if target == b
    ]

    status = (
        "ALREADY_SAME"
        if len(ids) == 1 and len(pair["members"]) >= 2
        else "ACTIVE_RELATION"
        if scores
        else "NO_ACTIVE_RELATION"
        if len(ids) >= 2
        else "MISSING_LABEL"
    )

    row = {
        "labels": labels,
        "status": status,
        "max_score": max(scores) if scores else None
    }

    pair_audit.append(row)
    print(row)

top_english = sorted(
    [
        r for r in effective.values()
        if re.search(r"[A-Za-z]", r["effective_label"])
        and not re.search(r"[가-힣]", r["effective_label"])
        and effective_role(r["concept_id"]) == "TOPIC"
    ],
    key=lambda r: -int(r["after_df"])
)[:30]

english_audit = []

for r in top_english:

    targets = {}

    for cid, score in neighbors[r["concept_id"]]:

        t = effective.get(cid)

        if not t:
            continue

        if effective_role(cid) != "TOPIC":
            continue

        if not re.search(r"[가-힣]", t["effective_label"]):
            continue

        label = t["effective_label"]

        targets[label] = max(
            score, targets.get(label, 0)
        )

    english_audit.append({
        "label": r["effective_label"],
        "df": int(r["after_df"]),
        "korean_neighbors": sorted(
            targets.items(),
            key=lambda x: -x[1]
        )[:3]
    })

save("english_relation_audit.json", {
    "explicit_pairs": pair_audit,
    "top_30_english": english_audit,
    "source_release": parent
})

# ==================================================
# 6. 최종 릴리스 구성
# ==================================================

mapping_rows = sorted(
    mapping.values(),
    key=lambda r: r["concept_id"]
)

role_rows = sorted(
    roles.values(),
    key=lambda r: r["concept_id"]
)

access_rows = sorted(
    access.values(),
    key=lambda r: r["concept_id"]
)

assert all(
    new_root(r["canonical_concept_id"])
    == r["canonical_concept_id"]
    for r in mapping_rows
)

reduction = sum(
    r["concept_id"] != r["canonical_concept_id"]
    for r in mapping_rows
)

payload = {
    "parent_release_id": parent,
    "policy_version": "dictionary-rule-freeze-v1",
    "identity_mapping": mapping_rows,
    "role_overrides": role_rows,
    "content_identity_exceptions": exceptions,
    "access_policy": access_rows,
    "accepted_spacing": accepted,
    "held_spacing": held,
    "sf_policy_impact": load("sf_policy_impact.json"),
    "deferred": [
        "LLM_TRANSLATION",
        "GROUP_REEMBEDDING",
        "NEW_WIKIDATA_COLLECTION",
        "NUMERIC_EVENT_MERGE",
        "ADDITIONAL_IDENTITY_DISCOVERY"
    ]
}

release = hashlib.sha256(
    json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True
    ).encode()
).hexdigest()[:16]

for r in mapping_rows + role_rows + exceptions + access_rows:
    r["release_id"] = release

manifest = {
    "release_id": release,
    "parent_release_id": parent,
    "status": "PREPARED",
    "mapping_rows": len(mapping_rows),
    "identity_reduction": reduction,
    "expected_concepts": len(inventory) - reduction,
    "accepted_spacing": len(accepted),
    "held_spacing": len(held),
    "new_role_changes": len(role_plan),
    "total_role_overrides": len(role_rows),
    "access_policy": dict(Counter(
        r["action"] for r in access_rows
    )),
    "deferred": payload["deferred"]
}

save("manifest.json", manifest)
save("release_payload.json", payload)
save("spacing_holds.json", held)

# ==================================================
# 7. 기존 적용 SQL 재사용
# ==================================================

template = (
    base / "05_apply_dictionary_release.sql"
).read_text()

assert parent in template

sql = template.replace(parent, release)

def replace_once(old, new):
    global sql

    assert sql.count(old) == 1, (
        f"기존 SQL 구조 확인 필요: {old[:100]}"
    )

    sql = sql.replace(old, new, 1)

# 새 릴리스에 맞춰 고정 검증 수치 갱신

replace_once(
    ") <> 911 THEN",
    f") <> {len(mapping_rows)} THEN"
)

replace_once(
    ") <> 471 THEN",
    f") <> {reduction} THEN"
)

# 대표 개념과 역할 변경이 겹치는 경우
# node properties에도 새 역할 반영

replace_once(
    "END AS properties,\n\n    n.source_view,",
    """END || CASE
        WHEN o.concept_id IS NOT NULL THEN
            jsonb_build_object(
                'search_role', o.new_role,
                'original_search_role', o.old_role,
                'role_override_reason', o.reason
            )
        ELSE '{}'::jsonb
    END AS properties,

    n.source_view,"""
)

prefix = f"""

-- 신규 릴리스 및 접근 정책 저장

DO $guard$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM dictionary_quality_v1.active_mapping
        WHERE release_id = '{parent}'
    ) THEN
        RAISE EXCEPTION 'Active parent release mismatch';
    END IF;
END
$guard$;

CREATE TABLE IF NOT EXISTS
dictionary_quality_v1.concept_access_policy (
    release_id text NOT NULL
        REFERENCES dictionary_quality_v1.release(release_id),
    concept_id text NOT NULL,
    action text NOT NULL
        CHECK (action IN ('BLOCK', 'EXPLICIT_ONLY')),
    reason text NOT NULL,
    label text NOT NULL,
    PRIMARY KEY (release_id, concept_id)
);

INSERT INTO dictionary_quality_v1.release
    (release_id, policy_version, payload)
VALUES (
    '{release}',
    'dictionary-rule-freeze-v1',
    {sql_json(payload)}
);

INSERT INTO dictionary_quality_v1.identity_mapping (
    release_id, concept_id, canonical_concept_id,
    display_label, basis, source
)
SELECT
    release_id, concept_id, canonical_concept_id,
    display_label, basis, source
FROM jsonb_to_recordset({sql_json(mapping_rows)}) AS x(
    release_id text,
    concept_id text,
    canonical_concept_id text,
    display_label text,
    basis text,
    source text
);

INSERT INTO dictionary_quality_v1.role_override (
    release_id, concept_id, old_role, new_role, reason
)
SELECT release_id, concept_id, old_role, new_role, reason
FROM jsonb_to_recordset({sql_json(role_rows)}) AS x(
    release_id text,
    concept_id text,
    old_role text,
    new_role text,
    reason text
);

INSERT INTO dictionary_quality_v1.content_identity_exception (
    release_id, content_id, concept_id, reason
)
SELECT release_id, content_id, concept_id, reason
FROM jsonb_to_recordset({sql_json(exceptions)}) AS x(
    release_id text,
    content_id bigint,
    concept_id text,
    reason text
);

INSERT INTO dictionary_quality_v1.concept_access_policy (
    release_id, concept_id, action, reason, label
)
SELECT release_id, concept_id, action, reason, label
FROM jsonb_to_recordset({sql_json(access_rows)}) AS x(
    release_id text,
    concept_id text,
    action text,
    reason text,
    label text
);

CREATE OR REPLACE VIEW
dictionary_quality_v1.active_access_policy AS
SELECT *
FROM dictionary_quality_v1.concept_access_policy
WHERE release_id = '{release}';

"""

# 기존 BEGIN/SET 이후, 첫 DO 전에 삽입
assert "DO $$" in sql

sql = sql.replace(
    "DO $$",
    prefix + "\nDO $$",
    1
)

# 기존 대표 개념 및 리뷰 정책을 먼저 적용
replace_once(
    "CREATE OR REPLACE VIEW dictionary_quality_v1.edge_effective AS",
    "CREATE OR REPLACE VIEW dictionary_quality_v1.edge_identity_core AS"
)

# ==================================================
# 8. 명시적 탐색 전용 및 잡음 차단
# ==================================================

wrapper = """

CREATE OR REPLACE VIEW
dictionary_quality_v1.edge_effective AS

WITH policy AS MATERIALIZED (
    SELECT
        e AS original,
        e.*,

        CASE
            WHEN s.action = 'BLOCK'
              OR t.action = 'BLOCK'
                THEN 'BLOCK'

            WHEN s.action = 'EXPLICIT_ONLY'
              OR t.action = 'EXPLICIT_ONLY'
                THEN 'EXPLICIT_ONLY'
        END AS access_action

    FROM dictionary_quality_v1.edge_identity_core e

    LEFT JOIN dictionary_quality_v1.active_access_policy s
        ON e.source_key = 'concept:' || s.concept_id

    LEFT JOIN dictionary_quality_v1.active_access_policy t
        ON e.target_key = 'concept:' || t.concept_id
),

resolved AS (
    SELECT
        p.*,

        (
            access_action = 'EXPLICIT_ONLY'
            AND edge_group = 'CONTENT_CONCEPT'
            AND (
                COALESCE(general_semantic_eligible, false)
                OR COALESCE(explicit_exploration_eligible, false)
            )
        ) AS allow_explicit

    FROM policy p
    WHERE access_action IS NOT NULL
),

flags AS (
    SELECT
        r.*,

        (
            allow_explicit
            OR (
                access_action = 'EXPLICIT_ONLY'
                AND edge_group = 'TOPIC_CONCEPT'
                AND COALESCE(graph_export_eligible, false)
            )
        ) AS allow_export

    FROM resolved r
)

SELECT (original).*
FROM policy
WHERE access_action IS NULL

UNION ALL

SELECT
    edge_key,
    canonical_pair_key,
    edge_group,
    source_key,
    target_key,
    relation_type,
    direction_mode,
    score,

    CASE
        WHEN allow_explicit THEN 'EXPLICIT'
        WHEN allow_export THEN 'EVIDENCE'
        ELSE 'INACTIVE'
    END AS usage_scope,

    'NONE'::text AS candidate_tier,

    allow_export AS graph_export_eligible,
    false AS general_semantic_eligible,
    allow_explicit AS explicit_exploration_eligible,
    allow_explicit AS traversal_eligible,
    false AS next_hop_eligible,
    false AS filter_eligible,
    false AS rag_eligible,

    evidence_count,

    properties || jsonb_build_object(
        'concept_access_policy', access_action,
        'graph_export_eligible', allow_export,
        'general_semantic_eligible', false,
        'general_traversal_eligible', false,
        'semantic_expansion_eligible', false,
        'explicit_exploration_eligible', allow_explicit,
        'traversal_eligible', allow_explicit,
        'next_hop_eligible', false,
        'filter_eligible', false,
        'rag_eligible', false,
        'temporal_traversal_eligible', false,
        'topic_candidate_eligible', false
    ) AS properties,

    'dictionary-rule-freeze-v1'::text AS policy_version,

    review_id,
    review_decision,
    review_policy_version,

    false AS semantic_expansion_eligible,
    false AS temporal_traversal_eligible,
    false AS topic_candidate_eligible

FROM flags;

"""

marker = r"\echo '=== 적용 전 관계 통계 ==='"

replace_once(
    marker,
    wrapper + "\n" + marker
)

# ==================================================
# 9. 최종 접근 정책 검증 추가
# ==================================================

replace_once(
    """semantic_expansion_eligible,
    COALESCE(""",
    """semantic_expansion_eligible,
    explicit_exploration_eligible,
    traversal_eligible,
    next_hop_eligible,
    filter_eligible,
    rag_eligible,
    temporal_traversal_eligible,
    topic_candidate_eligible,
    COALESCE("""
)

validation = """

\\echo '=== 다의어 및 잡음 정책 검증 ==='

CREATE TEMP TABLE dq_access_checks ON COMMIT DROP AS
SELECT
    p.action,
    COUNT(*) AS edges,

    COUNT(*) FILTER (
        WHERE e.general_semantic_eligible
           OR e.semantic_expansion_eligible
           OR e.next_hop_eligible
           OR e.filter_eligible
           OR e.rag_eligible
           OR e.temporal_traversal_eligible
           OR e.topic_candidate_eligible
           OR (
               p.action = 'BLOCK'
               AND (
                   e.graph_export_eligible
                   OR e.explicit_exploration_eligible
                   OR e.traversal_eligible
               )
           )
    ) AS violations,

    COUNT(*) FILTER (
        WHERE e.explicit_exploration_eligible
    ) AS explicit_edges

FROM dq_edges e

JOIN dictionary_quality_v1.active_access_policy p
    ON e.source_key = 'concept:' || p.concept_id
    OR e.target_key = 'concept:' || p.concept_id

GROUP BY p.action;

TABLE dq_access_checks;

DO $check$
BEGIN
    IF EXISTS (
        SELECT 1 FROM dq_access_checks
        WHERE violations <> 0
    ) THEN
        RAISE EXCEPTION 'Access policy validation failed';
    END IF;
END
$check$;

"""

marker = "CREATE OR REPLACE VIEW serving_v2.node AS"

replace_once(
    marker,
    validation + "\n" + marker
)

dest = base / "09_freeze/02_apply_final_release.sql"

dest.write_text(sql, encoding="utf-8")

print("\n=== 최종 릴리스 준비 결과 ===")
print(json.dumps(manifest, ensure_ascii=False, indent=2))
print("\nSQL:", dest)

