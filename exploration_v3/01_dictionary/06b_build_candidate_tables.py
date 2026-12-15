
import ast
import csv
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
D = ROOT / "01_dictionary/output"
E = ROOT / "02_entity/outputs"
P = ROOT / "staging/poc_entity"

SOURCE = (
    ROOT / "experiments/keyword_relations/results"
    / "08_entity_relations/08_3_entity_relation_candidates.csv"
)
QID_SOURCE = E / "wikidata_06/06_1_candidates.csv"
DECISIONS = P / "29_mapping_decisions_v2_4.csv"
POC = P / "09_6_relation_audit/01_qid_relation_audit.csv"

OUT = E / "relation_06"
OUT.mkdir(parents=True, exist_ok=True)


def read(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write(name, rows, columns):
    path = OUT / name
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns)
        w.writeheader()
        w.writerows(rows)


def as_json(value):
    try:
        return json.loads(value or "[]")
    except (ValueError, TypeError):
        return []


def split_terms(value):
    """해석 불가능한 목록은 임의로 분리하지 않음."""
    s = (value or "").strip()
    if not s:
        return [], True

    if s.startswith(("[", "(")):
        for parser in (json.loads, ast.literal_eval):
            try:
                v = parser(s)
                if isinstance(v, (list, tuple)):
                    return [str(x).strip() for x in v], True
            except (ValueError, SyntaxError, TypeError):
                continue
        return [], False

    if "|" in s:
        return [x.strip() for x in s.split("|")], True

    return [s], True


def edge_id(a, b):
    key = "\0".join(sorted((a, b)))
    return "R_" + hashlib.sha256(key.encode()).hexdigest()[:20]


concepts = {
    r["concept_id"]
    for r in read(D / "dict_concepts_step05.csv")
}
terms = read(D / "dict_terms.csv")
mappings = read(D / "dict_term_concept.csv")

term_by_id = {r["term_id"]: r["term"] for r in terms}
term_concepts = defaultdict(set)

for r in mappings:
    term_concepts[r["term_id"]].add(r["concept_id"])

concepts_by_term = defaultdict(set)
for tid, cids in term_concepts.items():
    for cid in cids:
        concepts_by_term[term_by_id[tid]].add(cid)

# ④ 기본 관계
source_rows = read(SOURCE)
relations = []
relation_lookup = {}

# ⑤ 개별 근거
evidence = []


def add_evidence(rid, kind, status, payload, origin):
    evidence.append({
        "evidence_id": f"EV_{len(evidence) + 1:09d}",
        "relation_id": rid,
        "evidence_type": kind,
        "evidence_status": status,
        "source_file": origin,
        "evidence_json": json.dumps(
            payload, ensure_ascii=False
        ),
    })


for r in source_rows:
    a, b = r["entity_a"], r["entity_b"]
    if a not in concepts or b not in concepts or a == b:
        raise ValueError(f"잘못된 개념 쌍: {a}, {b}")

    pair = tuple(sorted((a, b)))
    if pair in relation_lookup:
        raise ValueError(f"중복 관계: {pair}")

    rid = edge_id(a, b)
    relation_lookup[pair] = rid

    relations.append({
        "relation_id": rid,
        "concept_a": pair[0],
        "concept_b": pair[1],
        "relation_type": "",
        "candidate_status": "CANDIDATE",
        "source_entity_a": a,
        "source_entity_b": b,
        "risk_flags": r["risk_flags"],
    })

    # Jina 근거
    if int(r["jina_rows"] or 0) > 0:
        payload = {
            k: v for k, v in r.items()
            if k.startswith("jina_")
        }
        payload["supporting_term_pairs"] = (
            r["supporting_term_pairs"]
        )
        add_evidence(
            rid, "JINA", "CANDIDATE",
            payload, "08_3"
        )

    # 출처 간 대응 근거
    if int(r["cross_source_rows"] or 0) > 0:
        payload = {
            k: v for k, v in r.items()
            if k.startswith("cross_source_")
            or k.startswith("alignment_")
        }
        add_evidence(
            rid, "CROSS_SOURCE", "CANDIDATE",
            payload, "08_3"
        )

    # 08_3 자체의 Wikidata 근거
    for col, kind in [
        ("wikidata_p279", "WIKIDATA_P279"),
        ("wikidata_p361", "WIKIDATA_P361"),
        ("wikidata_shared_qids", "WIKIDATA_SHARED_QID"),
    ]:
        entries = as_json(r[col])
        if entries:
            add_evidence(
                rid, kind, "CANDIDATE",
                {
                    "entries": entries,
                    "original_entity_a": a,
                    "original_entity_b": b,
                },
                "08_3"
            )

# POC 관계를 기존 ④ 관계에 연결
poc_rows = read(POC)
unlinked = []
poc_stats = Counter()

