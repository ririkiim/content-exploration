import argparse
import csv
import json
import unicodedata
from pathlib import Path
from collections import Counter, defaultdict
from getpass import getpass

import psycopg
from psycopg import sql

HERE = Path(__file__).resolve().parent
POLICY = json.loads((HERE / "policy.json").read_text())
LEGACY = json.loads(
    (HERE.parent / "identity_exploration_policy_v1.json").read_text()
)

def norm(s):
    return unicodedata.normalize(
        "NFKC", s or ""
    ).strip().casefold()

def yes(v):
    return str(v).lower() in {"true", "t", "1"}

def write_tsv(path, rows, fields):
    with path.open("w") as f:
        w = csv.DictWriter(
            f, fieldnames=fields, delimiter="\t"
        )
        w.writeheader()
        w.writerows(rows)

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--prepared", required=True, type=Path)
    args = p.parse_args()

    with (args.prepared / "all_candidates.tsv").open() as f:
        rows = list(csv.DictReader(f, delimiter="\t"))

    manifest = json.loads(
        (args.prepared / "manifest.json").read_text()
    )

    with psycopg.connect(
        host="127.0.0.1",
        port=5433,
        dbname="content_exploration",
        user="root",
        password=getpass("로컬 DB password: "),
        options="-c default_transaction_read_only=on"
    ) as conn:

        mapping = dict(conn.execute("""
            SELECT concept_id, canonical_concept_id
            FROM dictionary_quality_v1.active_mapping
        """).fetchall())

        releases = {
            r[0] for r in conn.execute("""
                SELECT DISTINCT release_id
                FROM dictionary_quality_v1.active_mapping
            """)
        }

        assert releases == {manifest["parent_release"]}

        def canonical(cid):
            seen = set()
            while cid in mapping and mapping[cid] != cid:
                if cid in seen:
                    raise ValueError("Canonical cycle")
                seen.add(cid)
                cid = mapping[cid]
            return cid

        columns = {
            r[0] for r in conn.execute("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'dictionary_v2'
                  AND table_name = 'concept'
            """)
        }

        label_col = next((
            c for c in (
                "canonical_label", "label",
                "concept_label", "display_label",
                "canonical_term", "term", "name"
            ) if c in columns
        ), None)

        if not label_col:
            raise RuntimeError(
                f"Concept label column 확인 필요: {sorted(columns)}"
            )

        concepts = conn.execute(
            sql.SQL(
                "SELECT concept_id, {} "
                "FROM dictionary_v2.concept"
            ).format(sql.Identifier(label_col))
        ).fetchall()

        exact_qids = defaultdict(set)

        for term, matched, label, qid in conn.execute("""
            SELECT s.source_term, c.matched_text,
                   c.wikidata_label, c.qid
            FROM dictionary_v2.wikidata_search_status s
            JOIN dictionary_v2.wikidata_search_candidate c
              USING (source_term_id)
            WHERE c.qid IS NOT NULL
        """):
            n = norm(term)
            if n and n in {norm(matched), norm(label)}:
                exact_qids[n].add(qid)

    labels = defaultdict(set)

    for cid, label in concepts:
        if norm(label):
            labels[norm(label)].add(canonical(cid))

    duplicate = {
        label: ids for label, ids in labels.items()
        if len(ids) > 1
    }

    ambiguous_qid = {
        label: ids for label, ids in exact_qids.items()
        if len(ids) > 1 and label in labels
    }

    known = {
        norm(x) for x in (
            LEGACY["hold_labels"]
            + POLICY["ambiguous_labels"]
        )
    }

    # 동일 표현과 QID 위험 목록은 관계 큐와 별도로 보존
    inventory = []

    for label in sorted(
        set(duplicate) | set(ambiguous_qid)
        | (known & set(labels))
    ):
        risks = []

        if label in duplicate:
            risks.append("DUPLICATE_LABEL")
        if label in ambiguous_qid:
            risks.append("AMBIGUOUS_QID")
        if label in known:
            risks.append("KNOWN_AMBIGUITY")

        inventory.append({
            "label": label,
            "canonical_ids": "|".join(sorted(labels[label])),
            "exact_qid_candidates": "|".join(
                sorted(exact_qids[label])
            ),
            "risks": "|".join(risks)
        })

    selected = []
    counts = Counter()
    covered = set()

    for r in rows:
        x, y = norm(r["label_a"]), norm(r["label_b"])
        risks = []

        if r["canonical_a"] == r["canonical_b"]:
            continue

        if x in duplicate or y in duplicate:
            risks.append("DUPLICATE_LABEL")

        if x in ambiguous_qid or y in ambiguous_qid:
            risks.append("AMBIGUOUS_QID")

        if x in known or y in known or yes(r["policy_hold"]):
            risks.append("KNOWN_AMBIGUITY")

        if r["route"] in {"LLM_GROUP", "HOLD_CONFLICT"}:
            risks.append("MULTI_CONCEPT")

        if (
            r["review_group"] == "CROSS_SCRIPT"
            and yes(r["supported"])
        ):
            risks.append("CROSS_LANGUAGE")

        if not risks:
            continue

        covered.update((x, y))

        r["risk_types"] = "|".join(risks)

        if r["route"] in {"HOLD_POLICY", "HOLD_CONFLICT"}:
            r["next_action"] = "HOLD_CONTEXT_REVIEW"
        elif any(k in risks for k in (
            "DUPLICATE_LABEL", "AMBIGUOUS_QID",
            "KNOWN_AMBIGUITY"
        )):
            r["next_action"] = "CONTEXT_REVIEW"
        elif "MULTI_CONCEPT" in risks:
            r["next_action"] = "GROUP_REVIEW"
        elif r["route"] == "AUTO_CANDIDATE":
            r["next_action"] = "AUTO_CANDIDATE"
        else:
            r["next_action"] = "PAIR_REVIEW"

        selected.append(r)
        counts.update(risks)

    for r in inventory:
        r["covered_by_existing_queue"] = (
            r["label"] in covered
        )

    out = args.prepared / "risk_screening"
    out.mkdir(exist_ok=False)

    write_tsv(
        out / "label_risks.tsv",
        inventory,
        [
            "label", "canonical_ids",
            "exact_qid_candidates", "risks",
            "covered_by_existing_queue"
        ]
    )

    write_tsv(
        out / "relation_risks.tsv",
        selected,
        list(selected[0]) if selected else [
            *rows[0], "risk_types", "next_action"
        ]
    )

    print("=== 현재 개념 사전 상태 ===")
    print("원본 개념:", len(concepts))
    print("Canonical 개념:", len({
        canonical(cid) for cid, _ in concepts
    }))
    print("기존 매핑:", len(mapping))
    print("라벨 컬럼:", label_col)

    print("\n=== 라벨 기반 위험 탐지 ===")
    print("동일 라벨 / 복수 Canonical:", len(duplicate))
    print("복수 정확 라벨 QID 후보:", len(ambiguous_qid))
    print("전체 위험 표현:", len(inventory))
    print("기존 큐 미포함 위험 표현:", sum(
        not r["covered_by_existing_queue"]
        for r in inventory
    ))

    print("\n=== 기존 3835건 중 위험 관계 ===")
    print("선별:", len(selected))
    print("제외:", len(rows) - len(selected))

    for k, v in counts.most_common():
        print(k, v)

    print("\n=== 다음 처리 유형 ===")
    for k, v in Counter(
        r["next_action"] for r in selected
    ).most_common():
        print(k, v)

    print("\n=== 동일 라벨 / 복수 Canonical 예시 ===")
    for label, ids in sorted(
        duplicate.items(),
        key=lambda x: -len(x[1])
    )[:10]:
        print(label, "| Canonical:", len(ids))

    print("\n저장:", out)
    print("DB 변경: 없음 / LLM 호출: 0")

if __name__ == "__main__":
    main()
