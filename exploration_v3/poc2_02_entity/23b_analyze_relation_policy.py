
import csv
import json
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / "exploration_v3"
OUT = BASE / "staging/entity"

EDGES = OUT / "35_all_relation_term_pairs.csv"
CANDIDATES = OUT / "03_wikidata_candidates.csv"
MAPPINGS = BASE / "staging/poc/02_keyword_term_map.csv"

SELF_OUT = OUT / "41_self_term_qid_clusters.csv"
HUB_OUT = OUT / "42_hub_policy_contribution.csv"
PRIORITY_OUT = OUT / "43_mapping_review_priority.csv"
REPORT_OUT = OUT / "44_relation_policy_report.json"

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


def pair_key(a, b):
    return (a, b) if a < b else (b, a)


def main():
    edges = read_csv(EDGES)
    candidates = read_csv(CANDIDATES)
    mappings = read_csv(MAPPINGS)

    candidate_info = {}
    term_qids = defaultdict(set)
    qid_terms = defaultdict(set)

    for r in candidates:
        key = (r["staging_id"], r["qid"])
        candidate_info[key] = r
        term_qids[r["staging_id"]].add(r["qid"])
        qid_terms[r["qid"]].add(r["staging_id"])

    term_contents = defaultdict(set)
    content_terms = defaultdict(set)

    for r in mappings:
        sid, cid = r["staging_id"], r["content_id"]
        if not sid or not cid:
            continue
        term_contents[sid].add(cid)
        content_terms[cid].add(sid)

    # 1. 매핑 단위 S/M 참여
    mapping_edges = defaultdict(list)
    mapping_layers = defaultdict(set)
    mapping_relations = defaultdict(set)
    mapping_other_terms = defaultdict(set)
    mapping_potential = Counter()

    self_rows = []
    self_groups = defaultdict(set)

    for r in edges:
        a, b = r["source_staging_id"], r["target_staging_id"]
        qa, qb = r["source_qid"], r["target_qid"]
        prop = r["property"]
        layer = r["mapping_layer"]

        for key, other in (((a, qa), b), ((b, qb), a)):
            mapping_edges[key].append(r)
            mapping_layers[key].add(layer)
            mapping_relations[key].add((qa, prop, qb))
            mapping_other_terms[key].add(other)
            mapping_potential[key] += int(r["potential_pairs"])

        # 같은 키워드가 두 QID에 걸쳐 나타난 관계.
        # 후보 관계이지 의미 판정이 아님.
        if a == b or r["source_term"] == r["target_term"]:
            if a != b:
                # 서로 다른 staging_id이지만 표기가 같은 경우
                # 별도의 표현 일치 사례로 기록
                cluster_key = f"TERM:{r['source_term']}"
            else:
                cluster_key = f"SID:{a}"

            self_groups[cluster_key].update((qa, qb))

            self_rows.append({
                "source_staging_id": a,
                "target_staging_id": b,
                "normalized_term": r["source_term"],
                "source_qid": qa,
                "target_qid": qb,
                "property": prop,
                "source_label": (
                    candidate_info.get((a, qa), {}).get(
                        "label_en", ""
                    )
                ),
                "target_label": (
                    candidate_info.get((b, qb), {}).get(
                        "label_en", ""
                    )
                ),
                "source_candidate_count": len(term_qids[a]),
                "target_candidate_count": len(term_qids[b]),
                "candidate_relation_type": {
                    "P279": "BROADER_CANDIDATE",
                    "P361": "PART_OF_CANDIDATE",
                }.get(prop, "OTHER_CANDIDATE"),
                "review_status": "UNVERIFIED",
            })

    write_csv(SELF_OUT, self_rows, [
        "source_staging_id", "target_staging_id",
        "normalized_term", "source_qid", "target_qid",
        "property", "source_label", "target_label",
        "source_candidate_count", "target_candidate_count",
        "candidate_relation_type", "review_status",
    ])

    # 2. 매핑 검증 우선순위
    # 점수는 확률이 아니라 정렬용 휴리스틱.
    priority_rows = []

    for (sid, qid), rows in sorted(mapping_edges.items()):
        info = candidate_info[(sid, qid)]
        candidate_count = len(term_qids[sid])
        df = len(term_contents[sid])

        unique_edges = {
            (
                r["source_staging_id"],
                r["target_staging_id"],
            )
            for r in rows
        }

        clean_rows = [
            r for r in rows
            if not r["original_skip_reason"]
            and not any(
                x in r["filter_reasons"].split("|")
                for x in ("HUB", "META", "PAIR_LIMIT", "SELF_TERM")
            )
        ]

        combination_counts = [
            int(r["source_candidate_count"])
            * int(r["target_candidate_count"])
            for r in rows
        ]

        # 중복 QID 근거로 인한 부풀림을 줄이기 위해
        # 작품 쌍 수를 합산한 값을 점수로 사용하지 않음.
        # 우선순위는 df와 고유 관계 수 기반.
        relation_count = len(mapping_relations[(sid, qid)])
        ambiguity_weight = 1 / candidate_count

        review_score = round(
            (min(df, 100) + 1)
            * (relation_count + 1)
            * ambiguity_weight,
            4,
        )

        priority_rows.append({
            "staging_id": sid,
            "qid": qid,
            "normalized_term": info["normalized_term"],
            "content_df": df,
            "candidate_count": candidate_count,
            "qid_group_size": len(qid_terms[qid]),
            "s_participation": int(
                "S" in mapping_layers[(sid, qid)]
            ),
            "m_participation": int(
                "M" in mapping_layers[(sid, qid)]
            ),
            "evidence_rows": len(rows),
            "qid_relation_count": relation_count,
            "directed_term_edge_count": len(unique_edges),
            "distinct_other_terms": len(
                mapping_other_terms[(sid, qid)]
            ),
            "clean_evidence_rows": len(clean_rows),
            "min_candidate_combinations": min(
                combination_counts
            ),
            "max_candidate_combinations": max(
                combination_counts
            ),
            "ambiguity_weight": round(
                ambiguity_weight, 6
            ),
            "review_score": review_score,
            "label_ko": info.get("label_ko", ""),
            "label_en": info.get("label_en", ""),
            "description_ko": info.get(
                "description_ko", ""
            ),
            "description_en": info.get(
                "description_en", ""
            ),
            "mapping_review": "UNVERIFIED",
        })

    priority_rows.sort(
        key=lambda r: (
            -r["review_score"],
            -r["content_df"],
            int(r["staging_id"]),
            r["qid"],
        )
    )

    for i, r in enumerate(priority_rows, 1):
        r["review_rank"] = i

    write_csv(PRIORITY_OUT, priority_rows, [
        "review_rank", "staging_id", "qid",
        "normalized_term", "content_df",
        "candidate_count", "qid_group_size",
        "s_participation", "m_participation",
        "evidence_rows", "qid_relation_count",
        "directed_term_edge_count",
        "distinct_other_terms",
        "clean_evidence_rows",
        "min_candidate_combinations",
        "max_candidate_combinations",
        "ambiguity_weight", "review_score",
        "label_ko", "label_en",
        "description_ko", "description_en",
        "mapping_review",
    ])

    # 3. 허브 정책 비교: S층만 사용
    # M층은 매핑 검증 전이므로 작품 연결 효과에서 제외.
    s_edges = [
        r for r in edges
        if r["mapping_layer"] == "S"
        and r["source_staging_id"] != r["target_staging_id"]
        and r["source_term"] != r["target_term"]
    ]

    scenarios = {
        "A_LEGACY": set(),
        "B_LEGACY_PLUS_QID_HUB": set(),
        "C_QID_HUB_ONLY": set(),
        "D_NO_HUB_LIMITS": set(),
    }

    scenario_edges = defaultdict(set)
    scenario_terms = defaultdict(set)

    for r in s_edges:
        a = r["source_staging_id"]
        b = r["target_staging_id"]

        flags = set(filter(
            None, r["filter_reasons"].split("|")
        ))

        # 22번의 ORIGINAL_HUB_LIMIT는
        # 기존 QID 관계 수준 skip_reason을 반영.
        original_hub = (
            r["original_skip_reason"] == "HUB_LIMIT"
        )

        meta = (
            r["source_term"] in META_TERMS
            or r["target_term"] in META_TERMS
        )

        keyword_hub = (
            len(term_contents[a]) > MAX_CONTENTS_PER_TERM
            or len(term_contents[b]) > MAX_CONTENTS_PER_TERM
        )

        possible = (
            len(term_contents[a]) * len(term_contents[b])
            - len(term_contents[a] & term_contents[b])
        )

        pair_limit = possible > MAX_PAIRS_PER_EDGE

        # 모든 시나리오에서 META / PAIR_LIMIT 유지
        if meta or pair_limit:
            continue

        accepted = []

        if not keyword_hub:
            accepted.append("A_LEGACY")

        if not keyword_hub and not original_hub:
            accepted.append("B_LEGACY_PLUS_QID_HUB")

        if not original_hub:
            accepted.append("C_QID_HUB_ONLY")

        accepted.append("D_NO_HUB_LIMITS")

        # 같은 작품 쌍은 한 시나리오에서 한 번만 계산.
        # 콘텐츠 ID는 문자열이므로 정렬해 무방향 쌍 생성.
        for name in accepted:
            scenario_edges[name].add((a, b))
            scenario_terms[name].update((a, b))

        a_contents = term_contents[a]
        b_contents = term_contents[b]

        for ca in a_contents:
            for cb in b_contents:
                if ca == cb:
                    continue

                pair = pair_key(ca, cb)

                for name in accepted:
                    scenarios[name].add(pair)

    # A0 공통 키워드 연결과 비교
    # 작품 쌍 집합의 합집합을 한 번만 평가.
    all_pairs = set().union(*scenarios.values())

    existing_pairs = set()
    for ca, cb in all_pairs:
        if content_terms[ca] & content_terms[cb]:
            existing_pairs.add((ca, cb))

    hub_rows = []
    for name, pairs in scenarios.items():
        existing = len(pairs & existing_pairs)
        new = len(pairs) - existing

        hub_rows.append({
            "scenario": name,
            "qid_hub_applied": int(
                name in {
                    "B_LEGACY_PLUS_QID_HUB",
                    "C_QID_HUB_ONLY",
                }
            ),
            "keyword_hub_applied": int(
                name in {
                    "A_LEGACY",
                    "B_LEGACY_PLUS_QID_HUB",
                }
            ),
            "distinct_term_edges": len(
                scenario_edges[name]
            ),
            "distinct_terms": len(
                scenario_terms[name]
            ),
            "unique_content_pairs": len(pairs),
            "a0_existing_pairs": existing,
            "a0_new_pairs": new,
        })

    write_csv(HUB_OUT, hub_rows, [
        "scenario", "qid_hub_applied",
        "keyword_hub_applied", "distinct_term_edges",
        "distinct_terms", "unique_content_pairs",
        "a0_existing_pairs", "a0_new_pairs",
    ])

    by_name = {r["scenario"]: r for r in hub_rows}

    report = {
        "interpretation": (
            "23번 보완 분석. QID 매핑과 관계는 "
            "검증 전 상태이며 어떤 간선도 활성화하지 않음."
        ),
        "self_term": {
            "evidence_rows": len(self_rows),
            "candidate_clusters": len(self_groups),
            "distinct_qid_pairs": len({
                (r["source_qid"], r["property"], r["target_qid"])
                for r in self_rows
            }),
        },
        "mapping_review": {
            "participating_mapping_pairs": len(priority_rows),
            "s_only": sum(
                r["s_participation"] and not r["m_participation"]
                for r in priority_rows
            ),
            "m_only": sum(
                r["m_participation"] and not r["s_participation"]
                for r in priority_rows
            ),
            "both_s_and_m": sum(
                r["s_participation"] and r["m_participation"]
                for r in priority_rows
            ),
            "note": (
                "우선순위 점수는 검증 확률이 아님. "
                "경쟁 후보 전용 매핑은 38번 파일에 보존."
            ),
        },
        "hub_policy": {
            "scenarios": hub_rows,
            "a_minus_b_new_pairs": (
                by_name["A_LEGACY"]["a0_new_pairs"]
                - by_name["B_LEGACY_PLUS_QID_HUB"]["a0_new_pairs"]
            ),
            "d_minus_c_new_pairs": (
                by_name["D_NO_HUB_LIMITS"]["a0_new_pairs"]
                - by_name["C_QID_HUB_ONLY"]["a0_new_pairs"]
            ),
            "d_minus_a_new_pairs": (
                by_name["D_NO_HUB_LIMITS"]["a0_new_pairs"]
                - by_name["A_LEGACY"]["a0_new_pairs"]
            ),
            "note": (
                "차이는 중복 제거된 고유 신규 작품 쌍의 "
                "시나리오별 증분. 개별 간선 기여도의 합이 아님."
            ),
        },
        "policy": {
            "max_contents_per_term": MAX_CONTENTS_PER_TERM,
            "max_pairs_per_edge": MAX_PAIRS_PER_EDGE,
            "original_skip_separate": True,
            "mapping_gate_applied": False,
            "m_layer_content_pairs_computed": False,
        },
        "safety": {
            "database_writes": False,
            "network_calls": 0,
            "llm_calls": 0,
            "automatic_approval": False,
        },
    }

    write_json(REPORT_OUT, report)

    print("\n=== 23b 관계 정책 보완 분석 ===")
    print("SELF_TERM 행:", len(self_rows))
    print("후보 클러스터:", len(self_groups))
    print("관계 참여 매핑:", len(priority_rows))
    print("매핑 참여층:", report["mapping_review"])

    for r in hub_rows:
        print(
            r["scenario"],
            "간선:", r["distinct_term_edges"],
            "신규 작품 쌍:", r["a0_new_pairs"],
        )

    print("출력:", SELF_OUT.name)
    print("출력:", HUB_OUT.name)
    print("출력:", PRIORITY_OUT.name)
    print("출력:", REPORT_OUT.name)


if __name__ == "__main__":
    main()
