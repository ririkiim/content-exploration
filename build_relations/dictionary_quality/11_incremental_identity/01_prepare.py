import argparse
import csv
import json
import tempfile
import unicodedata
from collections import Counter, defaultdict
from getpass import getpass
from pathlib import Path

import psycopg

HERE = Path(__file__).resolve().parent
POLICY = json.loads((HERE / "policy.json").read_text())
LEGACY = json.loads(
    (HERE.parent / "identity_exploration_policy_v1.json").read_text()
)

def norm(s):
    return unicodedata.normalize("NFKC", s).strip().casefold()

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()

    with args.input.open() as f:
        rows = list(csv.DictReader(f))

    assert rows, "검토 대상 없음"
    assert len({r["review_id"] for r in rows}) == len(rows)

    hold_labels = {
        norm(x) for x in LEGACY["hold_labels"]
    }
    hold_pairs = {
        frozenset(map(norm, p))
        for p in LEGACY["hold_pairs"]
    }
    ambiguous = {
        norm(x) for x in POLICY["ambiguous_labels"]
    }

    qids = defaultdict(set)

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

        releases = conn.execute("""
            SELECT DISTINCT release_id
            FROM dictionary_quality_v1.active_mapping
        """).fetchall()

        assert len(releases) == 1
        parent = releases[0][0]

        def canonical(cid):
            seen = set()
            while cid in mapping and mapping[cid] != cid:
                if cid in seen:
                    raise ValueError("Canonical cycle: " + cid)
                seen.add(cid)
                cid = mapping[cid]
            return cid

        members = defaultdict(set)
        for cid in mapping:
            root = canonical(cid)
            members[root].update((cid, root))

        ids = {
            r[col] for r in rows for col in ("a", "b")
        }
        ids.update(canonical(cid) for cid in list(ids))
        keys = ["concept:" + cid for cid in sorted(ids)]

        degree = dict(conn.execute("""
            SELECT target_key, COUNT(DISTINCT source_key)
            FROM service_api_v1.semantic_edge
            WHERE edge_group = 'CONTENT_CONCEPT'
              AND target_key COLLATE "C" = ANY(%s::text[])
            GROUP BY target_key
        """, (keys,)).fetchall())

        for label, qid in conn.execute("""
            SELECT s.source_term, c.qid
            FROM dictionary_v2.wikidata_search_status s
            JOIN dictionary_v2.wikidata_search_candidate c
              USING (source_term_id)
            WHERE c.qid IS NOT NULL
        """):
            if label:
                qids[norm(label)].add(qid)

    adj = defaultdict(set)

    for r in rows:
        a, b = r["a"], r["b"]
        ca, cb = canonical(a), canonical(b)
        x, y = norm(r["label_a"]), norm(r["label_b"])

        jina = float(r["jina"] or 0)
        mutual = r["mutual"] == "t"
        direct = r["luna_label"] == "DIRECT"
        shared = qids[x] & qids[y]

        held = (
            x in hold_labels or y in hold_labels
            or frozenset((x, y)) in hold_pairs
        )

        evidence_ok = (
            (mutual or not POLICY["require_mutual"])
            and (direct or not POLICY["require_direct"])
        )

        supported = evidence_ok and (
            jina >= POLICY["llm_jina_min"]
            or (
                bool(shared)
                and jina >= POLICY["qid_supported_jina_min"]
            )
        )

        conflict = (
            ca != cb
            and a in mapping
            and b in mapping
        )

        da = degree.get("concept:" + ca, 0)
        db = degree.get("concept:" + cb, 0)

        r.update(
            canonical_a=ca,
            canonical_b=cb,
            shared_qids="|".join(sorted(shared)),
            df_a=da,
            df_b=db,
            policy_hold=held,
            ambiguous=x in ambiguous or y in ambiguous,
            supported=supported,
            group_conflict=conflict,
        )

        if ca != cb and supported and not held and not conflict:
            adj[ca].add(cb)
            adj[cb].add(ca)

    components = {}

    for root in adj:
        if root in components:
            continue
        seen, stack = set(), [root]

        while stack:
            k = stack.pop()
            if k in seen:
                continue
            seen.add(k)
            stack.extend(adj[k] - seen)

        component = tuple(sorted(seen))
        for k in component:
            components[k] = component

    counts = Counter()

    for r in rows:
        a, b = r["canonical_a"], r["canonical_b"]
        da, db = r["df_a"], r["df_b"]
        jina = float(r["jina"] or 0)

        component = set(components.get(a, (a,)))
        component.update(components.get(b, (b,)))

        expanded = set(component)
        for root in component:
            expanded.update(members.get(root, (root,)))

        if r["policy_hold"]:
            route = "HOLD_POLICY"
        elif a == b:
            route = "ALREADY_MAPPED"
        elif r["group_conflict"]:
            route = "HOLD_CONFLICT"
        elif r["supported"]:
            if len(expanded) > 2:
                route = "LLM_GROUP"
            elif (
                jina >= POLICY["auto_candidate_jina_min"]
                and not r["ambiguous"]
            ):
                route = "AUTO_CANDIDATE"
            else:
                route = "LLM_PAIR"
        elif (
            min(da, db) <= POLICY["sparse_max_df"]
            and max(da, db)
                >= POLICY["connectivity_review_min_df"]
        ):
            route = "LLM_CONNECTIVITY"
        else:
            route = "KEEP_RELATED"

        r.update(
            route=route,
            component_size=len(expanded),
            component_key="|".join(sorted(component)),
            component_members="|".join(sorted(expanded))
        )
        counts[route] += 1

    args.output.mkdir(parents=True, exist_ok=True)
    out = Path(tempfile.mkdtemp(
        prefix="prepare_", dir=args.output
    ))

    fields = list(rows[0])

    for name, selected in [
        ("all_candidates", rows),
        *[
            (route.lower(), [
                r for r in rows if r["route"] == route
            ])
            for route in sorted(counts)
        ]
    ]:
        with (out / f"{name}.tsv").open("w") as f:
            w = csv.DictWriter(
                f, fieldnames=fields, delimiter="\t"
            )
            w.writeheader()
            w.writerows(selected)

    manifest = {
        "policy_version": POLICY["policy_version"],
        "parent_release": parent,
        "input": str(args.input),
        "total": len(rows),
        "routes": dict(counts),
        "db_changed": False,
        "llm_calls": 0
    }

    (out / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2)
    )

    print("\n=== 자동화 후보 분류 결과 ===")
    print("부모 Release:", parent)
    print("전체:", len(rows))

    for route, count in sorted(counts.items()):
        print(route, count)

    print("LLM 검토 대상:",
          sum(v for k, v in counts.items()
              if k.startswith("LLM_")))
    print("저장:", out)
    print("DB 변경: 없음 / LLM 호출: 0")

if __name__ == "__main__":
    main()
