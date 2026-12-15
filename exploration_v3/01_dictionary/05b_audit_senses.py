
#!/usr/bin/env python3
"""STEP 05-B1: 07-2C 다의어 실험 결과 점검. 사전 수정 없음."""

import csv
import json
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "01_dictionary/output"

CONTENT_TERM = OUT / "dict_content_term.csv"
OUTPUT = OUT / "05b_sense_audit.csv"
REPORT = OUT / "05b_sense_audit_report.json"

# 기존 07-2C 실험 결과 위치
PILOT = ROOT / "staging/entity/07_2/pilot_v2_4/07_2c"

SENSES = PILOT / "07_2c_content_senses.csv"
CATALOG = PILOT / "07_2c_sense_catalog.csv"


def norm(text):
    return " ".join(str(text or "").split())


def read_csv(path, required):
    if not path.exists():
        raise FileNotFoundError(
            f"{path}\n07-2C 파일 위치를 확인하세요."
        )

    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = set(required) - set(reader.fieldnames or [])

        if missing:
            raise ValueError(
                f"{path.name}: 누락 컬럼 {sorted(missing)}"
            )

        return list(reader)


def write_csv(path, rows, fields):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def main():
    content_rows = read_csv(
        CONTENT_TERM,
        {
            "content_id", "term_id",
            "content_term_id", "raw_keyword_normalized"
        }
    )

    senses = read_csv(
        SENSES,
        {"term", "content_id", "status", "sense_id"}
    )

    catalog = read_csv(
        CATALOG,
        {
            "term", "sense_id", "sense_label",
            "sense_meaning", "resolved_content_count"
        }
    )

    # 1. 현재 사전의 작품-단어 연결 조회
    by_term_content = defaultdict(list)
    term_ids = defaultdict(set)

    for row in content_rows:
        term = norm(row["raw_keyword_normalized"])
        content = row["content_id"].strip()

        by_term_content[(term, content)].append(
            row["content_term_id"]
        )
        term_ids[term].add(row["term_id"])

    # 2. 실험에서 제시한 의미 후보
    catalog_by_term = defaultdict(dict)

    for row in catalog:
        term = norm(row["term"])
        sid = row["sense_id"].strip()

        if sid in catalog_by_term[term]:
            raise ValueError(
                f"중복 의미 후보: {term} / {sid}"
            )

        catalog_by_term[term][sid] = row

    # 3. 작품별 의미 판별 결과 모으기
    contexts = defaultdict(list)

    for row in senses:
        key = (
            norm(row["term"]),
            row["content_id"].strip()
        )
        contexts[key].append(row)

    term_stats = defaultdict(lambda: {
        "resolved": 0,
        "ambiguous": 0,
        "insufficient": 0,
        "matched": 0,
        "unmatched": 0,
        "matched_resolved": 0,
        "multi_sense_contexts": 0,
        "invalid_contexts": 0,
        "observed_senses": set(),
        "matched_senses": set(),
        "content_term_rows": set(),
    })

    unmatched_examples = []
    invalid_examples = []
    status_counts = Counter()

    for (term, content), rows in sorted(contexts.items()):
        stats = term_stats[term]
        statuses = {r["status"].strip().upper() for r in rows}

        if len(statuses) != 1:
            raise ValueError(
                f"작품별 상태 충돌: {term} / {content}"
            )

        status = next(iter(statuses))
        if status not in {
            "RESOLVED", "AMBIGUOUS", "INSUFFICIENT"
        }:
            raise ValueError(
                f"알 수 없는 상태: {term} / {content}: {status}"
            )

        status_counts[status] += 1
        stats[status.lower()] += 1

        ids = by_term_content.get((term, content), [])
        matched = bool(ids)

        if matched:
            stats["matched"] += 1
            stats["content_term_rows"].update(ids)
        else:
            stats["unmatched"] += 1
            unmatched_examples.append({
                "term": term,
                "content_id": content,
                "status": status,
            })

        sids = {
            r["sense_id"].strip()
            for r in rows
            if r["sense_id"].strip()
        }

        if status == "RESOLVED":
            if not sids:
                stats["invalid_contexts"] += 1
                invalid_examples.append({
                    "term": term,
                    "content_id": content,
                    "reason": "RESOLVED_WITHOUT_SENSE",
                })

            if len(sids) > 1:
                stats["multi_sense_contexts"] += 1

            stats["observed_senses"].update(sids)

            if matched:
                stats["matched_resolved"] += 1
                stats["matched_senses"].update(sids)

        elif sids:
            stats["invalid_contexts"] += 1
            invalid_examples.append({
                "term": term,
                "content_id": content,
                "reason": "UNRESOLVED_WITH_SENSE",
            })

    # 4. 단어별 의미 분리 필요성 분류
    results = []
    decisions = Counter()

    all_terms = sorted(
        set(term_stats) | set(catalog_by_term)
    )

    for term in all_terms:
        s = term_stats[term]
        catalog_senses = catalog_by_term[term]

        observed_count = len(s["observed_senses"])

        if s["invalid_contexts"]:
            decision = "INVALID_REVIEW"
        elif s["multi_sense_contexts"]:
            decision = "MULTI_SENSE_CONTEXT_REVIEW"
        elif observed_count >= 2:
            decision = "SPLIT_CANDIDATE"
        elif observed_count == 1:
            decision = "ONE_OBSERVED_SENSE"
        else:
            decision = "NO_RESOLVED_SENSE"

        decisions[decision] += 1

        results.append({
            "term": term,
            "term_id": "|".join(sorted(term_ids.get(term, set()))),
            "candidate_sense_count": len(catalog_senses),
            "observed_sense_count": observed_count,
            "observed_sense_ids": "|".join(
                sorted(s["observed_senses"])
            ),
            "resolved_contexts": s["resolved"],
            "ambiguous_contexts": s["ambiguous"],
            "insufficient_contexts": s["insufficient"],
            "matched_contexts": s["matched"],
            "unmatched_contexts": s["unmatched"],
            "matched_resolved_contexts": s["matched_resolved"],
            "matched_sense_count": len(s["matched_senses"]),
            "multi_sense_contexts": s["multi_sense_contexts"],
            "invalid_contexts": s["invalid_contexts"],
            "matched_content_term_rows": len(s["content_term_rows"]),
            "decision": decision,
        })

    report = {
        "experiment_terms": len(all_terms),
        "unique_content_contexts": len(contexts),
        "status_counts": dict(status_counts),
        "decision_counts": dict(decisions),
        "matched_contexts": sum(
            x["matched_contexts"] for x in results
        ),
        "unmatched_contexts": sum(
            x["unmatched_contexts"] for x in results
        ),
        "matched_resolved_contexts": sum(
            x["matched_resolved_contexts"] for x in results
        ),
        "unmatched_examples": unmatched_examples[:30],
        "invalid_examples": invalid_examples[:30],
        "llm_calls": 0,
        "concepts_created": 0,
        "database_modified": False,
    }

    if sum(status_counts.values()) != len(contexts):
        raise ValueError("작품 문맥 집계 불일치")

    OUT.mkdir(parents=True, exist_ok=True)

    fields = list(results[0]) if results else ["term"]
    write_csv(OUTPUT, results, fields)

    REPORT.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print("\n=== STEP 05-B1 다의어 실험 점검 ===")
    print(json.dumps(report, ensure_ascii=False, indent=2))

    print("\n[실제 의미 분리 후보]")
    for row in results:
        if row["decision"] in {
            "SPLIT_CANDIDATE",
            "MULTI_SENSE_CONTEXT_REVIEW",
        }:
            print(
                row["term"],
                "| 관찰된 의미:", row["observed_sense_count"],
                "| 매핑된 판정:", row["matched_resolved_contexts"],
                "| 상태:", row["decision"],
            )

    print("\n결과:", OUTPUT)


if __name__ == "__main__":
    main()
