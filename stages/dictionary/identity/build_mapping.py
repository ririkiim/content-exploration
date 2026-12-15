# Build the identity mapping preview from LLM review results.

import csv
import json
import subprocess
import argparse
import unicodedata
from pathlib import Path
from collections import defaultdict

import psycopg

HERE = Path(__file__).resolve().parent
from stages.dictionary.identity.review_luna import lookup
MERGE = {"STRICT_EQUIVALENT", "EXPLORATION_EQUIVALENT"}

p = argparse.ArgumentParser()
p.add_argument("--prepared", required=True, type=Path)
base = p.parse_args().prepared

def load(name):
    return json.loads((base / name).read_text())

def norm(s):
    return unicodedata.normalize("NFKC", s).strip().casefold()

password = subprocess.check_output([
    "docker", "exec", "content-exploration-pgdatabase-1",
    "sh", "-c", 'printf "%s" "$POSTGRES_PASSWORD"'
], text=True)

with psycopg.connect(
    host="127.0.0.1", port=5433,
    dbname="content_exploration", user="root",
    password=password,
    options="-c default_transaction_read_only=on"
) as conn:
    existing = conn.execute("""
        SELECT concept_id, canonical_concept_id, display_label,
               release_id
        FROM dictionary_quality_v1.active_mapping
    """).fetchall()

    assert {r[3] for r in existing} == {
        load("manifest.json")["parent_release"]
    }

    labels = dict(conn.execute("""
        SELECT concept_id, concept_label
        FROM dictionary_v2.concept
    """).fetchall())

    df = dict(conn.execute("""
        SELECT target_key, COUNT(DISTINCT source_key)
        FROM service_api_v1.semantic_edge
        WHERE edge_group = 'CONTENT_CONCEPT'
        GROUP BY target_key
    """).fetchall())

mapping = {r[0]: r[1] for r in existing}
display = {r[0]: r[2] for r in existing}

def root(cid):
    seen = set()
    while cid in mapping and mapping[cid] != cid:
        assert cid not in seen
        seen.add(cid)
        cid = mapping[cid]
    return cid

established = {root(cid) for cid in mapping}
members = defaultdict(set)

for cid in labels:
    members[root(cid)].add(cid)

policy = json.loads(
    (HERE.parent / "identity_exploration_policy_v1.json").read_text()
)

held_labels = set(map(norm, policy["hold_labels"]))
held_pairs = [set(map(norm, p)) for p in policy["hold_pairs"]]

proposals, issues, deferred = [], [], []
blocked = set()

jobs = [
    json.loads(line)
    for line in (base / "review_jobs/jobs.jsonl").read_text().splitlines()
    if line.strip()
]

for job in jobs:
    ids = {root(cid) for cid in job["concept_ids"]}

    if job["kind"] in {"HOLD_CONTEXT", "GROUP_CONFLICT"}:
        if len(ids) == 2:
            blocked.add(frozenset(ids))
        continue

    found = lookup(job)
    assert found is not None, job["job_id"]

    record = found[1]
    r = record["result"]

    if r["decision"] in {"POLYSEMY", "HOMONYM", "INCORRECT"}:
        issues.append({"job": job, "result": r})

    if r["decision"] in MERGE and r["confidence"] != "LOW":
        for g in r["groups"]:
            proposals.append({
                "ids": g["concept_ids"],
                "basis": g["basis"],
                "source": record["requested_model"],
                "confidence": r["confidence"]
            })
    elif r["decision"] not in MERGE | {"UNCERTAIN"}:
        if len(ids) == 2 and r["confidence"] != "LOW":
            blocked.add(frozenset(ids))

for r in load("review_jobs/auto_candidates.json"):
    proposals.append({
        "ids": [r["a"], r["b"]],
        "basis": "EXPLORATION_EQUIVALENT",
        "source": "RULE_BASED",
        "confidence": "HIGH"
    })

proposals.sort(key=lambda r: (
    r["source"] == "RULE_BASED",
    r["confidence"] != "HIGH",
    -len(r["ids"])
))

delta, accepted, used = {}, [], set()

for r in proposals:
    ids = {root(cid) for cid in r["ids"]}

    if len(ids) < 2:
        continue

    assert ids <= labels.keys()

    group_labels = {
        norm(labels[cid])
        for rid in ids for cid in members[rid]
    }

    if (
        ids & used
        or len(ids & established) > 1
        or any(pair <= ids for pair in blocked)
        or group_labels & held_labels
        or any(pair <= group_labels for pair in held_pairs)
    ):
        deferred.append(r)
        continue

    canonical = min(ids, key=lambda cid: (
        cid not in established,
        not any("가" <= c <= "힣" for c in labels[cid]),
        -df.get("concept:" + cid, 0),
        cid
    ))

    for cid in ids - mapping.keys():
        delta[cid] = {
            "concept_id": cid,
            "canonical_concept_id": canonical,
            "display_label": display.get(canonical) or labels[canonical],
            "basis": "STRICT_EQUIVALENT" if cid == canonical else r["basis"],
            "source": r["source"]
        }

    accepted.append({**r, "canonical": canonical})
    used.update(ids)

out = base / "mapping_preview"
out.mkdir(exist_ok=False)

with (out / "mapping_delta.tsv").open("w") as f:
    w = csv.DictWriter(f, delimiter="\t", fieldnames=[
        "concept_id", "canonical_concept_id",
        "display_label", "basis", "source"
    ])
    w.writeheader()
    w.writerows(delta.values())

for name, data in [
    ("accepted", accepted),
    ("deferred", deferred),
    ("semantic_issues", issues)
]:
    (out / f"{name}.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2)
    )

print(f"승인 그룹={len(accepted)} | 추가 매핑={len(delta)} | 보류={len(deferred)} | 의미 오류={len(issues)}")
