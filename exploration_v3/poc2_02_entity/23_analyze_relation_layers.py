
import csv
import json
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "exploration_v3/staging/entity"
STAGING = ROOT / "exploration_v3/staging"

STATUS = OUT / "02_keyword_match_status.csv"
CANDIDATES = OUT / "03_wikidata_candidates.csv"
EDGES = OUT / "35_all_relation_term_pairs.csv"
LEGACY = OUT / "12_strict_relation_term_pairs.csv"
MAPPINGS = STAGING / "poc/02_keyword_term_map.csv"

SCOPE_OUT = OUT / "37_relation_layer_scope.csv"
COMPETITOR_OUT = OUT / "38_relation_competing_mappings.csv"
HIGH_DF_OUT = OUT / "39_high_df_relation_diagnosis.csv"
REPORT_OUT = OUT / "40_relation_layer_report.json"

MAX_CONTENTS_PER_TERM = 100
MAX_PAIRS_PER_EDGE = 20000

META_TERMS = {
    "영화", "작품", "드라마", "도서", "책",
    "film", "movie", "work", "book",
    "human", "person", "organization",
    "사람", "인간", "조직",
}


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path, rows, columns):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def write_json(path, data):
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def bucket(df):
    if df == 0:
        return "0"
    if df < 5:
        return "1-4"
    if df < 10:
        return "5-9"
    if df < 50:
        return "10-49"
    if df < 100:
        return "50-99"
    return "100+"


