import argparse
import csv
import json
import hashlib
from pathlib import Path
from collections import defaultdict, Counter
from getpass import getpass

import psycopg
from psycopg import sql

def read_tsv(path):
    with path.open() as f:
        return list(csv.DictReader(f, delimiter="\t"))

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--prepared", required=True, type=Path)
    args = p.parse_args()

    base = args.prepared / "risk_screening"
    rows = read_tsv(base / "relation_risks.tsv")
    labels = read_tsv(base / "label_risks.tsv")

    jobs = {}
    auto = []
    excluded = Counter()

    def add_job(kind, key, ids, evidence=None):
        k = (kind, key)
        job = jobs.setdefault(k, {
            "kind": kind,
            "concept_ids": set(),
            "evidence": []
        })
        job["concept_ids"].update(ids)
        if evidence:
            job["evidence"].append(evidence)

    for r in rows:
        risks = set(r["risk_types"].split("|"))
        route = r["route"]
        ids = sorted({
            r["canonical_a"], r["canonical_b"]
        })
        key = "|".join(ids)

        evidence = {
            "a": r["a"],
            "b": r["b"],
            "label_a": r["label_a"],
            "label_b": r["label_b"],
            "jina": r["jina"],
            "shared_qids": r["shared_qids"],
            "risks": sorted(risks)
        }

        if route == "HOLD_POLICY":
            add_job("HOLD_CONTEXT", key, ids, evidence)

        elif route == "HOLD_CONFLICT":
            add_job("GROUP_CONFLICT", key, ids, evidence)

        elif "MULTI_CONCEPT" in risks:
            group = r["component_members"].split("|")
            add_job(
                "GROUP",
                r["component_key"],
                group,
                evidence
            )

        elif "KNOWN_AMBIGUITY" in risks:
            add_job("CONTEXT_PAIR", key, ids, evidence)

        elif "CROSS_LANGUAGE" in risks:
            if (
                route == "AUTO_CANDIDATE"
                and "AMBIGUOUS_QID" not in risks
            ):
                auto.append(evidence)
            else:
                add_job("PAIR", key, ids, evidence)

        else:
            excluded["QID_ONLY_OR_LOW_EVIDENCE"] += 1

    for r in labels:
        risks = set(r["risks"].split("|"))
        if risks & {"KNOWN_AMBIGUITY", "DUPLICATE_LABEL"}:
            add_job(
                "CONTEXT_LABEL",
                r["label"],
                r["canonical_ids"].split("|"),
                {
                    "label": r["label"],
                    "qid_candidates": r["exact_qid_candidates"]
                }
            )

    all_ids = sorted({
        cid for j in jobs.values()
        for cid in j["concept_ids"] if cid
    })

    contexts = defaultdict(list)

    with psycopg.connect(
        host="127.0.0.1",
        port=5433,
        dbname="content_exploration",
        user="root",
        password=getpass("로컬 DB password: "),
        options="-c default_transaction_read_only=on"
    ) as conn:

        concept_labels = dict(conn.execute("""
            SELECT concept_id, concept_label
            FROM dictionary_v2.concept
        """).fetchall())

        samples = conn.execute("""
            WITH unique_links AS (
                SELECT DISTINCT target_key, source_key
                FROM service_api_v1.semantic_edge
                WHERE edge_group = 'CONTENT_CONCEPT'
                  AND target_key COLLATE "C" = ANY(%s)
            ),
            ranked AS (
                SELECT *,
                    ROW_NUMBER() OVER (
                        PARTITION BY target_key
                        ORDER BY source_key
                    ) AS rn
                FROM unique_links
            )
            SELECT target_key, source_key
            FROM ranked
            WHERE rn <= 5
        """, (
            ["concept:" + cid for cid in all_ids],
        )).fetchall()

        content_keys = sorted({
            source for _, source in samples
        })

        columns = {
            r[0] for r in conn.execute("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'service_api_v1'
                  AND table_name = 'eligible_node'
            """)
        }

        key_col = next((
            c for c in ("node_key", "key")
            if c in columns
        ), None)

        titles = {}

        if key_col and content_keys:
            query = sql.SQL("""
                SELECT {key}, COALESCE(
                    to_jsonb(n)->>'title',
                    to_jsonb(n)->>'display_label',
                    to_jsonb(n)->>'label',
                    to_jsonb(n)->>'name'
                )
                FROM service_api_v1.eligible_node n
                WHERE {key} = ANY(%s)
            """).format(key=sql.Identifier(key_col))

            titles = dict(conn.execute(
                query, (content_keys,)
            ).fetchall())

        neighbors = defaultdict(list)

        if content_keys:
            for source, target in conn.execute("""
                SELECT DISTINCT source_key, target_key
                FROM service_api_v1.semantic_edge
                WHERE edge_group = 'CONTENT_CONCEPT'
                  AND source_key COLLATE "C" = ANY(%s)
                ORDER BY source_key, target_key
            """, (content_keys,)):
                cid = target.removeprefix("concept:")
                label = concept_labels.get(cid)
                if label:
                    neighbors[source].append((target, label))

        for target, source in samples:
            cid = target.removeprefix("concept:")
            contexts[cid].append({
                "content_key": source,
                "title": titles.get(source),
                "co_keywords": [
                    label for key, label in neighbors[source]
                    if key != target
                ][:12]
            })

    out = args.prepared / "review_jobs"
    out.mkdir(exist_ok=False)

    counts = Counter()

    with (out / "jobs.jsonl").open("w") as f:
        for _, job in sorted(jobs.items()):
            job["concept_ids"] = sorted(job["concept_ids"])

            job["concepts"] = [
                {
                    "concept_id": cid,
                    "label": concept_labels.get(cid),
                    "content_samples": contexts[cid]
                }
                for cid in job["concept_ids"]
            ]

            payload = json.dumps(
                job, ensure_ascii=False, sort_keys=True
            )

            job["job_id"] = hashlib.sha256(
                payload.encode()
            ).hexdigest()[:24]

            counts[job["kind"]] += 1

            f.write(json.dumps(
                job, ensure_ascii=False
            ) + "\n")

    (out / "auto_candidates.json").write_text(
        json.dumps(auto, ensure_ascii=False, indent=2)
    )

    print("=== 실제 검증 작업 큐 ===")
    for kind, n in sorted(counts.items()):
        print(kind, n)

    print("전체 검증 작업:", len(jobs))
    print("자동 승인 후보:", len(auto))
    print("QID 단독 등 제외:", sum(excluded.values()))
    print("문맥 수집 개념:", len(contexts))
    print("작품 제목 확보:", sum(bool(v) for v in titles.values()))
    print("저장:", out)
    print("DB 변경: 없음 / LLM 호출: 0")

if __name__ == "__main__":
    main()
