
#!/usr/bin/env python3
"""STEP 05-E: 전체 단어의 다의어 위험 신호 수집.

- LLM 호출 없음
- DB 수정 없음
- 개념 생성 없음
- KEEP/SPLIT 정책 변경 없음
- 복수 QID는 검토 신호일 뿐, 분리 확정 근거가 아님
"""

import argparse
import csv
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "output"

TERMS = OUT / "dict_terms.csv"
CONTENT_TERMS = OUT / "dict_content_term.csv"
POLICY = OUT / "05c_term_policy.csv"

ALL_OUTPUT = OUT / "05e_all_terms_audit.csv"
CANDIDATES = OUT / "05e_polysemy_candidates.csv"
REPORT = OUT / "05e_report.json"

QID_PATTERN = re.compile(r"^Q[1-9][0-9]*$")
ONE_HANGUL = re.compile(r"^[가-힣]$")


def norm(value):
    return " ".join(str(value or "").strip().split())


def read_csv(path):
    if not path.exists():
        raise FileNotFoundError(f"파일 없음: {path}")

    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        return list(reader), reader.fieldnames or []


def choose_col(fields, candidates, label, explicit=None):
    if explicit:
        if explicit not in fields:
            raise ValueError(
                f"{label}: 지정한 컬럼 {explicit!r} 없음\n"
                f"실제 컬럼: {fields}"
            )
        return explicit

    for name in candidates:
        if name in fields:
            return name

    raise ValueError(
        f"{label}: 사용 가능한 컬럼을 찾지 못함\n"
        f"실제 컬럼: {fields}"
    )


def optional_col(fields, candidates):
    return next(
        (name for name in candidates if name in fields),
        None
    )