def main():
    statuses = read_csv(STATUS)
    candidates = read_csv(CANDIDATES)
    edges = read_csv(EDGES)
    legacy = read_csv(LEGACY)
    mappings = read_csv(MAPPINGS)

    terms = {r["staging_id"]: r for r in statuses}

    # 전체 후보 QID 인덱스
    term_qids = defaultdict(set)
    qid_terms = defaultdict(set)
    candidate_info = {}

    for r in candidates:
        sid, qid = r["staging_id"], r["qid"]
        term_qids[sid].add(qid)
        qid_terms[qid].add(sid)
        candidate_info[(sid, qid)] = r

    # 실제 작품 연결을 이용한 df
    term_contents = defaultdict(set)
    for r in mappings:
        sid, cid = r["staging_id"], r["content_id"]
        if sid and cid:
            term_contents[sid].add(cid)

    # 전체 관계 후보의 매핑 참여
    participating_pairs = set()
    layer_pairs = defaultdict(set)
    layer_terms = defaultdict(set)
    layer_edges = defaultdict(set)
    layer_relations = defaultdict(set)
    layer_contents = defaultdict(set)
    layer_reasons = defaultdict(Counter)

    term_edge_rows = defaultdict(list)
    qid_relation_rows = defaultdict(list)

    for r in edges:
        a = r["source_staging_id"]
        b = r["target_staging_id"]
        qa = r["source_qid"]
        qb = r["target_qid"]
        prop = r["property"]
        layer = r["mapping_layer"]

        assert layer in {"S", "M"}

        pair_a = (a, qa)
        pair_b = (b, qb)
        directed_edge = (a, b)
        relation = (qa, prop, qb)

        participating_pairs.update((pair_a, pair_b))
        layer_pairs[layer].update((pair_a, pair_b))
        layer_terms[layer].update((a, b))
        layer_edges[layer].add(directed_edge)
        layer_relations[layer].add(relation)

        layer_contents[layer].update(term_contents[a])
        layer_contents[layer].update(term_contents[b])

        reasons = set(filter(
            None, r["filter_reasons"].split("|")
        ))

        for reason in reasons:
            layer_reasons[layer][reason] += 1

        # 기존 05번의 정책만 재현.
        # ORIGINAL_HUB_LIMIT는 여기에 포함하지 않음.
        legacy_flags = set()

        if (
            terms[a]["normalized_term"] in META_TERMS
            or terms[b]["normalized_term"] in META_TERMS
        ):
            legacy_flags.add("META")

        if (
            len(term_contents[a]) > MAX_CONTENTS_PER_TERM
            or len(term_contents[b]) > MAX_CONTENTS_PER_TERM
        ):
            legacy_flags.add("HUB")

        possible = (
            len(term_contents[a]) * len(term_contents[b])
            - len(term_contents[a] & term_contents[b])
        )
        if possible > MAX_PAIRS_PER_EDGE:
            legacy_flags.add("PAIR_LIMIT")

        r["_legacy_flags"] = legacy_flags
        r["_legacy_eligible"] = (
            layer == "S"
            and a != b
            and terms[a]["normalized_term"]
            != terms[b]["normalized_term"]
            and not legacy_flags
        )

        r["_is_h"] = bool(
            reasons & {
                "HUB", "META", "PAIR_LIMIT",
                "ORIGINAL_HUB_LIMIT"
            }
        )

        term_edge_rows[a].append(r)
        term_edge_rows[b].append(r)
        qid_relation_rows[qa].append(r)
        qid_relation_rows[qb].append(r)

    # 회귀 시험: 기존 strict의 전체 간선과 eligible 간선
    legacy_all = {
        (r["source_staging_id"], r["target_staging_id"])
        for r in legacy
    }
    legacy_eligible = {
        (r["source_staging_id"], r["target_staging_id"])
        for r in legacy
        if not r["flags"]
    }

    reproduced_all = {
        (r["source_staging_id"], r["target_staging_id"])
        for r in edges
        if (
            r["mapping_layer"] == "S"
            and r["source_staging_id"]
            != r["target_staging_id"]
            and r["source_term"] != r["target_term"]
        )
    }

    reproduced_eligible = {
        (r["source_staging_id"], r["target_staging_id"])
        for r in edges
        if r["_legacy_eligible"]
    }

    regression = {
        "legacy_all": len(legacy_all),
        "reproduced_all": len(reproduced_all),
        "all_exact_match": legacy_all == reproduced_all,
        "legacy_eligible": len(legacy_eligible),
        "reproduced_eligible": len(reproduced_eligible),
        "eligible_exact_match": (
            legacy_eligible == reproduced_eligible
        ),
    }

    if not (
        regression["all_exact_match"]
        and regression["eligible_exact_match"]
    ):
        raise AssertionError(
            "12번 strict 회귀 검증 실패:\n"
            + json.dumps(regression, ensure_ascii=False, indent=2)
        )

    # S/M/H 교차 집계
    scope_rows = []

    for layer in ("S", "M"):
        subset = [
            r for r in edges
            if r["mapping_layer"] == layer
        ]

        for scope_name, selected in (
            ("ALL", subset),
            ("H_FLAGGED", [
                r for r in subset if r["_is_h"]
            ]),
            ("NON_H", [
                r for r in subset if not r["_is_h"]
            ]),
            ("LEGACY_ELIGIBLE", [
                r for r in subset
                if r["_legacy_eligible"]
            ]),
        ):
            selected_terms = set()
            selected_mappings = set()
            selected_contents = set()
            selected_edges = set()
            selected_relations = set()

            for r in selected:
                a = r["source_staging_id"]
                b = r["target_staging_id"]

                selected_terms.update((a, b))
                selected_mappings.update((
                    (a, r["source_qid"]),
                    (b, r["target_qid"]),
                ))
                selected_contents.update(term_contents[a])
                selected_contents.update(term_contents[b])
                selected_edges.add((a, b))
                selected_relations.add((
                    r["source_qid"],
                    r["property"],
                    r["target_qid"],
                ))

            scope_rows.append({
                "layer": layer,
                "scope": scope_name,
                "evidence_rows": len(selected),
                "qid_relations": len(selected_relations),
                "directed_term_edges": len(selected_edges),
                "distinct_terms": len(selected_terms),
                "participating_mapping_pairs": len(
                    selected_mappings
                ),
                "covered_contents": len(selected_contents),
                "df_ge_5_terms": sum(
                    len(term_contents[sid]) >= 5
                    for sid in selected_terms
                ),
            })

    write_csv(SCOPE_OUT, scope_rows, [
        "layer", "scope", "evidence_rows",
        "qid_relations", "directed_term_edges",
        "distinct_terms", "participating_mapping_pairs",
        "covered_contents", "df_ge_5_terms",
    ])

    # 경쟁 후보: 동일 키워드의 모든 QID를 포함
    relation_terms = {
        sid
        for r in edges
        for sid in (
            r["source_staging_id"],
            r["target_staging_id"],
        )
    }

    competitor_rows = []
    competing_only_pairs = 0

    for sid in sorted(relation_terms, key=int):
        qids = term_qids[sid]
        df = len(term_contents[sid])

        for qid in sorted(qids):
            participates = (sid, qid) in participating_pairs

            if not participates:
                competing_only_pairs += 1

            info = candidate_info[(sid, qid)]

            competitor_rows.append({
                "staging_id": sid,
                "normalized_term": terms[sid]["normalized_term"],
                "qid": qid,
                "candidate_count": len(qids),
                "content_df": df,
                "df_bucket": bucket(df),
                "relation_participation": (
                    "PARTICIPATING"
                    if participates
                    else "COMPETING_ONLY"
                ),
                "qid_group_size": len(qid_terms[qid]),
                "label_ko": info.get("label_ko", ""),
                "label_en": info.get("label_en", ""),
                "description_ko": info.get(
                    "description_ko", ""
                ),
                "description_en": info.get(
                    "description_en", ""
                ),
                "p31_types": info.get("p31_types", ""),
                "mapping_status": "UNVERIFIED",
            })

    write_csv(COMPETITOR_OUT, competitor_rows, [
        "staging_id", "normalized_term", "qid",
        "candidate_count", "content_df", "df_bucket",
        "relation_participation", "qid_group_size",
        "label_ko", "label_en",
        "description_ko", "description_en",
        "p31_types", "mapping_status",
    ])

    # df >= 100 후보 키워드 진단
    high_df_rows = []
    high_df_counts = Counter()

    for sid in sorted(term_qids, key=int):
        df = len(term_contents[sid])
        if df < 100:
            continue

        related_rows = term_edge_rows.get(sid, [])
        reasons = set()

        if not related_rows:
            reasons.add("NO_MATCHED_RELATION")
        else:
            if any(
                r["mapping_layer"] == "S"
                for r in related_rows
            ):
                reasons.add("HAS_S_RELATION")

            if any(
                r["mapping_layer"] == "M"
                for r in related_rows
            ):
                reasons.add("HAS_M_RELATION")

            if all(r["_is_h"] for r in related_rows):
                reasons.add("ALL_H_FLAGGED")
            elif any(r["_is_h"] for r in related_rows):
                reasons.add("PARTIAL_H_FLAGGED")

            if any(
                r["original_skip_reason"]
                for r in related_rows
            ):
                reasons.add("ORIGINAL_SKIP_PRESENT")

            if any(
                "HUB" in r["_legacy_flags"]
                for r in related_rows
            ):
                reasons.add("LEGACY_HUB")

            if any(
                r["_legacy_eligible"]
                for r in related_rows
            ):
                reasons.add("HAS_LEGACY_ELIGIBLE")

        for reason in reasons:
            high_df_counts[reason] += 1

        high_df_rows.append({
            "staging_id": sid,
            "normalized_term": terms[sid]["normalized_term"],
            "content_df": df,
            "candidate_count": len(term_qids[sid]),
            "qid_count": len(term_qids[sid]),
            "relation_rows": len(related_rows),
            "s_rows": sum(
                r["mapping_layer"] == "S"
                for r in related_rows
            ),
            "m_rows": sum(
                r["mapping_layer"] == "M"
                for r in related_rows
            ),
            "h_rows": sum(
                r["_is_h"] for r in related_rows
            ),
            "legacy_eligible_rows": sum(
                r["_legacy_eligible"]
                for r in related_rows
            ),
            "diagnosis": "|".join(sorted(reasons)),
        })

    write_csv(HIGH_DF_OUT, high_df_rows, [
        "staging_id", "normalized_term",
        "content_df", "candidate_count", "qid_count",
        "relation_rows", "s_rows", "m_rows",
        "h_rows", "legacy_eligible_rows", "diagnosis",
    ])

    # 전체 커버리지: 중복 작품 제거
    all_relation_contents = set()
    for sid in relation_terms:
        all_relation_contents.update(term_contents[sid])

    report = {
        "interpretation": (
            "전체 관계 후보의 S/M/H 범위 분석. "
            "매핑 승인 또는 관계 활성화 판정이 아님."
        ),
        "regression": regression,
        "input": {
            "expanded_rows": len(edges),
            "relation_terms": len(relation_terms),
            "participating_mapping_pairs": len(
                participating_pairs
            ),
        },
        "layers": {
            layer: {
                "evidence_rows": sum(
                    r["mapping_layer"] == layer
                    for r in edges
                ),
                "terms": len(layer_terms[layer]),
                "mapping_pairs": len(layer_pairs[layer]),
                "qid_relations": len(layer_relations[layer]),
                "directed_term_edges": len(layer_edges[layer]),
                "covered_contents": len(layer_contents[layer]),
                "filter_reason_counts": dict(
                    layer_reasons[layer]
                ),
            }
            for layer in ("S", "M")
        },
        "overlap": {
            "terms_in_both_s_and_m": len(
                layer_terms["S"] & layer_terms["M"]
            ),
            "all_distinct_relation_terms": len(
                relation_terms
            ),
            "all_relation_covered_contents": len(
                all_relation_contents
            ),
        },
        "competition": {
            "scope_mapping_pairs_including_competitors": len(
                competitor_rows
            ),
            "participating_mapping_pairs": len(
                participating_pairs
            ),
            "competing_only_pairs": competing_only_pairs,
        },
        "high_df": {
            "threshold": 100,
            "candidate_terms": len(high_df_rows),
            "diagnosis_counts": dict(high_df_counts),
            "note": "사유는 중복 집계됨",
        },
        "policy": {
            "max_contents_per_term": MAX_CONTENTS_PER_TERM,
            "max_pairs_per_edge": MAX_PAIRS_PER_EDGE,
            "original_skip_separate": True,
            "mapping_gate_applied": False,
        },
        "safety": {
            "database_writes": False,
            "wikidata_calls": 0,
            "llm_calls": 0,
            "automatic_approval": False,
        },
    }

    write_json(REPORT_OUT, report)

    print("\n=== 23 관계 범위 분석 ===")
    print("회귀 검증:", regression)
    print("전체 참여 키워드:", len(relation_terms))
    print("S층:", len(layer_terms["S"]))
    print("M층:", len(layer_terms["M"]))
    print("S/M 중복:", len(
        layer_terms["S"] & layer_terms["M"]
    ))
    print("관계 참여 매핑:", len(participating_pairs))
    print("경쟁 후보 전용 매핑:", competing_only_pairs)
    print("전체 관계 작품 커버리지:", len(
        all_relation_contents
    ))
    print("df >= 100 후보 키워드:", len(high_df_rows))
    print("고빈도 진단:", dict(high_df_counts))
    print("출력:", SCOPE_OUT.name)
    print("출력:", COMPETITOR_OUT.name)
    print("출력:", HIGH_DF_OUT.name)
    print("출력:", REPORT_OUT.name)


if __name__ == "__main__":
    main()
