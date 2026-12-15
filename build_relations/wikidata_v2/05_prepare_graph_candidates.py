
import json
import hashlib
from pathlib import Path
from itertools import combinations
from collections import Counter
from datetime import datetime, timezone


ROOT = Path.cwd()

BASE = (
    ROOT
    / "data/wikidata_v2/processed"
)

AUDIT = BASE / "mapping_audit_v1"

OUT = BASE / "graph_seed_v1"

RULE_VERSION = "wikidata-graph-seed-v1"


def read_jsonl(path):

    with path.open(encoding="utf-8") as f:

        return [
            json.loads(line)
            for line in f
            if line.strip()
        ]


def write_jsonl(path, rows):

    with path.open("x", encoding="utf-8") as f:

        for row in rows:

            f.write(
                json.dumps(
                    row,
                    ensure_ascii=False
                ) + "\n"
            )


def write_json(path, value):

    with path.open("x", encoding="utf-8") as f:

        json.dump(
            value,
            f,
            ensure_ascii=False,
            indent=2
        )


def sha256(path):

    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


def has_label_match(member):

    return any(
        e["method"] == "LABEL_EXACT_NORMALIZED"
        for e in member["evidence"]
    )


def strict_member(member):

    return (

        member["exact_qid_count"] == 1

        and "TOPIC" in member["search_roles"]

        and member["language_group"]
        in {"KO", "LATIN"}

        and has_label_match(member)
    )


def has_description(group):

    return any(
        isinstance(v, str) and v.strip()

        for v in group["descriptions"].values()
    )


# ==========================================
# 1. 기존 산출물 읽기
# ==========================================

source_files = {

    "groups":
        AUDIT / "shared_qid_groups.jsonl",

    "anchors":
        AUDIT / "anchor_bridge_candidates.jsonl",

    "p31":
        AUDIT / "p31_inventory.jsonl",
}


groups = read_jsonl(source_files["groups"])

anchors = read_jsonl(source_files["anchors"])

p31_rows = read_jsonl(source_files["p31"])


assert len(groups) == 2615
assert len(anchors) == 790

print("=== 기존 산출물 ===")

print("QID 그룹:", len(groups))
print("앵커 연결 후보:", len(anchors))
print("P31 유형:", len(p31_rows))


# ==========================================
# 2. STRICT 동일 개념 후보 구성
# ==========================================

relations = []

mappings = {}

selected_groups = set()

relation_keys = set()


for group in groups:

    if group["entity_route"] != "OTHER_TYPED":
        continue

    if not has_description(group):
        continue

    qid = group["qid"]

    members = [
        m for m in group["members"]
        if strict_member(m)
    ]

    for a, b in combinations(members, 2):

        # 한국어 ↔ 라틴 문자 표현만 연결

        if {
            a["language_group"],
            b["language_group"]
        } != {"KO", "LATIN"}:

            continue

        a, b = sorted(
            (a, b),
            key=lambda m: m["concept_id"]
        )

        ca = a["concept_id"]
        cb = b["concept_id"]

        assert ca != cb

        key = (ca, cb, qid)

        if key in relation_keys:
            raise RuntimeError(
                f"중복 관계: {key}"
            )

        relation_keys.add(key)

        selected_groups.add(qid)

        relations.append({

            "concept_a": ca,
            "concept_b": cb,

            "surface_a": a["surface"],
            "surface_b": b["surface"],

            "qid": qid,

            "wikidata_labels":
                group["labels"],

            "wikidata_descriptions":
                group["descriptions"],

            "entity_route":
                group["entity_route"],

            "evidence_a":
                a["evidence"],

            "evidence_b":
                b["evidence"],

            "risk_flags_a":
                a["risk_flags"],

            "risk_flags_b":
                b["risk_flags"],

            "content_df_a":
                a["content_df"],

            "content_df_b":
                b["content_df"],

            "relation_candidate":
                "SAME_AS",

            "graph_edge_type":
                "SHARED_QID_CANDIDATE",

            "evidence_type":
                "WIKIDATA_SHARED_QID",

            "rule_version":
                RULE_VERSION,

            "status": "CANDIDATE_ONLY",

            "relation_accepted": False,

            "service_activated": False,
        })

        for member in (a, b):

            cid = member["concept_id"]

            mapping_key = (cid, qid)

            mappings[mapping_key] = {

                "concept_id": cid,

                "surface":
                    member["surface"],

                "qid": qid,

                "exact_qid_count":
                    member["exact_qid_count"],

                "language_group":
                    member["language_group"],

                "entity_route":
                    group["entity_route"],

                "labels":
                    group["labels"],

                "descriptions":
                    group["descriptions"],

                "evidence":
                    member["evidence"],

                "risk_flags":
                    member["risk_flags"],

                "rule_version":
                    RULE_VERSION,

                "status": "CANDIDATE_ONLY",

                "mapping_accepted": False,
            }


