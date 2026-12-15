
import os
import json
import re
import hashlib
import tempfile
import unicodedata

from pathlib import Path
from collections import Counter, defaultdict

import psycopg
import numpy as np

from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[2]

load_dotenv(ROOT / ".env")

BASE = ROOT / "data/wikidata_v2/processed"

INDEX = BASE / "entity_index_v1"

MAPPING = BASE / "mapping_candidates_v1"

OUT = BASE / "mapping_audit_v1"

SNAPSHOT_ID = "20261126T112015675981Z"

NPZ = (
    ROOT / "data/enrichment/enrichment_v2"
    / "embeddings/topics"
    / SNAPSHOT_ID
    / "topic_embeddings.npz"
)

B03_RUN_ID = 1
B03_POLICY_ID = 2


# ==================================================
# 1. 명확한 P31 유형만 우선 분류
# ==================================================

P31_RULES = {
    "Q5": "PERSON",
    "Q11424": "WORK",
    "Q5398426": "WORK",
    "Q7725634": "WORK",
    "Q7889": "WORK",
    "Q482994": "WORK",
    "Q13442814": "WORK",
    "Q202444": "NAME",
    "Q4167410": "DISAMBIGUATION",
}

# WORK/PERSON은 삭제하지 않는다.
# 별도의 개체 식별 대상으로 분리한다.
# 미분류 P31은 허용으로 간주하지 않는다.


def normalize(value):
    return " ".join(
        unicodedata.normalize(
            "NFC", value
        ).split()
    ).casefold()


def sha256_file(path):
    h = hashlib.sha256()

    with path.open("rb") as f:
        for chunk in iter(
            lambda: f.read(1024 * 1024), b""
        ):
            h.update(chunk)

    return h.hexdigest()


def read_json(path):
    return json.loads(
        path.read_text(encoding="utf-8")
    )


