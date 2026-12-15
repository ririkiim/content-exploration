
import argparse
import csv
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path


def read_csv(path, required):
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        columns = set(reader.fieldnames or [])
        missing = required - columns

        if missing:
            raise ValueError(
                f"{path}: 필수 컬럼 누락 {sorted(missing)}"
            )

        return list(reader), list(reader.fieldnames or [])


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def clean(value):
    return (value or "").strip()


def write_csv(path, rows, columns):
    path.parent.mkdir(parents=True, exist_ok=True)

    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=columns,
            extrasaction="ignore",
        )
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--candidates", required=True)
    parser.add_argument("--contexts", required=True)
    parser.add_argument(
        "--direct-evidence",
        help=(
            "선택 입력: term,qid,evidence_source,evidence_id "
            "컬럼을 가진, 외부에서 검증한 직접 식별자 CSV"
        ),
    )
    parser.add_argument(
        "--output-dir",
        default="staging/entity/07_2",
    )
    args = parser.parse_args()

    candidate_path = Path(args.candidates)
    context_path = Path(args.contexts)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    candidates, original_columns = read_csv(
        candidate_path,
        {"term", "qid", "candidate_route", "type_status"},
    )

    contexts, _ = read_csv(
        context_path,
        {"term", "content_id"},
    )

    contexts_by_term = defaultdict(list)

    for row in contexts:
        term = clean(row["term"])
        if term:
            contexts_by_term[term].append(row)

    evidence_by_term = defaultdict(set)
    evidence_sources = defaultdict(set)

    if args.direct_evidence:
        evidence, _ = read_csv(
            Path(args.direct_evidence),
            {"term", "qid", "evidence_source", "evidence_id"},
        )

        for row in evidence:
            term = clean(row["term"])
            qid = clean(row["qid"])
            source = clean(row["evidence_source"])
            evidence_id = clean(row["evidence_id"])

            if not all((term, qid, source, evidence_id)):
                continue

            evidence_by_term[term].add(qid)
            evidence_sources[(term, qid)].add(
                f"{source}:{evidence_id}"
            )

    candidate_qids_by_term = defaultdict(set)

    for row in candidates:
        candidate_qids_by_term[clean(row["term"])].add(
            clean(row["qid"])
        )

    output_rows = []
    counts = Counter()

    for row in candidates:
        term = clean(row["term"])
        qid = clean(row["qid"])
        term_contexts = contexts_by_term.get(term, [])
        direct_qids = evidence_by_term.get(term, set())

        has_context = bool(term_contexts)
        has_description = bool(
            clean(row.get("description_ko"))
            or clean(row.get("description_en"))
        )
        has_competition = (
            len(candidate_qids_by_term[term]) > 1
        )

        if qid in direct_qids:
            status = "DIRECT_ID_MATCH"
            reason = "VERIFIED_EXTERNAL_IDENTIFIER"

        elif direct_qids:
            # 직접 식별자가 가리키는 QID와 후보가 다름.
            # 동일 키워드에 다른 의미가 존재할 가능성은 남김.
            status = "EVIDENCE_CONFLICT"
            reason = "DIFFERENT_DIRECT_IDENTIFIER"

        elif has_context:
            status = "CONTEXT_REVIEW"
            reason = "SEMANTIC_RELATION_NOT_VERIFIED"

        else:
            status = "NO_CONTEXT"
            reason = "CONTENT_CONTEXT_UNAVAILABLE"

        item = row.copy()
        item.update({
            "validation_status": status,
            "validation_reason": reason,
            "context_count": len(term_contexts),
            "has_overview": int(
                any(
                    clean(c.get("overview"))
                    for c in term_contexts
                )
            ),
            "has_description": int(has_description),
            "has_competition_07": int(has_competition),
            "direct_evidence": "|".join(
                sorted(evidence_sources.get((term, qid), set()))
            ),
            "semantic_relation": "",
            "semantic_relation_verified": 0,
        })

        output_rows.append(item)
        counts[status] += 1

    if len(output_rows) != len(candidates):
        raise RuntimeError("후보 행 보존 실패")

    extra_columns = [
        "validation_status",
        "validation_reason",
        "context_count",
        "has_overview",
        "has_description",
        "has_competition_07",
        "direct_evidence",
        "semantic_relation",
        "semantic_relation_verified",
    ]

    output_columns = [
        c for c in original_columns
        if c not in extra_columns
    ] + extra_columns

    write_csv(
        output_dir / "07_2_validated_candidates.csv",
        output_rows,
        output_columns,
    )

    # 이후 LLM 실험 또는 수동 검토를 위한 별도 큐.
    # LLM을 반드시 호출하라는 의미는 아님.
    review_rows = [
        row for row in output_rows
        if row["validation_status"] == "CONTEXT_REVIEW"
    ]

    write_csv(
        output_dir / "07_2_context_review_queue.csv",
        review_rows,
        output_columns,
    )

    report = {
        "step": "07_2",
        "version": "07_2_v1",
        "candidate_input_sha256": sha256_file(candidate_path),
        "context_input_sha256": sha256_file(context_path),
        "direct_evidence_input_sha256": (
            sha256_file(Path(args.direct_evidence))
            if args.direct_evidence else None
        ),
        "input_candidates": len(candidates),
        "output_candidates": len(output_rows),
        "validation_status_counts": dict(sorted(counts.items())),
        "semantic_relations_auto_approved": 0,
        "llm_calls": 0,
        "note": (
            "Validation statuses describe available evidence. "
            "No semantic relation or QID is automatically approved."
        ),
    }

    with open(
        output_dir / "07_2_report.json",
        "w",
        encoding="utf-8",
    ) as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print("=== 07-2 규칙 기반 검증 ===")
    print("입력 후보:", len(candidates))
    print("출력 후보:", len(output_rows))

    for status, count in sorted(counts.items()):
        print(f"{status}: {count}")

    print("의미 관계 자동 승인: 0")
    print("LLM 호출: 0")
    print("저장:", output_dir.resolve())


if __name__ == "__main__":
    main()