relations.sort(
    key=lambda r: (
        r["concept_a"],
        r["concept_b"],
        r["qid"]
    )
)

mapping_rows = [
    mappings[key]
    for key in sorted(mappings)
]


# 기존 STRICT 결과 재현 확인

assert len(selected_groups) == 91, (
    f"STRICT 그룹 수 불일치: "
    f"{len(selected_groups)}"
)

assert len(relations) == 91, (
    f"STRICT 후보 수 불일치: "
    f"{len(relations)}"
)


# ==========================================
# 3. P31 유형 정보 보존
# ==========================================

p31_inventory = []

for row in p31_rows:

    p31_inventory.append({

        **row,

        "rule_version":
            RULE_VERSION,

        "classification_status":
            "SOURCE_RULE_ONLY",

        "automatic_mapping_acceptance":
            False,
    })


# ==========================================
# 4. 결과 저장
# ==========================================

if OUT.exists():

    raise RuntimeError(
        f"기존 결과 존재: {OUT}"
    )

OUT.mkdir(parents=True, exist_ok=False)


write_jsonl(
    OUT / "same_as_candidates.jsonl",
    relations,
)

write_jsonl(
    OUT / "concept_qid_candidates.jsonl",
    mapping_rows,
)

write_jsonl(
    OUT / "p31_rule_inventory.jsonl",
    p31_inventory,
)


# ==========================================
# 5. 결과 요약
# ==========================================

summary = {

    "created_at":
        datetime.now(timezone.utc).isoformat(),

    "rule_version":
        RULE_VERSION,

    "source_qid_groups":
        len(groups),

    "strict_qid_groups":
        len(selected_groups),

    "same_as_candidate_count":
        len(relations),

    "concept_qid_candidate_count":
        len(mapping_rows),

    "p31_inventory_count":
        len(p31_inventory),

    "p31_initial_rule_counts":
        dict(Counter(
            row["initial_rule"]
            for row in p31_inventory
        )),

    "preserved_anchor_candidates":
        len(anchors),

    "accepted_mapping_count": 0,

    "accepted_relation_count": 0,

    "db_changed": False,

    "service_activated": False,

    "external_api_called": False,

    "llm_api_called": False,

    "model_inference_performed": False,

    "source_sha256": {

        name: sha256(path)

        for name, path
        in source_files.items()
    },

    "output_sha256": {

        name: sha256(OUT / name)

        for name in (
            "same_as_candidates.jsonl",
            "concept_qid_candidates.jsonl",
            "p31_rule_inventory.jsonl",
        )
    },
}

write_json(
    OUT / "summary.json",
    summary,
)


print("\n=== W06 그래프용 데이터 생성 완료 ===")

print(json.dumps(
    summary,
    ensure_ascii=False,
    indent=2,
))

print("\n=== 동일 개념 후보 예시 ===")

for row in relations[:20]:

    print(
        row["surface_a"],
        "<->",
        row["surface_b"],
        "|",
        row["qid"]
    )

print("\n저장:", OUT)
print("기존 데이터 변경 없음")
print("DB 변경 없음")
print("외부 API 호출 없음")
print("추가 평가 없음")
