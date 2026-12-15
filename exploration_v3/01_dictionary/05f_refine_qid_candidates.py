
#!/usr/bin/env python3
"""STEP 05-F: Wikidata 다의어 후보 정제. 읽기 전용."""

import csv
import json
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "output"

QID_INPUT = (
    HERE.parent
    / "02_entity/outputs/wikidata_06/06_1_candidates.csv"
)
CANDIDATE_INPUT = OUT / "05e_polysemy_candidates.csv"

OUTPUT = OUT / "05f_refined_candidates.csv"
DETAIL = OUT / "05f_qid_candidate_details.csv"
REPORT = OUT / "05f_report.json"


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path, rows, fields):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def main():
    candidates = read_csv(CANDIDATE_INPUT)
    qid_rows = read_csv(QID_INPUT)

    qids_by_term = defaultdict(dict)

    for r in qid_rows:
        term = r["term"].strip()
        qid = r["qid"].strip()

        if not term or not qid:
            continue

        if qid in qids_by_term[term]:
            raise ValueError(f"중복 QID: {term}/{qid}")

        qids_by_term[term][qid] = r

    output = []
    details = []

    for row in candidates:
        term = row["term"]
        qids = list(qids_by_term.get(term, {}).values())

        core = []
        work = []
        alias = []
        others = []

        for q in qids:
            route = q["candidate_route"].strip().upper()
            source = q["match_source"].strip().upper()
            method = q["match_method"].strip().upper()

            # 가장 엄격한 직접 표제어 일치
            is_direct = (
                source == "LABEL" and method == "RAW"
            )

            if route in {"WORK", "DOCUMENT"}:
                category = "WORK_OR_DOCUMENT"
                work.append(q)

            elif is_direct:
                category = "CORE_CANDIDATE"
                core.append(q)

            elif source == "ALIAS":
                category = "ALIAS_CANDIDATE"
                alias.append(q)

            else:
                category = "OTHER_CANDIDATE"
                others.append(q)

            details.append({
                "term": term,
                "qid": q["qid"],
                "label_ko": q["label_ko"],
                "label_en": q["label_en"],
                "description_ko": q["description_ko"],
                "description_en": q["description_en"],
                "candidate_route": route,
                "match_source": source,
                "match_method": method,
                "candidate_class": category,
                "flags": q["flags"],
                "review_reasons": q["review_reasons"],
            })

        if len(core) >= 2:
            result = "MULTIPLE_CORE_CANDIDATES"
        elif len(core) == 1 and len(qids) > 1:
            result = "SINGLE_CORE_WITH_NOISE"
        elif len(core) == 1:
            result = "SINGLE_CORE_CANDIDATE"
        elif qids:
            result = "NO_CORE_CANDIDATE"
        else:
            result = "NO_QID_EVIDENCE"

        output.append({
            **row,
            "qid_refinement": result,
            "core_count": len(core),
            "core_qids": "|".join(
                sorted(q["qid"] for q in core)
            ),
            "core_meanings": " | ".join(
                (
                    q["description_ko"]
                    or q["description_en"]
                    or q["label_ko"]
                    or q["label_en"]
                )[:120]
                for q in core
            ),
            "work_document_count": len(work),
            "alias_count": len(alias),
            "other_count": len(others),
            "refinement_status": "EVIDENCE_ONLY",
        })

    output.sort(key=lambda r: (
        0 if r["qid_refinement"]
             == "MULTIPLE_CORE_CANDIDATES" else 1,
        -int(r["unique_content_count"]),
        r["term"],
    ))

    fields = list(output[0]) if output else []
    detail_fields = list(details[0]) if details else []

    write_csv(OUTPUT, output, fields)
    write_csv(DETAIL, details, detail_fields)

    report = {
        "review_terms": len(output),
        "qid_rows_examined": len(details),
        "refinement_counts": dict(Counter(
            r["qid_refinement"] for r in output
        )),
        "candidate_class_counts": dict(Counter(
            r["candidate_class"] for r in details
        )),
        "auto_split": 0,
        "llm_calls": 0,
        "original_files_modified": False,
    }

    REPORT.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print(json.dumps(report, ensure_ascii=False, indent=2))

    print("\n[복수 일반 의미 후보]")
    for r in output:
        if r["qid_refinement"] == \
                "MULTIPLE_CORE_CANDIDATES":
            print(
                r["term"],
                "|", r["core_qids"],
                "|", r["core_meanings"]
            )


if __name__ == "__main__":
    main()