for r in poc_rows:
    source_terms, ok_a = split_terms(r["source_terms"])
    target_terms, ok_b = split_terms(r["target_terms"])

    matched_ids = set()

    if ok_a and ok_b:
        for st in source_terms:
            for tt in target_terms:
                for a in concepts_by_term.get(st, []):
                    for b in concepts_by_term.get(tt, []):
                        if a == b:
                            continue
                        rid = relation_lookup.get(
                            tuple(sorted((a, b)))
                        )
                        if rid:
                            matched_ids.add(rid)

    payload = dict(r)

    # 원래 QID의 방향을 반드시 보존
    payload["qid_direction"] = {
        "from_qid": r["source_qid"],
        "property": r["property"],
        "to_qid": r["target_qid"],
    }

    audit_status = r["audit_status"].strip()

    if matched_ids:
        poc_stats["linked_source_rows"] += 1
        for rid in sorted(matched_ids):
            add_evidence(
                rid,
                "WIKIDATA_POC",
                audit_status,
                payload,
                "09_6_relation_audit"
            )
            poc_stats["linked_evidence_rows"] += 1
    else:
        poc_stats["unlinked_source_rows"] += 1
        unlinked.append({
            "source_qid": r["source_qid"],
            "property": r["property"],
            "target_qid": r["target_qid"],
            "source_terms": r["source_terms"],
            "target_terms": r["target_terms"],
            "audit_status": audit_status,
            "reason": (
                "TERM_PARSE_FAILED"
                if not (ok_a and ok_b)
                else "NO_MATCHING_08_3_PAIR"
            ),
            "evidence_json": json.dumps(
                payload, ensure_ascii=False
            ),
        })

# ⑦ 단어-QID 후보와 기존 LLM 판정
decision_rows = read(DECISIONS)
decisions = defaultdict(list)

for r in decision_rows:
    key = (r["normalized_term"].strip(), r["qid"].strip())
    decisions[key].append(r)

qid_rows = []
qid_stats = Counter()
seen_qids = set()

for r in read(QID_SOURCE):
    term = r["term"].strip()
    qid = r["qid"].strip()

    matches = concepts_by_term.get(term, set())
    verdicts = decisions.get((term, qid), [])

    if not matches:
        qid_stats["unmatched_source_rows"] += 1
        continue

    qid_stats["matched_source_rows"] += 1

    for cid in sorted(matches):
        key = (cid, term, qid)
        if key in seen_qids:
            qid_stats["duplicate_rows_skipped"] += 1
            continue

        seen_qids.add(key)

        qid_rows.append({
            "concept_id": cid,
            "term": term,
            "qid": qid,
            "candidate_status": "CANDIDATE",
            "match_source": r["match_source"],
            "match_method": r["match_method"],
            "candidate_route": r["candidate_route"],
            "type_status": r["type_status"],
            "risk_flags": r["flags"],
            "previous_decisions_json": json.dumps(
                [
                    {
                        "decision": d["decision"],
                        "application_scope": d["application_scope"],
                        "decision_source": d["decision_source"],
                        "selection_status": d["selection_status"],
                        "run_id": d["run_id"],
                    }
                    for d in verdicts
                ],
                ensure_ascii=False,
            ),
            "source_file": "06_1_candidates",
        })

# 결과 저장
write(
    "dict_relations.csv",
    relations,
    [
        "relation_id", "concept_a", "concept_b",
        "relation_type", "candidate_status",
        "source_entity_a", "source_entity_b", "risk_flags",
    ]
)

write(
    "dict_relation_evidence.csv",
    evidence,
    [
        "evidence_id", "relation_id", "evidence_type",
        "evidence_status", "source_file", "evidence_json",
    ]
)

write(
    "dict_concept_qid.csv",
    qid_rows,
    [
        "concept_id", "term", "qid", "candidate_status",
        "match_source", "match_method",
        "candidate_route", "type_status", "risk_flags",
        "previous_decisions_json", "source_file",
    ]
)

write(
    "06b_unlinked_poc_evidence.csv",
    unlinked,
    [
        "source_qid", "property", "target_qid",
        "source_terms", "target_terms", "audit_status",
        "reason", "evidence_json",
    ]
)

report = {
    "relations": len(relations),
    "unique_relation_ids": len({
        r["relation_id"] for r in relations
    }),
    "candidate_relations": sum(
        r["candidate_status"] == "CANDIDATE"
        for r in relations
    ),
    "accepted_relations": 0,
    "evidence_rows": len(evidence),
    "evidence_types": dict(Counter(
        r["evidence_type"] for r in evidence
    )),
    "evidence_statuses": dict(Counter(
        r["evidence_status"] for r in evidence
    )),
    "poc": dict(poc_stats),
    "qid_rows": len(qid_rows),
    "qid_stats": dict(qid_stats),
    "qid_with_previous_decisions": sum(
        r["previous_decisions_json"] != "[]"
        for r in qid_rows
    ),
    "relation_type_unset": sum(
        not r["relation_type"] for r in relations
    ),
    "llm_calls": 0,
    "original_files_modified": False,
}

(OUT / "06b_report.json").write_text(
    json.dumps(report, ensure_ascii=False, indent=2),
    encoding="utf-8",
)

print(json.dumps(report, ensure_ascii=False, indent=2))
