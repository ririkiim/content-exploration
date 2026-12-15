
#!/usr/bin/env python3
"""08-2: Jina, KMDb-TMDb, Wikidata 관계 근거를 임시 엔터티 쌍으로 통합.

모든 관계는 CANDIDATE.
Wikidata QID는 선택적 보강 근거.
DB 수정, LLM 호출, 자동 관계 승인 없음.
"""

import csv
import json
import math
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
OUT = RESULTS / "08_entity_relations"

MAP_FILE = RESULTS / "07_provisional_entities/07_term_entity_map.csv"
TERMS_FILE = RESULTS / "07_provisional_entities/07_terms.csv"
JINA_FILE = RESULTS / "06_relation_evidence/06_relation_evidence.csv"
WD_ONLY_FILE = RESULTS / "06_relation_evidence/06_wikidata_only_pairs.csv"
ALIGN_FILE = RESULTS / "08_source_alignment/08_1_cross_source_pairs.csv"

OUT.mkdir(parents=True, exist_ok=True)


def norm(s):
    return " ".join(str(s or "").split())


def boolean(x):
    return str(x).strip().lower() in {"1", "true", "yes", "y"}


def number(x):
    try:
        n = float(x)
        return n if math.isfinite(n) else None
    except (ValueError, TypeError):
        return None


def integer(x):
    n = number(x)
    return int(n) if n is not None else None


def csv_rows(path, required=(), optional=False):
    if not path.exists():
        if optional:
            print(f"[선택 입력 없음] {path.name}")
            return
        raise FileNotFoundError(path)

    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = set(required) - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"{path.name}: 누락 컬럼 {sorted(missing)}")
        yield from reader


def write_csv(path, rows, fields):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(
            f, fieldnames=fields, extrasaction="ignore"
        )
        writer.writeheader()
        writer.writerows(rows)


def json_value(value):
    if not value:
        return []
    try:
        obj = json.loads(value)
        return obj if isinstance(obj, list) else [obj]
    except (ValueError, TypeError):
        return []


def canonical_pair(a, b):
    return tuple(sorted((a, b)))


