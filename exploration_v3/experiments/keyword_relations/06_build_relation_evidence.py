
#!/usr/bin/env python3
"""06: Jina + 기존 Wikidata 후보 근거 결합. 자동 승인 없음."""

import csv
import json
import re
from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path

HERE = Path(__file__).resolve().parent
V3 = HERE.parents[1]
RESULTS = HERE / "results"

TERMS = RESULTS / "dictionary_terms.csv"
PAIRS = RESULTS / "dictionary_relation_candidates.csv"
WIKIDATA = V3 / "staging/entity/06_2/06_2_ranked_candidates.csv"
METADATA_CACHE = V3 / "staging/entity/05_wikidata_cache.jsonl"

OUT = RESULTS / "06_relation_evidence"
OUT.mkdir(parents=True, exist_ok=True)

EXTRA_COLUMNS = [
    "shared_qid_candidates",
    "p279_evidence",
    "p361_evidence",
    "wikidata_signal_types",
    "short_term_risk",
    "relation_status",
]


def normalize(value):
    return " ".join(str(value or "").split())


def read_csv(path, required):
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        columns = reader.fieldnames or []
        missing = set(required) - set(columns)
        if missing:
            raise ValueError(
                f"{path}: 누락 컬럼 {sorted(missing)}"
            )
        return list(reader), columns


def parse_qids(value):
    """JSON 배열, 구분자 문자열에서 QID 추출."""
    if value is None:
        return set()

    if isinstance(value, list):
        return {
            qid
            for item in value
            for qid in parse_qids(item)
        }

    if isinstance(value, dict):
        return parse_qids(value.get("id", ""))

    raw = str(value).strip()
    if not raw:
        return set()

    try:
        parsed = json.loads(raw)
        if isinstance(parsed, (list, dict)):
            return parse_qids(parsed)
    except (ValueError, TypeError):
        pass

    return set(re.findall(r"\bQ[1-9][0-9]*\b", raw))


def claim_qids(entity, prop):
    result = set()

    for claim in entity.get("claims", {}).get(prop, []):
        snak = claim.get("mainsnak", {})
        value = snak.get("datavalue", {}).get("value", {})
        if isinstance(value, dict):
            qid = value.get("id")
            if qid and re.fullmatch(r"Q[1-9][0-9]*", qid):
                result.add(qid)

    return result


def load_metadata_cache():
    entities = {}
    if not METADATA_CACHE.exists():
        return entities

    with METADATA_CACHE.open(encoding="utf-8") as f:
        for line_no, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"메타데이터 캐시 {line_no}행 손상"
                ) from exc

            if (
                row.get("status") == "success"
                and isinstance(row.get("entity"), dict)
                and row.get("qid")
            ):
                entities[row["qid"]] = row["entity"]

    return entities


def empty_evidence():
    return {
        "shared": set(),
        "p279": set(),
        "p361": set(),
    }