def write_csv(path, rows, fields):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def load_qids(path, term_col=None, qid_col=None):
    """선택적으로 외부 QID 후보 파일 사용.

    검토 전 QID라도 개수는 기록하되,
    자동 SPLIT 판정에는 절대 사용하지 않음.
    """
    if not path:
        return {}, None

    rows, fields = read_csv(path)

    tc = choose_col(
        fields,
        ["term", "keyword", "keyword_normalized",
         "keyword_name", "term_text"],
        "QID 파일 단어 컬럼",
        term_col
    )
    qc = choose_col(
        fields,
        ["qid", "wikidata_qid", "candidate_qid",
         "matched_qid", "entity_qid"],
        "QID 파일 QID 컬럼",
        qid_col
    )

    result = defaultdict(set)
    invalid = 0

    for row in rows:
        term = norm(row[tc])
        qid = row[qc].strip().upper()

        if not term or not QID_PATTERN.fullmatch(qid):
            invalid += 1
            continue

        result[term].add(qid)

    return dict(result), {
        "path": str(path),
        "term_column": tc,
        "qid_column": qc,
        "input_rows": len(rows),
        "invalid_or_empty_rows": invalid,
        "note": "QID 다중성은 의미 분리 확정 근거가 아님",
    }


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--qid-file", type=Path,
        help="선택: 단어-QID 매핑 CSV"
    )
    parser.add_argument("--qid-term-col")
    parser.add_argument("--qid-col")
    parser.add_argument("--terms-text-col")

    args = parser.parse_args()

    # 1. 기본 사전
    terms, term_fields = read_csv(TERMS)
    content_rows, content_fields = read_csv(CONTENT_TERMS)
    policies, _ = read_csv(POLICY)

    tid_col = choose_col(
        term_fields, ["term_id"], "사전 term_id"
    )
    text_col = choose_col(
        term_fields,
        ["term", "term_text", "term_name",
         "keyword_normalized", "keyword_name",
         "canonical_term", "normalized_term"],
        "사전 단어",
        args.terms_text_col
    )
    status_col = optional_col(
        term_fields,
        ["status", "term_status", "review_status"]
    )

    for required in ["term_id", "content_id"]:
        if required not in content_fields:
            raise ValueError(
                f"dict_content_term.csv에 {required} 없음"
            )

    policy_by_term = {}
    for row in policies:
        term = norm(row["term"])
        decision = row["decision"].strip().upper()

        if term in policy_by_term:
            raise ValueError(f"중복 정책: {term}")

        if decision not in {"KEEP", "SPLIT"}:
            raise ValueError(f"알 수 없는 결정: {decision}")

        policy_by_term[term] = decision

    # 2. 작품 출현 집계
    contents_by_tid = defaultdict(set)
    source_rows_by_tid = Counter()

    for row in content_rows:
        tid = row["term_id"].strip()
        cid = row["content_id"].strip()

        source_rows_by_tid[tid] += 1

        if cid:
            contents_by_tid[tid].add(cid)

    # 3. Wikidata 매핑은 선택 입력
    qids_by_term, qid_source = load_qids(
        args.qid_file,
        args.qid_term_col,
        args.qid_col
    )

    output = []
    seen_ids = set()
    seen_terms = set()
    matched_policies = set()

    for row in terms:
        tid = row[tid_col].strip()
        term = norm(row[text_col])

        if not tid or not term:
            raise ValueError(
                f"단어 ID 또는 표기가 비어 있음: {row}"
            )

        if tid in seen_ids:
            raise ValueError(f"중복 term_id: {tid}")

        if term in seen_terms:
            raise ValueError(
                f"동일 표기가 여러 term_id에 존재: {term}"
            )

        seen_ids.add(tid)
        seen_terms.add(term)

        status = (
            row[status_col].strip().upper()
            if status_col else ""
        )

        policy = policy_by_term.get(term, "")
        if policy:
            matched_policies.add(term)

        qids = sorted(qids_by_term.get(term, set()))

        flags = []

        if ONE_HANGUL.fullmatch(term):
            flags.append("ONE_HANGUL_CHAR")

        if status == "DEFERRED":
            flags.append("DEFERRED_TERM")

        if len(qids) >= 2:
            flags.append("MULTIPLE_QID_CANDIDATES")

        # 기존 수동 결정이 최우선
        if policy == "KEEP":
            queue_status = "POLICY_KEEP"
            priority = "EXCLUDED"

        elif policy == "SPLIT":
            queue_status = "POLICY_SPLIT"
            priority = "DONE"

        elif flags:
            queue_status = "REVIEW_CANDIDATE"

            # 서로 독립적인 위험 신호를 조합
            # ONE_HANGUL_CHAR + DEFERRED는
            # 사실상 하나의 원인일 수 있음
            groups = set()

            if "ONE_HANGUL_CHAR" in flags or \
               "DEFERRED_TERM" in flags:
                groups.add("SHORT_OR_DEFERRED")

            if "MULTIPLE_QID_CANDIDATES" in flags:
                groups.add("QID_AMBIGUITY")

            priority = (
                "P1" if len(groups) >= 2 else "P2"
            )

        else:
            queue_status = "NOT_FLAGGED"
            priority = "NONE"

        output.append({
            "term_id": tid,
            "term": term,
            "term_status": status,
            "unique_content_count": len(
                contents_by_tid[tid]
            ),
            "source_row_count": source_rows_by_tid[tid],
            "qid_candidate_count": len(qids),
            "qid_candidates": "|".join(qids),
            "risk_flags": "|".join(flags),
            "existing_policy": policy,
            "queue_status": queue_status,
            "review_priority": priority,
            "review_decision": "",
            "review_note": "",
        })

    if matched_policies != set(policy_by_term):
        raise ValueError(
            "정책에 있지만 사전에 없는 단어: "
            f"{sorted(set(policy_by_term) - matched_policies)}"
        )

    unknown_content_terms = (
        set(source_rows_by_tid) - seen_ids
    )
    if unknown_content_terms:
        raise ValueError(
            "작품 연결에 존재하지만 사전에 없는 term_id: "
            f"{len(unknown_content_terms)}개"
        )

    # P1/P2 후보만 별도 출력
    candidates = [
        row for row in output
        if row["queue_status"] == "REVIEW_CANDIDATE"
    ]

    candidates.sort(
        key=lambda row: (
            0 if row["review_priority"] == "P1" else 1,
            -row["unique_content_count"],
            row["term"]
        )
    )

    fields = list(output[0]) if output else []

    write_csv(ALL_OUTPUT, output, fields)
    write_csv(CANDIDATES, candidates, fields)

    summary = {
        "total_terms": len(output),
        "queue_status_counts": dict(Counter(
            r["queue_status"] for r in output
        )),
        "review_priority_counts": dict(Counter(
            r["review_priority"] for r in candidates
        )),
        "risk_flag_counts": dict(Counter(
            flag
            for r in output
            for flag in r["risk_flags"].split("|")
            if flag
        )),
        "review_candidate_count": len(candidates),
        "qid_source": qid_source,
        "qid_coverage": (
            "NOT_PROVIDED" if qid_source is None
            else "INPUT_PROVIDED_NOT_SEMANTICALLY_VALIDATED"
        ),
        "llm_calls": 0,
        "new_concepts": 0,
        "automatically_approved_splits": 0,
        "original_files_modified": False,
    }

    REPORT.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )

    print("\n=== STEP 05-E ===")
    print(json.dumps(summary, ensure_ascii=False, indent=2))

    print("\n[우선 검토 후보 상위 20개]")
    for row in candidates[:20]:
        print(
            row["term"],
            "| 작품:", row["unique_content_count"],
            "| 우선순위:", row["review_priority"],
            "| 근거:", row["risk_flags"]
        )

    print("\n전체 점검:", ALL_OUTPUT)
    print("검토 후보:", CANDIDATES)
    print("보고서:", REPORT)


if __name__ == "__main__":
    main()