def main():
    # 1. 단어 → 임시 엔터티
    term_to_entity = {}
    term_info = {}

    for row in csv_rows(
        TERMS_FILE, {"term", "term_status", "risk_flags"}
    ):
        key = norm(row["term"])
        term_info[key] = {
            "status": row["term_status"],
            "risk": set(filter(None, row["risk_flags"].split("|"))),
            "type": row.get("entity_type_candidate", ""),
        }

    for row in csv_rows(
        MAP_FILE, {"term", "entity_uid"}
    ):
        key = norm(row["term"])
        eid = row["entity_uid"]

        if key in term_to_entity and term_to_entity[key] != eid:
            raise ValueError(f"한 단어가 여러 엔터티에 매핑됨: {key}")

        term_to_entity[key] = eid

    # 각 엔터티의 모든 원본 단어와 위험 신호 보존
    entity_terms = defaultdict(set)
    entity_risks = defaultdict(set)
    entity_types = defaultdict(set)

    for term, eid in term_to_entity.items():
        entity_terms[eid].add(term)
        info = term_info.get(term, {})
        entity_risks[eid].update(info.get("risk", set()))
        if info.get("type"):
            entity_types[eid].add(info["type"])

    # 2. 엔터티 쌍별 근거 누적
    pairs = {}
    unmapped = []
    internal = []
    source_counts = Counter()

    def get_pair(ea, eb):
        key = canonical_pair(ea, eb)
        if key not in pairs:
            pairs[key] = {
                "entity_a": key[0],
                "entity_b": key[1],
                "sources": set(),
                "term_pairs": set(),
                "jina_rows": 0,
                "jina_mutual": False,
                "jina_mutual_top1": False,
                "jina_max_similarity": None,
                "jina_best_rank_a": None,
                "jina_best_rank_b": None,
                "jina_cross_lingual": False,
                "jina_lexical_overlap": False,
                "jina_data_issue": False,
                "cross_source_rows": 0,
                "cross_source_cooccurrence": 0,
                "cross_source_best_dice": None,
                "cross_source_best_lift": None,
                "cross_source_mutual_rank1": False,
                "cross_source_max_support_mutual": 0,
                "wikidata_shared_qids": set(),
                "wikidata_p279": set(),
                "wikidata_p361": set(),
                "wikidata_signal_types": set(),
            }
        return pairs[key]

    def route(source, a, b, raw):
        a = norm(a)
        b = norm(b)

        if not a or not b or a == b:
            source_counts[f"{source}_empty_or_identical"] += 1
            return None

        ea = term_to_entity.get(a)
        eb = term_to_entity.get(b)

        if not ea or not eb:
            reasons = []
            for term, eid in [(a, ea), (b, eb)]:
                if not eid:
                    status = term_info.get(term, {}).get(
                        "status", "NOT_IN_DICTIONARY"
                    )
                    reasons.append(f"{term}:{status}")

            unmapped.append({
                "source": source,
                "term_a": a,
                "term_b": b,
                "unmapped_reason": "|".join(reasons),
                "source_evidence": json.dumps(
                    raw, ensure_ascii=False
                ),
            })
            source_counts[f"{source}_unmapped"] += 1
            return None

        if ea == eb:
            internal.append({
                "source": source,
                "term_a": a,
                "term_b": b,
                "entity_uid": ea,
            })
            source_counts[f"{source}_internal"] += 1
            return None

        p = get_pair(ea, eb)
        p["sources"].add(source)
        p["term_pairs"].add(canonical_pair(a, b))
        source_counts[f"{source}_mapped"] += 1
        return p

    # 3. Wikidata 근거 병합
    def add_wikidata(p, row):
        found = False

        for qid in json_value(row.get("shared_qid_candidates", "")):
            if isinstance(qid, str) and qid.startswith("Q"):
                p["wikidata_shared_qids"].add(qid)
                found = True

        for field, target in [
            ("p279_evidence", "wikidata_p279"),
            ("p361_evidence", "wikidata_p361"),
        ]:
            for obj in json_value(row.get(field, "")):
                p[target].add(json.dumps(
                    obj, ensure_ascii=False, sort_keys=True
                ))
                found = True

        signals = row.get("wikidata_signal_types", "")
        if signals:
            parsed = json_value(signals)
            if parsed:
                for s in parsed:
                    if isinstance(s, str):
                        p["wikidata_signal_types"].add(s)
            else:
                p["wikidata_signal_types"].update(
                    s.strip()
                    for s in signals.replace("|", ",").split(",")
                    if s.strip()
                )

        if found or p["wikidata_signal_types"]:
            p["sources"].add("WIKIDATA")

    # 4. 기존 06 Jina 후보 (Wikidata 보강 포함)
    for row in csv_rows(
        JINA_FILE, {"term_a", "term_b"}
    ):
        p = route(
            "JINA", row["term_a"], row["term_b"], row
        )
        if p is None:
            continue

        p["jina_rows"] += 1

        mutual = boolean(row.get("is_mutual"))
        r1 = integer(row.get("rank_a_to_b"))
        r2 = integer(row.get("rank_b_to_a"))
        sim = number(row.get("similarity_max"))

        p["jina_mutual"] |= mutual
        p["jina_mutual_top1"] |= (
            mutual and r1 == 1 and r2 == 1
        )
        p["jina_cross_lingual"] |= boolean(
            row.get("is_cross_lingual")
        )
        p["jina_lexical_overlap"] |= boolean(
            row.get("has_lexical_overlap")
        )
        p["jina_data_issue"] |= boolean(
            row.get("has_data_issue")
        )

        old_sim = p["jina_max_similarity"]
        if sim is not None and (
            old_sim is None or sim > old_sim
        ):
            p["jina_max_similarity"] = sim
            p["jina_best_rank_a"] = r1
            p["jina_best_rank_b"] = r2

        add_wikidata(p, row)

    # 5. 06 Wikidata 전용 후보
    for row in csv_rows(
        WD_ONLY_FILE, {"term_a", "term_b"}, optional=True
    ):
        p = route(
            "WIKIDATA_ONLY",
            row["term_a"], row["term_b"], row
        )
        if p is not None:
            add_wikidata(p, row)
            p["sources"].add("WIKIDATA")

    # 6. 08-1 출처 간 대응 후보
    for row in csv_rows(
        ALIGN_FILE, {"kmdb_term", "tmdb_term", "cooccurrence"}
    ):
        p = route(
            "CROSS_SOURCE",
            row["kmdb_term"], row["tmdb_term"], row
        )
        if p is None:
            continue

        count = integer(row.get("cooccurrence")) or 0
        dice = number(row.get("dice"))
        lift = number(row.get("lift"))
        mutual = boolean(row.get("mutual_rank1"))

        p["cross_source_rows"] += 1
        p["cross_source_cooccurrence"] += count
        p["cross_source_mutual_rank1"] |= mutual

        if mutual:
            p["cross_source_max_support_mutual"] = max(
                p["cross_source_max_support_mutual"], count
            )

        for field, value in [
            ("cross_source_best_dice", dice),
            ("cross_source_best_lift", lift),
        ]:
            old = p[field]
            if value is not None and (old is None or value > old):
                p[field] = value

    # 7. 평가용 후보 그룹만 부여 (관계 유형 확정 아님)
    def bucket(p):
        has_jina = "JINA" in p["sources"]
        has_cross = "CROSS_SOURCE" in p["sources"]
        has_wd = "WIKIDATA" in p["sources"]

        if (
            has_jina and has_cross
            and p["jina_mutual_top1"]
            and p["cross_source_max_support_mutual"] >= 3
        ):
            return "JINA_TOP1_AND_CROSS_SOURCE_STRONG"

        if has_jina and has_cross:
            return "JINA_AND_CROSS_SOURCE"

        if has_wd and has_jina:
            return "JINA_AND_WIKIDATA"

        if has_wd and has_cross:
            return "CROSS_SOURCE_AND_WIKIDATA"

        if has_wd:
            return "WIKIDATA_EVIDENCE"

        if has_cross:
            return "CROSS_SOURCE_ONLY"

        if p["jina_mutual_top1"]:
            return "JINA_MUTUAL_TOP1"

        if p["jina_mutual"]:
            return "JINA_MUTUAL"

        return "JINA_OTHER"

    # 8. CSV 직렬화
    output = []
    bucket_counts = Counter()
    evidence_overlap = Counter()

    for key, p in sorted(pairs.items()):
        ea, eb = key
        risks = entity_risks[ea] | entity_risks[eb]
        b = bucket(p)

        bucket_counts[b] += 1
        evidence_overlap[
            "+".join(sorted(p["sources"]))
        ] += 1

        output.append({
            "entity_a": ea,
            "entity_b": eb,
            "entity_a_terms": json.dumps(
                sorted(entity_terms[ea]), ensure_ascii=False
            ),
            "entity_b_terms": json.dumps(
                sorted(entity_terms[eb]), ensure_ascii=False
            ),
            "entity_a_types": "|".join(
                sorted(entity_types[ea])
            ),
            "entity_b_types": "|".join(
                sorted(entity_types[eb])
            ),
            "supporting_term_pairs": len(p["term_pairs"]),
            "source_types": "|".join(sorted(p["sources"])),
            "evidence_bucket": b,
            "jina_rows": p["jina_rows"],
            "jina_mutual": int(p["jina_mutual"]),
            "jina_mutual_top1": int(p["jina_mutual_top1"]),
            "jina_max_similarity": p["jina_max_similarity"],
            "jina_best_rank_a": p["jina_best_rank_a"],
            "jina_best_rank_b": p["jina_best_rank_b"],
            "jina_cross_lingual": int(
                p["jina_cross_lingual"]
            ),
            "jina_lexical_overlap": int(
                p["jina_lexical_overlap"]
            ),
            "jina_data_issue": int(p["jina_data_issue"]),
            "cross_source_rows": p["cross_source_rows"],
            "cross_source_cooccurrence":
                p["cross_source_cooccurrence"],
            "cross_source_best_dice":
                p["cross_source_best_dice"],
            "cross_source_best_lift":
                p["cross_source_best_lift"],
            "cross_source_mutual_rank1": int(
                p["cross_source_mutual_rank1"]
            ),
            "cross_source_max_support_mutual":
                p["cross_source_max_support_mutual"],
            "wikidata_shared_qids": json.dumps(
                sorted(p["wikidata_shared_qids"]),
                ensure_ascii=False
            ),
            "wikidata_p279": json.dumps(
                [json.loads(x) for x in sorted(p["wikidata_p279"])],
                ensure_ascii=False
            ),
            "wikidata_p361": json.dumps(
                [json.loads(x) for x in sorted(p["wikidata_p361"])],
                ensure_ascii=False
            ),
            "wikidata_signal_types": "|".join(
                sorted(p["wikidata_signal_types"])
            ),
            "risk_flags": "|".join(sorted(risks)),
            "candidate_status": "CANDIDATE",
            "accepted_relation_type": "",
        })

    fields = list(output[0]) if output else [
        "entity_a", "entity_b", "candidate_status"
    ]

    write_csv(
        OUT / "08_2_entity_relation_candidates.csv",
        output, fields
    )

    write_csv(
        OUT / "08_2_unmapped_candidates.csv",
        unmapped,
        ["source", "term_a", "term_b",
         "unmapped_reason", "source_evidence"],
    )

    write_csv(
        OUT / "08_2_internal_pairs.csv",
        internal,
        ["source", "term_a", "term_b", "entity_uid"],
    )

    report = {
        "dictionary_terms": len(term_info),
        "mapped_terms": len(term_to_entity),
        "unique_entity_relation_candidates": len(output),
        "unmapped_evidence_rows": len(unmapped),
        "internal_evidence_rows": len(internal),
        "source_processing_counts": dict(source_counts),
        "evidence_bucket_counts": dict(bucket_counts),
        "source_overlap_counts": dict(evidence_overlap),
        "with_jina_and_cross_source": sum(
            "JINA" in p["sources"]
            and "CROSS_SOURCE" in p["sources"]
            for p in pairs.values()
        ),
        "with_wikidata_evidence": sum(
            "WIKIDATA" in p["sources"]
            for p in pairs.values()
        ),
        "with_any_risk_flags": sum(
            bool(entity_risks[p["entity_a"]]
                 | entity_risks[p["entity_b"]])
            for p in pairs.values()
        ),
        "auto_approved_relations": 0,
        "database_modified": False,
    }

    with (OUT / "08_2_report.json").open(
        "w", encoding="utf-8"
    ) as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print("\n=== 08-2 관계 후보 통합 완료 ===")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print("\n저장 위치:", OUT.resolve())


if __name__ == "__main__":
    main()
