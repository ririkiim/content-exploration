
import csv
import json
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STAGING = ROOT / "exploration_v3/staging"
OUT = STAGING / "entity"

STATUS = OUT / "02_keyword_match_status.csv"
CANDIDATES = OUT / "03_wikidata_candidates.csv"
EDGES = OUT / "12_strict_relation_term_pairs.csv"
TERM_MAP = STAGING / "poc" / "02_keyword_term_map.csv"

OUTPUT_SCOPE = OUT / "32_mapping_relation_scope.csv"
OUTPUT_DF = OUT / "33_mapping_df_distribution.csv"
OUTPUT_REPORT = OUT / "34_mapping_scope_report.json"

# 기존 12번에서 flags가 없는 간선만 분석
INCLUDE_FLAGGED_EDGES = False

DF_BINS = [
    ("0", 0, 0),
    ("1-4", 1, 4),
    ("5-9", 5, 9),
    ("10-49", 10, 49),
    ("50-99", 50, 99),
    ("100+", 100, None),
]


def read_csv(path):
    if not path.exists():
        raise FileNotFoundError(f"입력 파일 없음: {path}")

    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path, rows, columns):
    path.parent.mkdir(parents=True, exist_ok=True)

    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def df_bucket(df):
    for name, minimum, maximum in DF_BINS:
        if df >= minimum and (maximum is None or df <= maximum):
            return name
    raise ValueError(df)


def validate_counts(statuses, candidates):
    all_ids = {r["staging_id"] for r in statuses}
    candidate_ids = {r["staging_id"] for r in candidates}

    unique_ids = {
        r["staging_id"] for r in statuses
        if r["status"] == "CANDIDATE_UNIQUE"
    }
    multi_ids = {
        r["staging_id"] for r in statuses
        if r["status"] == "CANDIDATE_MULTI"
    }
    none_ids = {
        r["staging_id"] for r in statuses
        if r["status"] == "NONE"
    }

    assert len(all_ids) == len(statuses), "상태 파일 staging_id 중복"
    assert unique_ids.isdisjoint(multi_ids)
    assert unique_ids.isdisjoint(none_ids)
    assert multi_ids.isdisjoint(none_ids)

    assert all_ids == unique_ids | multi_ids | none_ids
    assert candidate_ids == unique_ids | multi_ids
    assert len(candidate_ids) == len(unique_ids) + len(multi_ids)

    # 현재 캐시 스냅샷 기준 회귀 테스트
    assert len(all_ids) == 19442
    assert len(unique_ids) == 1522
    assert len(multi_ids) == 1011
    assert len(none_ids) == 16909
    assert len(candidate_ids) == 2533
    assert len(candidates) == 5989

    return {
        "total_terms": len(all_ids),
        "terms_without_candidate": len(none_ids),
        "terms_with_candidate": len(candidate_ids),
        "unique_candidate_terms": len(unique_ids),
        "multi_candidate_terms": len(multi_ids),
        "candidate_pairs": len(candidates),
    }


