
import argparse
import csv
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path


# 06-1 설정
CONFIG = {
    "version": "06_1_v2",
    "target_status": "EXACT_MATCH",
    "uncertain_type_statuses": [
        "UNMAPPED_P31",
        "CLASS_LIKE_INFERRED",
        "NO_P31",
        "HAS_P279_UNCLASSIFIED",
        "MISSING_P31_AND_P279",
        "UNMAPPED_CLASS",
    ],
}

REQUIRED_COLUMNS = {
    "term",
    "qid",
    "status",
    "candidate_route",
    "type_status",
    "match_source",
}

OUTPUT_COLUMNS = [
    "term",
    "qid",
    "label_ko",
    "label_en",
    "description_ko",
    "description_en",
    "match_source",
    "match_method",
    "candidate_route",
    "entity_types",
    "type_status",
    "type_source",
    "P31",
    "P279",
    "flags",
    "candidate_count",
    "has_competition",
    "needs_context",
    "review_reasons",
]

TERM_COLUMNS = [
    "term",
    "candidate_count",
    "unique_qid_count",
    "topic_count",
    "deferred_count",
    "has_competition",
]


def sha256_file(path):
    """입력 파일의 실제 바이트 기준 SHA-256."""
    digest = hashlib.sha256()

    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)

    return digest.hexdigest()


