
import argparse
import csv
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path


CONFIG = {
    "version": "06_2_v2",
    "mode": "signals_only",
    "ranking_enabled": False,
    "auto_selection_enabled": False,
}

REQUIRED_COLUMNS = {
    "term",
    "qid",
    "match_source",
    "candidate_route",
    "type_status",
}

SIGNAL_COLUMNS = [
    "ranking_signals",
]

SUMMARY_COLUMNS = [
    "term",
    "candidate_count",
    "unique_qid_count",
    "has_competition",
    "topic_count",
    "deferred_count",
    "signal_types",
]


def sha256_file(path):
    digest = hashlib.sha256()

    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)

    return digest.hexdigest()


def sha256_config(config):
    serialized = json.dumps(
        config,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(
        serialized.encode("utf-8")
    ).hexdigest()


def get_routes(row):
    return {
        part.strip()
        for part in (row.get("candidate_route") or "").split("|")
        if part.strip()
    }


def extract_signals(row):
    """
    후보의 관찰 가능한 속성만 기록한다.

    점수 계산, 의미적 순위 부여, QID 자동 선택은 하지 않는다.
    """
    signals = []

    match_source = (row.get("match_source") or "").strip()
    match_method = (row.get("match_method") or "").strip()
    type_status = (row.get("type_status") or "").strip()

    if match_source == "LABEL":
        signals.append("LABEL_MATCH")
    elif match_source == "ALIAS":
        signals.append("ALIAS_MATCH")

    if match_method == "RAW":
        signals.append("RAW_MATCH")
    elif match_method == "CASEFOLD":
        signals.append("CASEFOLD_MATCH")

    if (row.get("description_ko") or "").strip():
        signals.append("KO_DESCRIPTION_AVAILABLE")

    if (row.get("description_en") or "").strip():
        signals.append("EN_DESCRIPTION_AVAILABLE")

    routes = get_routes(row)

    for route in sorted(routes):
        signals.append(f"ROUTE_{route}")

    if type_status:
        signals.append(f"TYPE_STATUS_{type_status}")
    else:
        signals.append("TYPE_STATUS_MISSING")

    if (row.get("has_competition") or "").strip() == "1":
        signals.append("MULTIPLE_QIDS")

    if (row.get("needs_context") or "").strip() == "1":
        signals.append("REVIEW_FLAGGED_BY_06_1")

    return signals


def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)

        original_columns = reader.fieldnames or []
        missing = REQUIRED_COLUMNS - set(original_columns)

        if missing:
            raise ValueError(
                f"필수 컬럼 누락: {sorted(missing)}"
            )

        rows = list(reader)

    return rows, original_columns


def prepare_candidates(rows):
    grouped = defaultdict(list)

    for row in rows:
        item = row.copy()

        signals = extract_signals(item)
        item["ranking_signals"] = "|".join(signals)

        grouped[item["term"]].append(item)

    candidates_out = []
    summary = []

    for term, candidates in sorted(grouped.items()):
        # 의미적 우선순위가 아닌 재현 가능한 출력 순서
        candidates.sort(key=lambda row: row["qid"])

        unique_qids = {
            row["qid"] for row in candidates
        }

        topic_count = sum(
            "TOPIC" in get_routes(row)
            for row in candidates
        )

        deferred_count = sum(
            "DEFERRED" in get_routes(row)
            for row in candidates
        )

        all_signals = set()

        for row in candidates:
            all_signals.update(
                signal
                for signal in row["ranking_signals"].split("|")
                if signal
            )
            candidates_out.append(row)

        summary.append({
            "term": term,
            "candidate_count": len(candidates),
            "unique_qid_count": len(unique_qids),
            "has_competition": int(len(unique_qids) > 1),
            "topic_count": topic_count,
            "deferred_count": deferred_count,
            "signal_types": "|".join(sorted(all_signals)),
        })

    return candidates_out, summary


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

    parser.add_argument(
        "--input",
        required=True,
    )

    parser.add_argument(
        "--output-dir",
        default="../staging/entity/06_2",
    )

    args = parser.parse_args()

    input_path = Path(args.input).resolve()
    output_dir = Path(args.output_dir)

    if not input_path.is_file():
        parser.error(
            f"입력 파일이 없습니다: {input_path}"
        )

    input_hash = sha256_file(input_path)
    config_hash = sha256_config(CONFIG)

    rows, original_columns = read_csv(input_path)

    candidates, summary = prepare_candidates(rows)

    if len(candidates) != len(rows):
        raise RuntimeError(
            "입력 후보와 출력 후보 수가 일치하지 않습니다."
        )

    # 이전 06-2 결과를 다시 입력해도 구버전 점수/순위 제거
    obsolete_columns = {
        "review_score",
        "review_rank",
        "top_score_tie",
    }

    candidate_columns = [
        column
        for column in original_columns
        if column not in obsolete_columns
        and column not in SIGNAL_COLUMNS
    ] + SIGNAL_COLUMNS

    write_csv(
        output_dir / "06_2_ranked_candidates.csv",
        candidates,
        candidate_columns,
    )

    write_csv(
        output_dir / "06_2_term_summary.csv",
        summary,
        SUMMARY_COLUMNS,
    )

    signal_counts = Counter()
    route_counts = Counter()
    type_status_counts = Counter()

    for row in candidates:
        for signal in row["ranking_signals"].split("|"):
            if signal:
                signal_counts[signal] += 1

        for route in get_routes(row):
            route_counts[route] += 1

        type_status_counts[
            (row.get("type_status") or "").strip()
            or "(EMPTY)"
        ] += 1

    report = {
        "pipeline_step": "06_2",
        "version": CONFIG["version"],
        "input_file": str(input_path),
        "input_sha256": input_hash,
        "config_sha256": config_hash,
        "config": CONFIG,
        "input_candidates": len(rows),
        "output_candidates": len(candidates),
        "terms": len(summary),
        "terms_with_multiple_qids": sum(
            row["has_competition"]
            for row in summary
        ),
        "candidate_route_counts": dict(
            sorted(route_counts.items())
        ),
        "type_status_counts": dict(
            sorted(type_status_counts.items())
        ),
        "signal_counts": dict(
            sorted(signal_counts.items())
        ),
        "note": (
            "Signals describe candidate metadata only. "
            "No semantic score, ranking, or automatic "
            "QID selection is performed."
        ),
    }

    output_dir.mkdir(parents=True, exist_ok=True)

    with open(
        output_dir / "06_2_report.json",
        "w",
        encoding="utf-8",
    ) as f:
        json.dump(
            report,
            f,
            ensure_ascii=False,
            indent=2,
        )

    print("\n=== 06-2 후보 신호 정리 결과 ===")
    print("입력 후보:", len(rows))
    print("출력 후보:", len(candidates))
    print("키워드:", len(summary))
    print(
        "복수 QID 키워드:",
        report["terms_with_multiple_qids"],
    )
    print("점수 계산: 사용 안 함")
    print("의미적 순위: 사용 안 함")
    print("QID 자동 선택: 사용 안 함")
    print("저장 위치:", output_dir.resolve())


if __name__ == "__main__":
    main()