def main():
    statuses = read_csv(STATUS)
    candidates = read_csv(CANDIDATES)
    edges = read_csv(EDGES)
    mappings = read_csv(TERM_MAP)

    counts = validate_counts(statuses, candidates)

    status_by_id = {
        r["staging_id"]: r for r in statuses
    }

    # 키워드 -> 모든 QID 후보
    candidates_by_term = defaultdict(dict)

    for row in candidates:
        sid = row["staging_id"]
        qid = row["qid"]
        candidates_by_term[sid][qid] = row

    # 키워드 -> 고유 작품 ID 집합
    contents_by_term = defaultdict(set)
    all_contents = set()

    for row in mappings:
        sid = row["staging_id"]
        cid = row["content_id"]

        if not sid or not cid:
            continue

        contents_by_term[sid].add(cid)
        all_contents.add(cid)

    # 관계에 실제로 참여한 (staging_id, qid)
    participating_pairs = set()

    # 키워드별 관계 기여 간선
    term_edges = defaultdict(set)

    # 매핑별 관계 기여 간선
    mapping_edges = defaultdict(set)

    eligible_edges = 0
    flagged_edges = 0
    invalid_evidence = 0
    missing_candidate_refs = set()

    for index, row in enumerate(edges):
        if row["flags"]:
            flagged_edges += 1
            if not INCLUDE_FLAGGED_EDGES:
                continue

        eligible_edges += 1

        source_sid = row["source_staging_id"]
        target_sid = row["target_staging_id"]

        edge_id = (
            source_sid,
            target_sid,
        )

        term_edges[source_sid].add(edge_id)
        term_edges[target_sid].add(edge_id)

        try:
            evidence = json.loads(row["evidence"])
            if not isinstance(evidence, list):
                raise ValueError("evidence is not a list")
        except (json.JSONDecodeError, ValueError, TypeError):
            invalid_evidence += 1
            continue

        for item in evidence:
            source_qid = item.get("source_qid")
            target_qid = item.get("target_qid")

            for sid, qid in [
                (source_sid, source_qid),
                (target_sid, target_qid),
            ]:
                if not qid:
                    invalid_evidence += 1
                    continue

                key = (sid, qid)

                if qid not in candidates_by_term.get(sid, {}):
                    missing_candidate_refs.add(key)
                    continue

                participating_pairs.add(key)
                mapping_edges[key].add(edge_id)

    # 관계에 실제 참여한 키워드
    participating_terms = {
        sid for sid, _ in participating_pairs
    }

    # 참여 키워드의 경쟁 QID 전체 포함
    scope_pairs = {
        (sid, qid)
        for sid in participating_terms
        for qid in candidates_by_term[sid]
    }

    # 출력: 키워드-QID 단위
    scope_rows = []

    for sid, qid in sorted(scope_pairs):
        candidate = candidates_by_term[sid][qid]
        term_candidates = candidates_by_term[sid]

        df = len(contents_by_term[sid])
        is_participating = (sid, qid) in participating_pairs

        scope_rows.append({
            "staging_id": sid,
            "normalized_term": candidate["normalized_term"],
            "qid": qid,
            "label_ko": candidate["label_ko"],
            "label_en": candidate["label_en"],
            "description_ko": candidate["description_ko"],
            "description_en": candidate["description_en"],
            "p31_types": candidate["p31_types"],
            "match_evidence": candidate["match_evidence"],
            "content_df": df,
            "df_bucket": df_bucket(df),
            "df_ge_5": int(df >= 5),
            "candidate_count": len(term_candidates),
            "relation_participating": int(is_participating),
            "mapping_edge_count": len(mapping_edges[(sid, qid)]),
            "term_edge_count": len(term_edges[sid]),
            "scope_reason": (
                "RELATION_EVIDENCE"
                if is_participating
                else "COMPETING_QID"
            ),
            "mapping_status": "UNVERIFIED",
        })

    scope_rows.sort(
        key=lambda r: (
            -r["relation_participating"],
            -r["term_edge_count"],
            -r["content_df"],
            -r["mapping_edge_count"],
            r["staging_id"],
            r["qid"],
        )
    )

    scope_columns = [
        "staging_id",
        "normalized_term",
        "qid",
        "label_ko",
        "label_en",
        "description_ko",
        "description_en",
        "p31_types",
        "match_evidence",
        "content_df",
        "df_bucket",
        "df_ge_5",
        "candidate_count",
        "relation_participating",
        "mapping_edge_count",
        "term_edge_count",
        "scope_reason",
        "mapping_status",
    ]

    write_csv(OUTPUT_SCOPE, scope_rows, scope_columns)

    # df 분포: 후보가 있는 전체 키워드와 관계 참여 키워드 비교
    df_rows = []

    for name, _, _ in DF_BINS:
        all_term_ids = {
            sid for sid in candidates_by_term
            if df_bucket(len(contents_by_term[sid])) == name
        }

        scope_term_ids = {
            sid for sid in participating_terms
            if df_bucket(len(contents_by_term[sid])) == name
        }

        all_covered = set()
        scope_covered = set()

        for sid in all_term_ids:
            all_covered.update(contents_by_term[sid])

        for sid in scope_term_ids:
            scope_covered.update(contents_by_term[sid])

        df_rows.append({
            "df_bucket": name,
            "all_candidate_terms": len(all_term_ids),
            "relation_scope_terms": len(scope_term_ids),
            "all_candidate_covered_contents": len(all_covered),
            "relation_scope_covered_contents": len(scope_covered),
        })

    write_csv(
        OUTPUT_DF,
        df_rows,
        [
            "df_bucket",
            "all_candidate_terms",
            "relation_scope_terms",
            "all_candidate_covered_contents",
            "relation_scope_covered_contents",
        ],
    )

    # 중복 없는 전체 커버리지
    covered_by_all = set()
    covered_by_scope = set()
    covered_by_df5 = set()

    for sid in candidates_by_term:
        covered_by_all.update(contents_by_term[sid])

    for sid in participating_terms:
        covered_by_scope.update(contents_by_term[sid])

        if len(contents_by_term[sid]) >= 5:
            covered_by_df5.update(contents_by_term[sid])

    scope_df = {
        sid: len(contents_by_term[sid])
        for sid in participating_terms
    }

    report = {
        "interpretation": (
            "관계 참여 매핑 및 경쟁 QID의 검증 범위 분석. "
            "매핑 승인이나 의미적 타당성 판정이 아님."
        ),
        "input_validation": counts,
        "relation_edges": {
            "total": len(edges),
            "eligible": eligible_edges,
            "flagged": flagged_edges,
            "invalid_evidence": invalid_evidence,
            "missing_candidate_references": len(missing_candidate_refs),
        },
        "mapping_scope": {
            "participating_terms": len(participating_terms),
            "participating_mapping_pairs": len(participating_pairs),
            "scope_pairs_including_competitors": len(scope_pairs),
            "competing_only_pairs": len(
                scope_pairs - participating_pairs
            ),
            "scope_terms_df_ge_5": sum(
                df >= 5 for df in scope_df.values()
            ),
            "scope_terms_df_lt_5": sum(
                df < 5 for df in scope_df.values()
            ),
        },
        "content_coverage": {
            "mapped_content_universe": len(all_contents),
            "all_candidate_covered_contents": len(covered_by_all),
            "relation_scope_covered_contents": len(covered_by_scope),
            "relation_scope_df_ge_5_covered_contents": len(
                covered_by_df5
            ),
        },
        "safety": {
            "database_writes": False,
            "wikidata_calls": 0,
            "llm_calls": 0,
            "automatic_approval": False,
        },
    }

    OUTPUT_REPORT.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"\nCSV: {OUTPUT_SCOPE}")
    print(f"CSV: {OUTPUT_DF}")
    print(f"JSON: {OUTPUT_REPORT}")


if __name__ == "__main__":
    main()
