import csv
import json
import re
import unicodedata

from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]

V3 = ROOT / "exploration_v3"

WIKI_DIR = (
    V3
    / "experiments/keyword_relations/results/wikidata_full"
)

TOPIC_ROOT = (
    ROOT
    / "data/enrichment/enrichment_v2/embeddings/topics"
)


# ==================================================
# 1. 공통 함수
# ==================================================

def normalize(text):
    text = unicodedata.normalize(
        "NFKC", str(text or "")
    ).casefold()

    return " ".join(text.split())


def language(text):
    if re.search(r"[가-힣]", text):
        return "ko"

    if re.search(r"[a-zA-Z]", text):
        return "en"

    return "other"


def read_csv(path):
    with path.open(
        encoding="utf-8-sig",
        newline="",
    ) as f:
        return list(csv.DictReader(f))


def save_json(path, data):
    path.write_text(
        json.dumps(
            data,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


# ==================================================
# 2. 기존 토픽 및 개념 후보 로드
# ==================================================

def load_inputs():
    snapshots = sorted(
        p for p in TOPIC_ROOT.iterdir()
        if p.is_dir()
        and (
            p / "concept_candidates_v2/candidates.json"
        ).exists()
    )

    if not snapshots:
        raise RuntimeError("B03-2 결과 없음")

    snapshot = snapshots[-1]

    topics = json.loads(
        (snapshot / "topics.json").read_text(
            encoding="utf-8"
        )
    )

    candidates = json.loads(
        (
            snapshot
            / "concept_candidates_v2/candidates.json"
        ).read_text(encoding="utf-8")
    )

    wiki_rows = read_csv(
        WIKI_DIR / "search_candidates.csv"
    )

    return snapshot, topics, candidates, wiki_rows


# ==================================================
# 3. Wikidata 검색 후보 인덱스
# ==================================================

def build_wiki_index(wiki_rows):

    by_term = defaultdict(list)
    by_qid = defaultdict(list)
    by_expression = defaultdict(list)

    for row in wiki_rows:

        term = normalize(row["term"])
        qid = row["qid"]

        if not re.fullmatch(r"Q\d+", qid):
            continue

        label = normalize(row["label"])

        matched_text = normalize(
            row["matched_text"]
        )

        exact_label = bool(
            term and term == label
        )

        exact_match = bool(
            term
            and term == matched_text
            and row["match_type"] in {
                "label", "alias"
            }
        )

        item = {
            **row,
            "exact_label": exact_label,
            "exact_match": exact_match,
            "has_description": bool(
                row["description"].strip()
            ),
        }

        by_term[term].append(item)
        by_qid[qid].append(item)

        expressions = {label}

        if row["match_type"] in {
            "label", "alias"
        }:
            expressions.add(matched_text)

        for expression in expressions:
            if expression:
                by_expression[expression].append(item)

    return by_term, by_qid, by_expression


# ==================================================
# 4. 개념별 QID 후보 분석
# ==================================================

def analyze_concepts(candidates, by_term):

    concept_labels = {}

    for row in candidates:
        concept_labels[row["concept_id"]] = (
            row["concept_label"]
        )

    mappings = {}
    stats = Counter()

    for cid, label in concept_labels.items():

        hits = by_term.get(
            normalize(label), []
        )

        exact_hits = [
            r for r in hits
            if r["exact_label"]
            or r["exact_match"]
        ]

        described_hits = [
            r for r in exact_hits
            if r["has_description"]
        ]

        qids = sorted({
            r["qid"] for r in hits
        })

        exact_qids = sorted({
            r["qid"] for r in exact_hits
        })

        described_qids = sorted({
            r["qid"] for r in described_hits
        })

        if qids:
            stats["with_search_candidate"] += 1

        if exact_qids:
            stats["with_exact_expression"] += 1

        if len(exact_qids) == 1:
            stats["unique_exact_qid"] += 1

        if (
            len(exact_qids) == 1
            and len(described_qids) == 1
        ):
            stats[
                "unique_exact_with_description"
            ] += 1

        if len(exact_qids) > 1:
            stats["ambiguous_exact_qids"] += 1

        mappings[cid] = {
            "concept_id": cid,
            "concept_label": label,
            "language": language(label),
            "search_qids": qids,
            "exact_qids": exact_qids,
            "described_exact_qids": described_qids,
            "search_hits": hits,
            "mapping_verified": False,
        }

    return mappings, stats


# ==================================================
# 5. 동일 토픽 내 QID 중복 후보
# ==================================================

def analyze_shared_qids(
    candidates,
    mappings,
):

    by_topic = defaultdict(list)

    for row in candidates:
        by_topic[row["topic_id"]].append(row)

    shared = []

    for topic_id, rows in by_topic.items():

        for a, b in combinations(rows, 2):

            ma = mappings[a["concept_id"]]
            mb = mappings[b["concept_id"]]

            common = (
                set(ma["exact_qids"])
                & set(mb["exact_qids"])
            )

            if not common:
                continue

            unique_agreement = (
                len(ma["exact_qids"]) == 1
                and len(mb["exact_qids"]) == 1
            )

            described_agreement = (
                unique_agreement
                and bool(
                    common
                    & set(ma["described_exact_qids"])
                    & set(mb["described_exact_qids"])
                )
            )

            cross_language = (
                {ma["language"], mb["language"]}
                == {"ko", "en"}
            )

            shared.append({
                "topic_id": topic_id,
                "topic_name": a["topic_name"],
                "concept_a": a["concept_label"],
                "concept_b": b["concept_label"],
                "concept_id_a": a["concept_id"],
                "concept_id_b": b["concept_id"],
                "tier_a": a["candidate_tier"],
                "tier_b": b["candidate_tier"],
                "shared_qids": sorted(common),
                "cross_language": cross_language,
                "unique_exact_agreement": (
                    unique_agreement
                ),
                "description_available": (
                    described_agreement
                ),
                "mapping_verified": False,
                "status": "REVIEW_REQUIRED",
            })

    return shared


# ==================================================
# 6. Anchor와 Wikidata 표현 비교
# ==================================================

def analyze_anchors(
    topics,
    candidates,
    mappings,
    by_expression,
    by_qid,
):

    concept_ids_by_qid = defaultdict(set)

    for cid, mapping in mappings.items():

        qids = mapping["exact_qids"]

        if len(qids) == 1:
            concept_ids_by_qid[qids[0]].add(cid)

    existing = {
        (r["topic_id"], r["concept_id"]): r
        for r in candidates
    }

    results = []

    for topic in topics:

        for anchor in topic["anchor_concepts"]:

            name = anchor["normalized_name"]

            hits = by_expression.get(
                normalize(name), []
            )

            qids = sorted({
                r["qid"] for r in hits
            })

            if not qids:
                continue

            for qid in qids:

                for cid in sorted(
                    concept_ids_by_qid[qid]
                ):

                    key = (topic["topic_id"], cid)

                    previous = existing.get(key)

                    results.append({
                        "topic_id": topic["topic_id"],
                        "content_id": topic["content_id"],
                        "topic_name": topic["original_name"],
                        "context": topic["context_text"],
                        "anchor": name,
                        "concept_id": cid,
                        "concept_label": (
                            mappings[cid]["concept_label"]
                        ),
                        "qid": qid,
                        "anchor_qid_count": len(qids),
                        "already_candidate": (
                            previous is not None
                        ),
                        "previous_tier": (
                            previous["candidate_tier"]
                            if previous else None
                        ),
                        "previous_methods": (
                            previous["methods"]
                            if previous else []
                        ),
                        "matched_wiki_rows": [
                            r for r in hits
                            if r["qid"] == qid
                        ],
                        "descriptions": sorted({
                            r["description"]
                            for r in by_qid[qid]
                            if r["description"].strip()
                        }),
                        "mapping_verified": False,
                        "status": "REVIEW_REQUIRED",
                    })

    return results


# ==================================================
# 7. 기존 상세 정보 파일 구조 확인
# ==================================================

def inspect_previous_files():

    paths = [
        V3 / "staging/entity/05_wikidata_cache.jsonl",

        V3 / "staging/entity/05_wikidata_validated.csv",

        V3 / "01_dictionary/output/"
             "05f_qid_candidate_details.csv",

        V3 / "01_dictionary/output/relation_06/"
             "dict_concept_qid.csv",

        V3 / "staging/poc_entity/"
             "08_qid_keyword_groups.csv",

        V3 / "staging/poc_entity/"
             "19_top_relation_qid_review.csv",

        V3 / "experiments/keyword_relations/results/"
             "09_relation_evaluation/"
             "09_6_wikidata_relation_audit/"
             "wikidata_evidence_review.csv",
    ]

    inventory = []

    for path in paths:

        if not path.exists():
            continue

        item = {
            "path": str(path.relative_to(ROOT)),
            "size_bytes": path.stat().st_size,
        }

        if path.suffix == ".csv":

            with path.open(
                encoding="utf-8-sig",
                newline="",
            ) as f:

                reader = csv.DictReader(f)

                item["columns"] = reader.fieldnames

                item["sample"] = next(
                    reader, None
                )

        else:

            with path.open(
                encoding="utf-8-sig"
            ) as f:

                first = json.loads(f.readline())

                item["top_level_keys"] = list(first)

                item["sample"] = first

        inventory.append(item)

    return inventory


# ==================================================
# 8. 실행 및 결과 저장
# ==================================================

def main():

    (
        snapshot,
        topics,
        candidates,
        wiki_rows,
    ) = load_inputs()

    (
        by_term,
        by_qid,
        by_expression,
    ) = build_wiki_index(wiki_rows)

    mappings, mapping_stats = analyze_concepts(
        candidates,
        by_term,
    )

    shared = analyze_shared_qids(
        candidates,
        mappings,
    )

    anchors = analyze_anchors(
        topics,
        candidates,
        mappings,
        by_expression,
        by_qid,
    )

    inventory = inspect_previous_files()

    anchor_pairs = {
        (r["topic_id"], r["concept_id"])
        for r in anchors
    }

    new_pairs = {
        (r["topic_id"], r["concept_id"])
        for r in anchors
        if not r["already_candidate"]
    }

    recovered_pairs = {
        (r["topic_id"], r["concept_id"])
        for r in anchors
        if r["previous_tier"] == "BELOW_THRESHOLD"
    }

    summary = {
        "snapshot": snapshot.name,
        "topic_count": len(topics),
        "candidate_count": len(candidates),

        "wiki_search_rows": len(wiki_rows),
        "wiki_unique_qids": len(by_qid),

        "candidate_unique_concepts": len(mappings),
        "concept_mapping_stats": dict(mapping_stats),

        "candidate_rows_with_qid": sum(
            bool(
                mappings[r["concept_id"]]["search_qids"]
            )
            for r in candidates
        ),

        "shared_qid_rows": len(shared),

        "shared_qid_topics": len({
            r["topic_id"] for r in shared
        }),

        "shared_qid_cross_language": sum(
            r["cross_language"] for r in shared
        ),

        "shared_qid_unique_exact": sum(
            r["unique_exact_agreement"]
            for r in shared
        ),

        "shared_qid_unique_exact_with_description": sum(
            r["description_available"]
            for r in shared
        ),

        "anchor_qid_evidence_rows": len(anchors),
        "anchor_qid_unique_pairs": len(anchor_pairs),

        "anchor_new_candidate_pairs": len(new_pairs),

        "anchor_below_threshold_pairs": (
            len(recovered_pairs)
        ),

        "previous_metadata_files": len(inventory),

        "mapping_verified": False,
        "published": False,
    }

    output = snapshot / "wikidata_support_v1"

    output.mkdir(exist_ok=False)

    save_json(
        output / "concept_qid_candidates.json",
        list(mappings.values()),
    )

    save_json(
        output / "shared_qid_candidates.json",
        shared,
    )

    save_json(
        output / "anchor_qid_candidates.json",
        anchors,
    )

    save_json(
        output / "previous_data_inventory.json",
        inventory,
    )

    save_json(
        output / "summary.json",
        summary,
    )

    print("\n=== QID 분석 결과 ===")

    print(json.dumps(
        summary,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n=== 기존 상세 데이터 구조 ===")

    for item in inventory:

        print("\n파일:", item["path"])

        print(
            "필드:",
            item.get(
                "columns",
                item.get("top_level_keys"),
            ),
        )

    print("\n저장:", output)

    print("DB 변경 없음")
    print("외부 API 호출 없음")
    print("LLM 호출 없음")
    print("QID 자동 확정 없음")
    print("개념 자동 통합 없음")


if __name__ == "__main__":
    main()