def sha256_config(config):
    """설정 내용이 같으면 동일한 해시를 생성."""
    serialized = json.dumps(
        config,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(
        serialized.encode("utf-8")
    ).hexdigest()


def read_candidates(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)

        missing = REQUIRED_COLUMNS - set(reader.fieldnames or [])

        if missing:
            raise ValueError(
                f"필수 컬럼이 없습니다: {sorted(missing)}"
            )

        return list(reader)


def get_routes(row):
    return {
        value.strip()
        for value in (row.get("candidate_route") or "").split("|")
        if value.strip()
    }


def get_type_status(row):
    return (row.get("type_status") or "").strip()


def prepare_candidates(rows):
    # EXACT_MATCH는 표기 일치이지 의미 확정이 아님.
    # 기존 후보를 제거하거나 QID를 자동 선택하지 않음.
    exact_rows = [
        row.copy()
        for row in rows
        if (row.get("status") or "").strip()
        == CONFIG["target_status"]
    ]

    grouped = defaultdict(list)

    for row in exact_rows:
        grouped[row["term"]].append(row)

    results = []
    term_summary = []

    uncertain_statuses = set(
        CONFIG["uncertain_type_statuses"]
    )

    for term, candidates in sorted(grouped.items()):
        candidate_count = len(candidates)

        qid_counts = Counter(
            row["qid"].strip()
            for row in candidates
        )

        unique_qids = set(qid_counts)
        has_competition = len(unique_qids) > 1

        topic_count = sum(
            "TOPIC" in get_routes(row)
            for row in candidates
        )

        deferred_count = sum(
            "DEFERRED" in get_routes(row)
            for row in candidates
        )

        for row in candidates:
            reasons = []

            qid = row["qid"].strip()
            type_status = get_type_status(row)
            routes = get_routes(row)

            if has_competition:
                reasons.append("MULTIPLE_QIDS")

            if qid_counts[qid] > 1:
                reasons.append("DUPLICATE_TERM_QID")

            if type_status in uncertain_statuses:
                reasons.append("TYPE_UNCERTAIN")

            # 알 수 없는 상태값을 조용히 정상 처리하지 않음.
            if not type_status:
                reasons.append("MISSING_TYPE_STATUS")

            if (row.get("match_source") or "").strip() == "ALIAS":
                reasons.append("ALIAS_MATCH")

            if "DEFERRED" in routes:
                reasons.append("DEFERRED_ROUTE")

            # 검토 대상 표시일 뿐, 의미 오류 판정은 아님.
            needs_context = bool(reasons)

            row["candidate_count"] = candidate_count
            row["has_competition"] = int(has_competition)
            row["needs_context"] = int(needs_context)
            row["review_reasons"] = "|".join(reasons)

            results.append(row)

        term_summary.append({
            "term": term,
            "candidate_count": candidate_count,
            "unique_qid_count": len(unique_qids),
            "topic_count": topic_count,
            "deferred_count": deferred_count,
            "has_competition": int(has_competition),
        })

    return results, term_summary


def write_csv(path, rows, columns):
    path.parent.mkdir(parents=True, exist_ok=True)

    with open(
        path,
        "w",
        encoding="utf-8-sig",
        newline="",
    ) as f:
        writer = csv.DictWriter(
            f,
            fieldnames=columns,
            extrasaction="ignore",
        )
        writer.writeheader()
        writer.writerows(rows)


def count_reasons(candidates):
    counts = Counter()

    for row in candidates:
        for reason in row["review_reasons"].split("|"):
            if reason:
                counts[reason] += 1

    return dict(sorted(counts.items()))


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--input",
        required=True,
        help="05-1에서 생성한 후보 CSV 경로",
    )

    parser.add_argument(
        "--output-dir",
        default="outputs/wikidata_06",
    )

    args = parser.parse_args()

    input_path = Path(args.input).resolve()
    output_dir = Path(args.output_dir)

    if not input_path.is_file():
        parser.error(
            f"입력 파일이 존재하지 않습니다: {input_path}"
        )

    # 실행 전에 입력 출처를 기록
    input_hash = sha256_file(input_path)
    config_hash = sha256_config(CONFIG)

    rows = read_candidates(input_path)

    candidates, terms = prepare_candidates(rows)

    # 후보 보존 확인
    expected_count = sum(
        (row.get("status") or "").strip()
        == CONFIG["target_status"]
        for row in rows
    )

    if len(candidates) != expected_count:
        raise RuntimeError(
            "EXACT_MATCH 후보 수가 보존되지 않았습니다."
        )

    write_csv(
        output_dir / "06_1_candidates.csv",
        candidates,
        OUTPUT_COLUMNS,
    )

    write_csv(
        output_dir / "06_1_term_summary.csv",
        terms,
        TERM_COLUMNS,
    )

    # 최신/이전 분류 상태를 실제 입력값 기준으로 집계
    route_counts = Counter()
    type_status_counts = Counter()
    type_source_counts = Counter()

    for row in candidates:
        for route in get_routes(row):
            route_counts[route] += 1

        type_status_counts[
            get_type_status(row) or "(EMPTY)"
        ] += 1

        type_source_counts[
            (row.get("type_source") or "").strip()
            or "(EMPTY)"
        ] += 1

    duplicate_pairs = sum(
        count - 1
        for count in Counter(
            (row["term"], row["qid"])
            for row in candidates
        ).values()
        if count > 1
    )

    report = {
        "pipeline_step": "06_1",
        "version": CONFIG["version"],
        "input_file": str(input_path),
        "input_sha256": input_hash,
        "config_sha256": config_hash,
        "config": CONFIG,
        "input_rows": len(rows),
        "exact_match_candidates": len(candidates),
        "terms_with_exact_match": len(terms),
        "terms_with_multiple_qids": sum(
            row["has_competition"]
            for row in terms
        ),
        "duplicate_term_qid_rows": duplicate_pairs,
        "candidates_needing_context": sum(
            row["needs_context"]
            for row in candidates
        ),
        "candidate_route_counts": dict(
            sorted(route_counts.items())
        ),
        "type_status_counts": dict(
            sorted(type_status_counts.items())
        ),
        "type_source_counts": dict(
            sorted(type_source_counts.items())
        ),
        "review_reason_counts": count_reasons(candidates),
        "note": (
            "EXACT_MATCH means surface-form match, "
            "not semantic equivalence. "
            "No candidate was automatically approved."
        ),
    }

    output_dir.mkdir(parents=True, exist_ok=True)

    with open(
        output_dir / "06_1_report.json",
        "w",
        encoding="utf-8",
    ) as f:
        json.dump(
            report,
            f,
            ensure_ascii=False,
            indent=2,
        )

    print("\n=== 06-1 후보 정리 결과 ===")
    print(f"전체 입력: {len(rows)}")
    print(f"표기 일치 후보: {len(candidates)}")
    print(f"표기 일치 키워드: {len(terms)}")
    print(
        "복수 QID 키워드:",
        report["terms_with_multiple_qids"],
    )
    print(
        "문맥 검토 필요 후보:",
        report["candidates_needing_context"],
    )
    print(
        "중복 term-QID 추가 행:",
        duplicate_pairs,
    )

    print("\n[후보 경로]")
    for route, count in sorted(route_counts.items()):
        print(f"  {route}: {count}")

    print("\n[유형 분류 상태]")
    for status, count in sorted(type_status_counts.items()):
        print(f"  {status}: {count}")

    print("\n[입력 추적]")
    print(f"input_sha256:  {input_hash}")
    print(f"config_sha256: {config_hash}")
    print(f"\n저장 위치: {output_dir.resolve()}")


if __name__ == "__main__":
    main()