def read_jsonl(path):
    with path.open(encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def write_jsonl(path, rows):
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(
                json.dumps(
                    row,
                    ensure_ascii=False,
                    allow_nan=False,
                ) + "\n"
            )


def verify_directory(path):
    summary = read_json(
        path / "summary.json"
    )

    for name, expected in (
        summary["output_sha256"].items()
    ):
        if sha256_file(path / name) != expected:
            raise RuntimeError(
                f"파일 해시 불일치: {name}"
            )

    return summary


def language_group(text):
    ko = bool(re.search(r"[가-힣ㄱ-ㅎㅏ-ㅣ]", text))
    en = bool(re.search(r"[A-Za-z]", text))

    if ko and en:
        return "MIXED"

    if ko:
        return "KO"

    if en:
        return "LATIN"

    return "OTHER"


def route_entity(profile, request_map):
    p31 = {
        request_map.get(qid, qid)
        for qid in profile["p31"]
    }

    if not p31:
        return "TYPE_MISSING"

    routes = {
        P31_RULES[qid]
        for qid in p31
        if qid in P31_RULES
    }

    if "DISAMBIGUATION" in routes:
        return "DISAMBIGUATION"

    if len(routes) > 1:
        return "TYPE_CONFLICT"

    if routes:
        return next(iter(routes))

    return "OTHER_TYPED"


# ==================================================
# 2. DB 기준 데이터 로딩
# ==================================================

def load_db():

    db_terms = defaultdict(list)
    term_concepts = defaultdict(list)
    roles = defaultdict(set)

    concept_df = {}

    with psycopg.connect(
        os.environ["ENRICHMENT_DB_DSN"]
    ) as conn:

        with conn.cursor() as cur:

            cur.execute("""
                SET TRANSACTION ISOLATION LEVEL
                REPEATABLE READ
            """)

            cur.execute(
                "SET TRANSACTION READ ONLY"
            )

            cur.execute("""
                SET LOCAL statement_timeout = '120s'
            """)

            cur.execute("""
                SELECT term_id, normalized_term
                FROM dictionary_v2.term
            """)

            for tid, term in cur.fetchall():

                db_terms[normalize(term)].append({
                    "term_id": str(tid),
                    "normalized_term": term,
                })

            cur.execute("""
                SELECT
                    term_id,
                    concept_id,
                    mapping_method,
                    mapping_status
                FROM dictionary_v2.term_concept
            """)

            for tid, cid, method, status in cur.fetchall():

                term_concepts[str(tid)].append({
                    "concept_id": str(cid),
                    "mapping_method": method,
                    "mapping_status": status,
                })

            cur.execute("""
                SELECT concept_id, search_role
                FROM dictionary_v2.concept_role_v2
            """)

            for cid, role in cur.fetchall():
                roles[str(cid)].add(role)

            cur.execute("""
                SELECT
                    concept_id,
                    COUNT(DISTINCT content_id)
                FROM dictionary_v2.content_concept_v1
                GROUP BY concept_id
            """)

            concept_df = {
                str(cid): int(df)
                for cid, df in cur.fetchall()
            }

            # B03 기준 스냅샷 확인

            cur.execute("""
                SELECT snapshot_id, role_version
                FROM enrichment.concept_link_run
                WHERE run_id = %s
            """, (B03_RUN_ID,))

            run = cur.fetchone()

            if not run or run[0] != SNAPSHOT_ID:
                raise RuntimeError(
                    "B03 스냅샷 불일치"
                )

            print("B03 role version:", run[1])

            # 기존 B03 잠정 채택 관계

            cur.execute("""
                SELECT
                    c.topic_id,
                    c.concept_id
                FROM enrichment.concept_link_decision d
                JOIN enrichment.topic_concept_candidate c
                  ON c.candidate_id = d.candidate_id
                WHERE d.policy_id = %s
                  AND d.evidence_run_id = %s
                  AND d.status = 'ACCEPTED'
            """, (
                B03_POLICY_ID,
                B03_RUN_ID,
            ))

            accepted = {
                (int(tid), str(cid))
                for tid, cid in cur.fetchall()
            }

            # B03에서 이미 발견했던 전체 후보

            cur.execute("""
                SELECT DISTINCT
                    c.topic_id,
                    c.concept_id
                FROM enrichment.topic_concept_candidate c
                JOIN enrichment.topic_concept_evidence e
                  ON e.candidate_id = c.candidate_id
                WHERE e.run_id = %s
            """, (B03_RUN_ID,))

            existing_candidates = {
                (int(tid), str(cid))
                for tid, cid in cur.fetchall()
            }

    if len(accepted) != 778:
        raise RuntimeError(
            "기존 B03 채택 수 변경 감지"
        )

    if len(existing_candidates) != 19367:
        raise RuntimeError(
            "기존 B03 후보 수 불일치"
        )

    accepted_topics = {
        tid for tid, cid in accepted
    }

    if len(accepted_topics) != 610:
        raise RuntimeError(
            "B03 연결 토픽 수 불일치"
        )

    return (
        db_terms,
        term_concepts,
        roles,
        concept_df,
        accepted,
        existing_candidates,
    )


# ==================================================
# 3. 검색 CSV의 term_id 매핑 보정
# ==================================================

def audit_term_ids(
    terms,
    db_terms,
    term_concepts,
):

    output = []
    stats = Counter()

    for term in terms:

        key = normalize(term["surface"])

        matches = db_terms.get(key, [])

        if not matches:
            status = "NOT_FOUND"

        elif len(matches) > 1:
            status = "AMBIGUOUS"

        else:
            status = "UNIQUE"

        mappings = []

        if status == "UNIQUE":

            mappings = term_concepts.get(
                matches[0]["term_id"], []
            )

        stats[status] += 1

        if mappings:
            stats["CONCEPT_MAPPING_FOUND"] += 1

        output.append({
            "search_term_id": term["source_id"],

            "surface": term["surface"],

            "db_term_matches": matches,

            "id_mapping_status": status,

            "existing_concept_mappings": mappings,

            "previous_search_status": (
                term["previous_search_status"]
            ),
        })

    return output, dict(stats)


# ==================================================
# 4. P31 유형별 후보 분포
# ==================================================

def build_p31_inventory(
    source_sets,
    profiles,
    request_map,
):

    inventory = defaultdict(
        lambda: {
            "qids": set(),
            "counts": Counter(),
            "examples": set(),
        }
    )

    route_stats = defaultdict(Counter)

    for kind, rows in source_sets.items():

        for row in rows:

            for candidate in row["candidates"]:

                qid = candidate["qid"]

                profile = profiles[qid]

                route = route_entity(
                    profile, request_map
                )

                route_stats[kind][route] += 1

                types = {
                    request_map.get(p, p)
                    for p in profile["p31"]
                }

                if not types:
                    types = {"MISSING"}

                for p31 in types:

                    item = inventory[p31]

                    item["qids"].add(qid)

                    item["counts"][kind] += 1

                    item["examples"].add(
                        row["surface"]
                    )

    result = []

    for p31, data in inventory.items():

        profile = profiles.get(p31, {})

        result.append({
            "p31": p31,

            "labels": profile.get(
                "labels", {}
            ),

            "descriptions": profile.get(
                "descriptions", {}
            ),

            "unique_qid_count": len(
                data["qids"]
            ),

            "candidate_pair_counts": dict(
                data["counts"]
            ),

            "initial_rule": P31_RULES.get(
                p31, "UNCLASSIFIED"
            ),

            "examples": sorted(
                data["examples"]
            )[:10],
        })

    result.sort(
        key=lambda row: (
            -row["unique_qid_count"],
            row["p31"],
        )
    )

    return result, {
        kind: dict(counts)
        for kind, counts in route_stats.items()
    }


# ==================================================
# 5. 동일 QID를 공유하는 개념 그룹
# ==================================================

def build_concept_groups(
    concepts,
    roles,
    concept_df,
    profiles,
    request_map,
):

    by_qid = defaultdict(list)

    for row in concepts:

        cid = row["source_id"]

        if cid not in roles:
            raise RuntimeError(
                f"v2 역할 누락: {cid}"
            )

        for candidate in row["candidates"]:

            if not candidate["exact_name_match"]:
                continue

            qid = candidate["qid"]

            by_qid[qid].append({
                "concept_id": cid,
                "surface": row["surface"],
                "normalized_surface": (
                    row["normalized_surface"]
                ),
                "language_group": language_group(
                    row["surface"]
                ),

                "search_roles": sorted(
                    roles[cid]
                ),

                "content_df": concept_df.get(
                    cid, 0
                ),

                "exact_qid_count": (
                    row["exact_qid_count"]
                ),

                "evidence": candidate["evidence"],

                "risk_flags": (
                    candidate["risk_flags"]
                ),
            })

    groups = []

    for qid, members in sorted(
        by_qid.items()
    ):

        if len(members) < 2:
            continue

        languages = {
            m["language_group"]
            for m in members
        }

        topic_members = [
            m for m in members
            if m["search_roles"] == ["TOPIC"]
        ]

        topic_languages = {
            m["language_group"]
            for m in topic_members
        }

        groups.append({
            "qid": qid,

            "entity_route": route_entity(
                profiles[qid],
                request_map,
            ),

            "labels": profiles[qid]["labels"],

            "descriptions": (
                profiles[qid]["descriptions"]
            ),

            "member_count": len(members),

            "topic_member_count": len(
                topic_members
            ),

            "cross_language": (
                "KO" in languages
                and "LATIN" in languages
            ),

            "topic_cross_language": (
                "KO" in topic_languages
                and "LATIN" in topic_languages
            ),

            "ambiguous_member_count": sum(
                m["exact_qid_count"] > 1
                for m in members
            ),

            "members": members,

            "status": "CANDIDATE_ONLY",
        })

    return groups, by_qid


# ==================================================
# 6. Anchor → QID → Concept
# ==================================================

def build_anchor_bridges(
    anchors,
    by_qid,
    profiles,
    request_map,
    accepted,
    existing_candidates,
):

    bridges = defaultdict(list)

    anchor_concept_pairs = set()

    different_name_pairs = set()

    for anchor in anchors:

        tid = int(anchor["topic_id"])

        for candidate in anchor["candidates"]:

            if not candidate["exact_name_match"]:
                continue

            qid = candidate["qid"]

            for concept in by_qid.get(qid, []):

                cid = concept["concept_id"]

                # 전체 역할 기준 집계와 TOPIC 기준
                # 집계를 혼동하지 않도록 기록

                anchor_concept_pairs.add(
                    (anchor["source_id"], cid)
                )

                different = (
                    anchor["normalized_surface"]
                    != concept["normalized_surface"]
                )

                if different:

                    different_name_pairs.add(
                        (anchor["source_id"], cid)
                    )

                bridges[(tid, cid)].append({

                    "anchor_id": anchor["source_id"],

                    "anchor_surface": anchor["surface"],

                    "concept_surface": (
                        concept["surface"]
                    ),

                    "search_roles": (
                        concept["search_roles"]
                    ),

                    "qid": qid,

                    "different_name": different,

                    "anchor_exact_qid_count": (
                        anchor["exact_qid_count"]
                    ),

                    "concept_exact_qid_count": (
                        concept["exact_qid_count"]
                    ),

                    "anchor_evidence": (
                        candidate["evidence"]
                    ),

                    "concept_evidence": (
                        concept["evidence"]
                    ),

                    "entity_route": route_entity(
                        profiles[qid],
                        request_map,
                    ),
                })

    connected_topics = {
        tid for tid, cid in accepted
    }

    result = []

    for (tid, cid), evidence in sorted(
        bridges.items()
    ):

        topic_evidence = [
            e for e in evidence
            if e["search_roles"] == ["TOPIC"]
        ]

        different = [
            e for e in topic_evidence
            if e["different_name"]
        ]

        anchor_unique = [
            e for e in different
            if e["anchor_exact_qid_count"] == 1
        ]

        both_unique = [
            e for e in anchor_unique
            if e["concept_exact_qid_count"] == 1
        ]

        result.append({

            "topic_id": tid,

            "concept_id": cid,

            "topic_role_eligible": bool(
                topic_evidence
            ),

            "has_different_name_support": bool(
                different
            ),

            "has_same_name_support": any(
                not e["different_name"]
                for e in topic_evidence
            ),

            "has_unique_anchor_support": bool(
                anchor_unique
            ),

            "has_both_unique_support": bool(
                both_unique
            ),

            "already_b03_candidate": (
                (tid, cid) in existing_candidates
            ),

            "already_b03_accepted": (
                (tid, cid) in accepted
            ),

            "previously_connected_topic": (
                tid in connected_topics
            ),

            "evidence": evidence,

            "status": "CANDIDATE_ONLY",
        })

    counts = {

        "anchor_concept_pairs_all_roles": len(
            anchor_concept_pairs
        ),

        "different_name_anchor_concept_pairs_all_roles": len(
            different_name_pairs
        ),

        "topic_concept_pairs_all_roles": len(
            result
        ),
    }

    return result, counts


def summarize_bridges(rows):

    topic = [
        r for r in rows
        if r["topic_role_eligible"]
    ]

    different = [
        r for r in topic
        if r["has_different_name_support"]
    ]

    different_only = [
        r for r in different
        if not r["has_same_name_support"]
    ]

    anchor_unique = [
        r for r in different
        if r["has_unique_anchor_support"]
    ]

    both_unique = [
        r for r in different
        if r["has_both_unique_support"]
    ]

    new = [
        r for r in different
        if not r["already_b03_accepted"]
    ]

    new_unique = [
        r for r in both_unique
        if not r["already_b03_accepted"]
    ]

    def stats(subset):

        return {
            "pair_count": len(subset),

            "topic_count": len({
                r["topic_id"]
                for r in subset
            }),

            "previously_unconnected_topic_count": len({
                r["topic_id"]
                for r in subset
                if not r[
                    "previously_connected_topic"
                ]
            }),

            "not_in_existing_b03_candidates": sum(
                not r["already_b03_candidate"]
                for r in subset
            ),

            "not_in_existing_b03_accepted": sum(
                not r["already_b03_accepted"]
                for r in subset
            ),
        }

    return {
        "all_topic_role": stats(topic),

        "different_name_support": stats(
            different
        ),

        "different_name_only": stats(
            different_only
        ),

        "unique_anchor_support": stats(
            anchor_unique
        ),

        "both_unique_support": stats(
            both_unique
        ),

        "not_previously_accepted": stats(
            new
        ),

        "both_unique_not_previously_accepted": stats(
            new_unique
        ),
    }


# ==================================================
# 7. Main
# ==================================================

def main():

    if OUT.exists():
        raise FileExistsError(
            f"기존 결과 보존: {OUT}"
        )

    index_summary = verify_directory(INDEX)

    mapping_summary = verify_directory(MAPPING)

    index_hash = sha256_file(
        INDEX / "summary.json"
    )

    expected_index_hash = mapping_summary[
        "input_sha256"
    ][str(
        (INDEX / "summary.json").relative_to(ROOT)
    )]

    if index_hash != expected_index_hash:
        raise RuntimeError(
            "W04 사용 인덱스 불일치"
        )

    expected_npz_hash = mapping_summary[
        "input_sha256"
    ][str(NPZ.relative_to(ROOT))]

    if sha256_file(NPZ) != expected_npz_hash:
        raise RuntimeError(
            "토픽 스냅샷 해시 불일치"
        )

    with np.load(
        NPZ, allow_pickle=False
    ) as data:

        snapshot_topics = {
            int(tid)
            for tid in data["topic_ids"].tolist()
        }

    if len(snapshot_topics) != 1905:
        raise RuntimeError(
            "스냅샷 토픽 수 불일치"
        )

    profiles = {
        r["qid"]: r
        for r in read_jsonl(
            INDEX / "entity_profiles.jsonl"
        )
    }

    request_map = {
        r["requested_qid"]: r["canonical_qid"]
        for r in read_jsonl(
            INDEX / "qid_request_map.jsonl"
        )
    }

    source_sets = {

        "term": list(read_jsonl(
            MAPPING / "term_qid_candidates.jsonl"
        )),

        "concept": list(read_jsonl(
            MAPPING / "concept_qid_candidates.jsonl"
        )),

        "anchor": list(read_jsonl(
            MAPPING / "anchor_qid_candidates.jsonl"
        )),
    }

    if not all(
        int(r["topic_id"]) in snapshot_topics
        for r in source_sets["anchor"]
    ):
        raise RuntimeError(
            "Anchor 토픽 소속 불일치"
        )

    print("[PASS] 기존 파일 검증")

    (
        db_terms,
        term_concepts,
        roles,
        concept_df,
        accepted,
        existing_candidates,
    ) = load_db()

    connected_topics = {
        tid for tid, cid in accepted
    }

    if not connected_topics <= snapshot_topics:
        raise RuntimeError(
            "B03 토픽 소속 불일치"
        )

    print("[PASS] 기존 B03 기준 확인")

    term_audit, id_stats = audit_term_ids(
        source_sets["term"],
        db_terms,
        term_concepts,
    )

    p31_inventory, route_stats = (
        build_p31_inventory(
            source_sets,
            profiles,
            request_map,
        )
    )

    groups, by_qid = build_concept_groups(
        source_sets["concept"],
        roles,
        concept_df,
        profiles,
        request_map,
    )

    bridges, bridge_counts = build_anchor_bridges(
        source_sets["anchor"],
        by_qid,
        profiles,
        request_map,
        accepted,
        existing_candidates,
    )

    summary = {

        "audit_version": (
            "wikidata_mapping_audit_v1"
        ),

        "snapshot_id": SNAPSHOT_ID,

        "input_sha256": {
            "entity_index_summary": index_hash,

            "mapping_summary": sha256_file(
                MAPPING / "summary.json"
            ),

            "topic_embeddings": expected_npz_hash,
        },

        "p31_initial_rules": P31_RULES,

        "term_id_mapping": id_stats,

        "role_v2_counts": dict(Counter(
            "|".join(sorted(roles[r["source_id"]]))
            for r in source_sets["concept"]
        )),

        "p31_inventory_count": len(
            p31_inventory
        ),

        "entity_route_counts": route_stats,

        "shared_qid_groups": {

            "group_count": len(groups),

            "unique_concepts": len({
                m["concept_id"]
                for g in groups
                for m in g["members"]
            }),

            "cross_language_groups": sum(
                g["cross_language"]
                for g in groups
            ),

            "topic_cross_language_groups": sum(
                g["topic_cross_language"]
                for g in groups
            ),

            "groups_with_ambiguous_members": sum(
                g["ambiguous_member_count"] > 0
                for g in groups
            ),
        },

        "b03_baseline": {

            "accepted_pairs": len(accepted),

            "existing_candidates": len(
                existing_candidates
            ),

            "connected_topics": len(
                connected_topics
            ),

            "unconnected_topics": len(
                snapshot_topics - connected_topics
            ),
        },

        "anchor_bridge_counts": bridge_counts,

        "anchor_bridge_cohorts": (
            summarize_bridges(bridges)
        ),

        "mapping_validated": False,

        "same_as_created": False,

        "relations_expanded": False,

        "db_changed": False,

        "external_api_called": False,

        "llm_api_called": False,
    }

    temp = Path(tempfile.mkdtemp(
        prefix=".mapping_audit_v1_",
        dir=BASE,
    ))

    outputs = {

        "term_id_audit.jsonl": term_audit,

        "p31_inventory.jsonl": p31_inventory,

        "shared_qid_groups.jsonl": groups,

        "anchor_bridge_candidates.jsonl": bridges,
    }

    for name, rows in outputs.items():

        write_jsonl(temp / name, rows)

    summary["output_sha256"] = {
        name: sha256_file(temp / name)
        for name in outputs
    }

    (temp / "summary.json").write_text(
        json.dumps(
            summary,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        ) + "\n",
        encoding="utf-8",
    )

    temp.rename(OUT)

    print("\n=== Wikidata 후보 분석 완료 ===")

    print(json.dumps(
        summary,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n=== P31 유형 Top 30 ===")

    for row in p31_inventory[:30]:

        print(
            row["p31"],
            row["labels"],
            row["unique_qid_count"],
            row["initial_rule"],
        )

    print("\n저장:", OUT)

    print("DB 변경 없음")
    print("외부 API 호출 없음")
    print("LLM API 호출 없음")


if __name__ == "__main__":
    main()
