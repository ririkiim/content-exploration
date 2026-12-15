
import csv
import json
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STAGING = ROOT / "exploration_v3/staging"
OUT = STAGING / "entity"

STATUS = OUT / "02_keyword_match_status.csv"
CANDIDATES = OUT / "03_wikidata_candidates.csv"
RELATIONS = OUT / "06_candidate_relations.csv"

# 21번에서 확인한 실제 매핑 위치
MAPPINGS = STAGING / "poc" / "02_keyword_term_map.csv"

OUTPUT = OUT / "35_all_relation_term_pairs.csv"
REPORT = OUT / "36_all_relation_expansion_report.json"

MAX_CONTENTS_PER_TERM = 100
MAX_PAIRS_PER_EDGE = 20000

META_TERMS = {
    "영화", "작품", "드라마", "도서", "책",
    "film", "movie", "work", "book",
    "human", "person", "organization",
    "사람", "인간", "조직",
}

COLUMNS = [
    "source_staging_id",
    "target_staging_id",
    "source_term",
    "target_term",
    "source_qid",
    "property",
    "target_qid",
    "source_candidate_count",
    "target_candidate_count",
    "mapping_layer",
    "source_content_df",
    "target_content_df",
    "potential_pairs",
    "original_skip_reason",
    "filter_status",
    "filter_reasons",
    "is_hub_or_meta",
    "mapping_status",
    "activation_status",
]


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path, rows, columns):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def main():
    statuses = read_csv(STATUS)
    candidates = read_csv(CANDIDATES)
    relations = read_csv(RELATIONS)
    mappings = read_csv(MAPPINGS)

    term_info = {
        row["staging_id"]: row
        for row in statuses
    }

    qid_terms = defaultdict(set)
    candidate_qids = defaultdict(set)

    for row in candidates:
        sid = row["staging_id"]
        qid = row["qid"]

        if sid not in term_info:
            raise ValueError(f"Unknown staging_id: {sid}")

        qid_terms[qid].add(sid)
        candidate_qids[sid].add(qid)

    term_contents = defaultdict(set)

    for row in mappings:
        sid = row["staging_id"]
        cid = row["content_id"]

        if sid and cid:
            term_contents[sid].add(cid)

    relation_by_key = {}

    for row in relations:
        key = (
            row["source_qid"],
            row["property"],
            row["target_qid"],
        )

        if key in relation_by_key:
            previous = relation_by_key[key]
            if previous.get("skip_reason", "") != row.get(
                "skip_reason", ""
            ):
                raise ValueError(
                    f"Conflicting skip_reason: {key}"
                )

        relation_by_key[key] = row

    rows = []
    layer_counts = Counter()
    reason_counts = Counter()
    qid_relation_counts = Counter()
    zero_expansion_relations = []

    for (source_qid, prop, target_qid), relation in sorted(
        relation_by_key.items()
    ):
        source_terms = sorted(
            qid_terms.get(source_qid, set())
        )
        target_terms = sorted(
            qid_terms.get(target_qid, set())
        )

        if not source_terms or not target_terms:
            zero_expansion_relations.append(
                (source_qid, prop, target_qid)
            )
            continue

        qid_relation_counts[prop] += 1

        for a in source_terms:
            for b in target_terms:
                a_text = term_info[a]["normalized_term"]
                b_text = term_info[b]["normalized_term"]

                a_count = len(candidate_qids[a])
                b_count = len(candidate_qids[b])

                layer = (
                    "S"
                    if a_count == 1 and b_count == 1
                    else "M"
                )

                a_contents = term_contents.get(a, set())
                b_contents = term_contents.get(b, set())

                possible = (
                    len(a_contents) * len(b_contents)
                    - len(a_contents & b_contents)
                )

                reasons = []

                if layer == "M":
                    reasons.append("MULTI_QID")

                if a == b or a_text == b_text:
                    reasons.append("SELF_TERM")

                if (
                    a_text in META_TERMS
                    or b_text in META_TERMS
                ):
                    reasons.append("META")

                if (
                    len(a_contents) > MAX_CONTENTS_PER_TERM
                    or len(b_contents) > MAX_CONTENTS_PER_TERM
                ):
                    reasons.append("HUB")

                if possible > MAX_PAIRS_PER_EDGE:
                    reasons.append("PAIR_LIMIT")

                original_skip = (
                    relation.get("skip_reason") or ""
                ).strip()

                if original_skip:
                    reasons.append(
                        f"ORIGINAL_{original_skip}"
                    )

                reasons = list(dict.fromkeys(reasons))

                is_hub_or_meta = any(
                    reason in {
                        "META",
                        "HUB",
                        "PAIR_LIMIT",
                    }
                    or reason.startswith("ORIGINAL_HUB")
                    for reason in reasons
                )

                # 분석용 기존 필터 통과 여부.
                # 실제 활성화 승인과는 별개의 값.
                filter_status = (
                    "PASS"
                    if not reasons
                    else "FLAGGED"
                )

                rows.append({
                    "source_staging_id": a,
                    "target_staging_id": b,
                    "source_term": a_text,
                    "target_term": b_text,
                    "source_qid": source_qid,
                    "property": prop,
                    "target_qid": target_qid,
                    "source_candidate_count": a_count,
                    "target_candidate_count": b_count,
                    "mapping_layer": layer,
                    "source_content_df": len(a_contents),
                    "target_content_df": len(b_contents),
                    "potential_pairs": possible,
                    "original_skip_reason": original_skip,
                    "filter_status": filter_status,
                    "filter_reasons": "|".join(reasons),
                    "is_hub_or_meta": int(
                        is_hub_or_meta
                    ),
                    "mapping_status": "UNVERIFIED",
                    "activation_status": "INACTIVE",
                })

                layer_counts[layer] += 1

                for reason in reasons:
                    reason_counts[reason] += 1

    write_csv(OUTPUT, rows, COLUMNS)

    distinct_terms = {
        sid
        for row in rows
        for sid in (
            row["source_staging_id"],
            row["target_staging_id"],
        )
    }

    s_terms = {
        sid
        for row in rows
        if row["mapping_layer"] == "S"
        for sid in (
            row["source_staging_id"],
            row["target_staging_id"],
        )
    }

    m_terms = {
        sid
        for row in rows
        if row["mapping_layer"] == "M"
        for sid in (
            row["source_staging_id"],
            row["target_staging_id"],
        )
    }

    report = {
        "interpretation": (
            "필터 이전 전체 QID 관계의 키워드 쌍 확장. "
            "매핑 및 관계의 의미적 타당성은 검증되지 않음."
        ),
        "input_qid_relations": len(relations),
        "distinct_qid_relations": len(relation_by_key),
        "expanded_qid_relations": sum(
            qid_relation_counts.values()
        ),
        "expanded_qid_relations_by_property": dict(
            qid_relation_counts
        ),
        "zero_expansion_qid_relations": len(
            zero_expansion_relations
        ),
        "expanded_rows": len(rows),
        "mapping_layers": dict(layer_counts),
        "distinct_participating_terms": len(distinct_terms),
        "s_layer_terms": len(s_terms),
        "m_layer_terms": len(m_terms),
        "filter_reason_counts": dict(reason_counts),
        "flagged_rows": sum(
            row["filter_status"] == "FLAGGED"
            for row in rows
        ),
        "unflagged_rows": sum(
            row["filter_status"] == "PASS"
            for row in rows
        ),
        "safety": {
            "database_writes": False,
            "wikidata_calls": 0,
            "llm_calls": 0,
            "automatic_approval": False,
        },
    }

    with REPORT.open("w", encoding="utf-8") as f:
        json.dump(
            report,
            f,
            ensure_ascii=False,
            indent=2,
        )

    print("\n=== 전체 관계 후보 확장 ===")
    print("입력 QID 관계:", len(relations))
    print("고유 QID 관계:", len(relation_by_key))
    print("확장 QID 관계:", sum(
        qid_relation_counts.values()
    ))
    print("전체 키워드-QID 관계 행:", len(rows))
    print("S층 행:", layer_counts["S"])
    print("M층 행:", layer_counts["M"])
    print("참여 키워드:", len(distinct_terms))
    print("플래그 행:", report["flagged_rows"])
    print("미확장 QID 관계:", len(zero_expansion_relations))
    print("출력:", OUTPUT)
    print("보고서:", REPORT)


if __name__ == "__main__":
    main()