def main():
    terms, _ = read_csv(TERMS, {"term_id", "term"})
    pairs, pair_columns = read_csv(
        PAIRS, {"term_a_id", "term_b_id"}
    )
    wiki, _ = read_csv(WIKIDATA, {"term", "qid"})

    # 원본 표기는 유지하고 매칭 키만 정리한다.
    term_by_key = {}
    term_by_id = {}

    for row in terms:
        key = normalize(row["term"])
        tid = row["term_id"]

        if key in term_by_key or tid in term_by_id:
            raise ValueError("키워드 키 또는 term_id 중복")

        term_by_key[key] = row
        term_by_id[tid] = row

    # term -> 후보 QID 집합. 확정 매핑이 아님.
    term_qids = defaultdict(set)
    qid_terms = defaultdict(set)
    qid_properties = defaultdict(
        lambda: {"P279": set(), "P361": set()}
    )

    unmatched = set()

    for row in wiki:
        term = term_by_key.get(normalize(row["term"]))
        qid = row["qid"].strip()

        if not term:
            unmatched.add(row["term"])
            continue

        if not re.fullmatch(r"Q[1-9][0-9]*", qid):
            continue

        tid = term["term_id"]
        term_qids[tid].add(qid)
        qid_terms[qid].add(tid)

        for prop in ("P279", "P361"):
            qid_properties[qid][prop].update(
                parse_qids(row.get(prop, ""))
            )

    # 기존 메타데이터 캐시에 있는 속성도 활용한다.
    metadata = load_metadata_cache()
    for qid in qid_terms:
        entity = metadata.get(qid)
        if not entity:
            continue
        for prop in ("P279", "P361"):
            qid_properties[qid][prop].update(
                claim_qids(entity, prop)
            )

    evidence = defaultdict(empty_evidence)

    def pair_key(a, b):
        return tuple(sorted((a, b), key=lambda x: int(x)))

    # 서로 다른 키워드가 같은 QID를 후보로 갖는 경우
    for qid, ids in qid_terms.items():
        for a, b in combinations(
            sorted(ids, key=int), 2
        ):
            evidence[pair_key(a, b)]["shared"].add(qid)

    # Wikidata 개념 관계:
    # P279: 하위 개념 -> 상위 개념
    # P361: 부분 -> 전체
    for child_qid, properties in qid_properties.items():
        child_terms = qid_terms[child_qid]

        for prop, field in [
            ("P279", "p279"),
            ("P361", "p361"),
        ]:
            for parent_qid in properties[prop]:
                parent_terms = qid_terms.get(parent_qid, set())

                for child_tid in child_terms:
                    for parent_tid in parent_terms:
                        if child_tid == parent_tid:
                            continue

                        k = pair_key(child_tid, parent_tid)

                        # 방향을 포함한 증거 보존
                        evidence[k][field].add(
                            (
                                child_tid,
                                parent_tid,
                                child_qid,
                                parent_qid,
                            )
                        )

    def decorate(row, a, b):
        ev = evidence.get(
            pair_key(a["term_id"], b["term_id"]),
            empty_evidence(),
        )

        signals = []
        if ev["shared"]:
            signals.append("SHARED_QID_CANDIDATE")
        if ev["p279"]:
            signals.append("WIKIDATA_P279")
        if ev["p361"]:
            signals.append("WIKIDATA_P361")

        def relations(items):
            return json.dumps(
                [
                    {
                        "from_term": term_by_id[x[0]]["term"],
                        "to_term": term_by_id[x[1]]["term"],
                        "from_qid": x[2],
                        "to_qid": x[3],
                    }
                    for x in sorted(items)
                ],
                ensure_ascii=False,
            )

        # 글자 수는 배제 기준이 아니라 위험 특징
        def short_risk(term):
            compact = re.sub(r"\s+", "", term)
            korean = re.fullmatch(r"[가-힣]+", compact)
            return (
                len(compact) <= 2
                if korean else len(compact) <= 3
            )

        return {
            **row,
            "shared_qid_candidates": json.dumps(
                sorted(ev["shared"]), ensure_ascii=False
            ),
            "p279_evidence": relations(ev["p279"]),
            "p361_evidence": relations(ev["p361"]),
            "wikidata_signal_types": "|".join(signals),
            "short_term_risk": int(
                short_risk(a["term"])
                or short_risk(b["term"])
            ),
            "relation_status": "PROPOSED",
        }

    existing = set()
    enriched = []
    counts = Counter()

    for row in pairs:
        a = term_by_id.get(row["term_a_id"])
        b = term_by_id.get(row["term_b_id"])

        if a is None or b is None:
            raise ValueError("사전에 존재하지 않는 term_id")

        k = pair_key(a["term_id"], b["term_id"])
        if k in existing:
            raise ValueError("중복된 Jina 키워드 쌍")
        existing.add(k)

        item = decorate(row, a, b)
        enriched.append(item)

        if item["wikidata_signal_types"]:
            counts["jina_with_wikidata"] += 1
        if item["short_term_risk"]:
            counts["short_risk_pairs"] += 1

    # Jina Top-10에 없었던 Wikidata 후보 쌍도 보존
    wiki_only = []

    for k in sorted(
        set(evidence) - existing,
        key=lambda x: (int(x[0]), int(x[1])),
    ):
        a, b = (term_by_id[x] for x in k)

        item = decorate(
            {
                "term_a_id": a["term_id"],
                "term_b_id": b["term_id"],
                "term_a": a["term"],
                "term_b": b["term"],
                "generation_method": "WIKIDATA_CANDIDATE",
            },
            a, b,
        )
        wiki_only.append(item)

    def write_csv(path, rows, columns):
        with path.open(
            "w", encoding="utf-8-sig", newline=""
        ) as f:
            writer = csv.DictWriter(
                f, fieldnames=columns, extrasaction="ignore"
            )
            writer.writeheader()
            writer.writerows(rows)

    write_csv(
        OUT / "06_relation_evidence.csv",
        enriched,
        pair_columns + EXTRA_COLUMNS,
    )

    write_csv(
        OUT / "06_wikidata_only_pairs.csv",
        wiki_only,
        [
            "term_a_id", "term_b_id",
            "term_a", "term_b",
            "generation_method",
        ] + EXTRA_COLUMNS,
    )

    report = {
        "dictionary_terms": len(terms),
        "wikidata_candidate_rows": len(wiki),
        "terms_with_qid_candidates": len(term_qids),
        "unique_candidate_qids": len(qid_terms),
        "metadata_cache_qids": len(metadata),
        "jina_pairs": len(enriched),
        "jina_pairs_with_wikidata": counts[
            "jina_with_wikidata"
        ],
        "wikidata_only_pairs": len(wiki_only),
        "short_risk_jina_pairs": counts[
            "short_risk_pairs"
        ],
        "pairs_sharing_candidate_qid": sum(
            bool(v["shared"]) for v in evidence.values()
        ),
        "pairs_with_p279": sum(
            bool(v["p279"]) for v in evidence.values()
        ),
        "pairs_with_p361": sum(
            bool(v["p361"]) for v in evidence.values()
        ),
        "unmatched_wikidata_terms": sorted(unmatched),
        "all_relations_proposed": True,
        "database_modified": False,
    }

    with (OUT / "06_relation_report.json").open(
        "w", encoding="utf-8"
    ) as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print("\n=== 06 관계 후보 근거 결합 완료 ===")
    for name, value in report.items():
        if isinstance(value, list):
            print(f"{name}: {len(value)}개")
        else:
            print(f"{name}: {value}")

    print(f"\n출력 경로: {OUT}")


if __name__ == "__main__":
    main()
