
import os
import json
import argparse
import tempfile
import importlib

from pathlib import Path
from collections import Counter
from datetime import datetime, timezone

from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[3]

load_dotenv(ROOT / ".env")

BASE = (
    ROOT
    / "data/enrichment/enrichment_v2"
    / "embeddings/topics"
)

MODULE = (
    "build_relations.enrichment_v2.topic_relations."
)

risk = importlib.import_module(
    MODULE + "02_sample_topic_candidates"
)

audit = importlib.import_module(
    MODULE + "07_audit_work_pair_risks"
)

scan = importlib.import_module(
    MODULE + "07_1_scan_work_pair_metadata"
)


# 기존 B04 보류 작품 쌍

PREVIOUS_HOLD_PAIRS = {
    (54050, 56848),
    (69806, 80085),
    (79969, 80076),
    (80399, 80482),
    (80422, 80425),
}

RULE_VERSION = "service-risk-screening-v1"


def work_key(row):

    return tuple(sorted((
        row["content_a"],
        row["content_b"],
    )))


def read_json(path):

    return json.loads(
        path.read_text(encoding="utf-8")
    )


def write_json(path, data):

    path.write_text(
        json.dumps(
            data,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
            default=str,
        ),
        encoding="utf-8",
    )


def write_jsonl(path, rows):

    with path.open("w", encoding="utf-8") as f:

        for row in rows:

            f.write(
                json.dumps(
                    row,
                    ensure_ascii=False,
                    allow_nan=False,
                    default=str,
                ) + "\n"
            )


# ==========================================
# 1. 후보 파일 검증 및 토픽 위험 검사
# ==========================================

def load_candidates(source):

    summary = read_json(
        source / "summary.json"
    )

    path = source / "candidates.jsonl"

    assert (
        audit.sha256_file(path)
        == summary["candidate_file_sha256"]
    )

    rows = []
    seen = set()

    content_ids = set()
    work_counts = Counter()
    topic_flag_counts = Counter()

    g0_pairs = set()

    with path.open(encoding="utf-8") as f:

        for line in f:

            if not line.strip():
                continue

            row = json.loads(line)

            key = (
                row["topic_a"],
                row["topic_b"],
            )

            assert key not in seen
            assert key[0] < key[1]

            assert (
                row["content_a"]
                != row["content_b"]
            )

            assert not row["relation_accepted"]

            seen.add(key)

            pair = work_key(row)

            work_counts[pair] += 1
            content_ids.update(pair)

            # 기존 토픽 위험 검사 재사용

            flags = risk.detect_duplicate_risk(
                row
            )

            if flags:

                g0_pairs.add(pair)

                topic_flag_counts.update(flags)

            rows.append({

                "topic_a": row["topic_a"],
                "topic_b": row["topic_b"],

                "content_a": row["content_a"],
                "content_b": row["content_b"],

                "topic_risk_flags": flags,
            })

    assert len(rows) == summary["candidate_count"]

    assert (
        len(work_counts)
        == summary["unique_content_pairs"]
    )

    assert (
        (
        len(content_ids)
        == summary["content_count"]
        - summary.get("books_without_eligible_topics", 0)
    )
    )

    print("=== 토픽 위험 검사 ===")

    print("토픽 후보:", len(rows))

    print("고유 작품 쌍:", len(work_counts))

    print("위험 토픽 보유 작품 쌍:", len(g0_pairs))

    print("토픽 위험 유형:", dict(topic_flag_counts))

    return (
        rows,
        summary,
        content_ids,
        work_counts,
        g0_pairs,
        topic_flag_counts,
    )


# ==========================================
# 2. 작품 메타데이터 조회 및 검사
# ==========================================

def screen_work_pairs(
    metadata,
    work_counts,
    g0_pairs,
):

    prepared = {

        cid: scan.prepare_metadata(row)

        for cid, row in metadata.items()
    }

    results = {}

    total = len(work_counts)

    for index, pair in enumerate(
        sorted(work_counts),
        1,
    ):

        row = scan.compare_pair(
            pair,
            prepared,
            g0_pairs,
        )

        # 기존 보류 결정은 반드시 보존

        if pair in PREVIOUS_HOLD_PAIRS:

            reason = "PREVIOUS_B04_HOLD"

            if reason not in row["hold_reasons"]:

                row["hold_reasons"].append(
                    reason
                )

            row["decision"] = "HOLD"

        row["topic_pair_count"] = (
            work_counts[pair]
        )

        row["rule_version"] = RULE_VERSION

        row["confirmed_same_work"] = False

        row["semantic_exploration_eligible"] = (
            row["decision"] != "HOLD"
        )

        results[pair] = row

        if index % 10000 == 0 or index == total:

            print(
                f"[WORK SCAN] "
                f"{index:,}/{total:,}",
                flush=True,
            )

    assert set(results) == set(work_counts)

    return results


# ==========================================
# 3. 작품 쌍 판정을 토픽 후보에 연결
# ==========================================

def annotate_topic_pairs(
    rows,
    work_results,
):

    annotated = []

    for row in rows:

        pair = work_key(row)

        work = work_results[pair]

        eligible = (
            work["decision"] != "HOLD"
            and not row["topic_risk_flags"]
        )

        annotated.append({

            **row,

            "work_pair_decision":
                work["decision"],

            "work_pair_hold_reasons":
                work["hold_reasons"],

            "work_pair_review_flags":
                work["review_flags"],

            "semantic_exploration_eligible":
                eligible,

            "rule_version":
                RULE_VERSION,

            "relation_accepted":
                False,

            "service_activated":
                False,
        })

    assert len(annotated) == len(rows)

    return annotated


# ==========================================
# 4. Main
# ==========================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--snapshot-id",
        required=True,
    )

    args = parser.parse_args()

    source = (
        BASE
        / args.snapshot_id
        / os.environ.get("B04_CANDIDATE_DIR", "service_topic_candidates_v1")
    )

    out = source / "risk_screening_v1"

    if out.exists():

        raise FileExistsError(
            f"기존 결과 보존: {out}"
        )

    (
        rows,
        source_summary,
        content_ids,
        work_counts,
        g0_pairs,
        topic_flag_counts,
    ) = load_candidates(source)

    assert (
        source_summary["snapshot_id"]
        == args.snapshot_id
    )

    print("\n=== 작품 메타데이터 조회 ===")

    metadata = audit.load_metadata(
        content_ids
    )

    metadata_snapshot_at = (
        datetime.now(timezone.utc).isoformat()
    )

    print("작품 수:", len(metadata))

    print("\n=== 작품 계열 및 위험 검사 ===")

    work_results = screen_work_pairs(
        metadata,
        work_counts,
        g0_pairs,
    )

    annotated = annotate_topic_pairs(
        rows,
        work_results,
    )

    work_decisions = Counter(

        row["decision"]

        for row in work_results.values()
    )

    topic_decisions = Counter(

        row["work_pair_decision"]

        for row in annotated
    )

    hold_reasons = Counter(

        reason

        for row in work_results.values()

        for reason in row["hold_reasons"]
    )

    review_flags = Counter(

        flag

        for row in work_results.values()

        for flag in row["review_flags"]
    )

    missing_metadata = Counter(

        flag

        for row in work_results.values()

        for flag in row["missing_metadata"]
    )

    held_topics = sum(
        not row["semantic_exploration_eligible"]
        for row in annotated
    )

    previous_present = (
        PREVIOUS_HOLD_PAIRS & set(work_results)
    )

    for pair in previous_present:

        assert (
            work_results[pair]["decision"]
            == "HOLD"
        )

    summary = {

        "snapshot_id":
            args.snapshot_id,

        "rule_version":
            RULE_VERSION,

        "metadata_snapshot_at":
            metadata_snapshot_at,

        "content_count":
            len(metadata),

        "candidate_count":
            len(rows),

        "unique_work_pair_count":
            len(work_results),

        "work_pair_decisions":
            dict(work_decisions),

        "topic_pair_decisions":
            dict(topic_decisions),

        "topic_risk_flag_counts":
            dict(topic_flag_counts),

        "hold_reason_counts":
            dict(hold_reasons),

        "review_flag_counts":
            dict(review_flags),

        "missing_metadata_counts":
            dict(missing_metadata),

        "g0_work_pair_count":
            len(g0_pairs),

        "held_topic_pair_count":
            held_topics,

        "risk_eligible_topic_pair_count":
            len(rows) - held_topics,

        "previous_hold_pairs_present":
            [list(p) for p in sorted(previous_present)],

        "previous_hold_pairs_missing":
            [
                list(p)
                for p in sorted(
                    PREVIOUS_HOLD_PAIRS - previous_present
                )
            ],

        "min_overview_length":
            scan.MIN_OVERVIEW_LENGTH,

        "min_overview_similarity":
            scan.MIN_OVERVIEW_SIMILARITY,

        "source_candidate_sha256":
            source_summary["candidate_file_sha256"],

        "source_code_sha256": {

            Path(module.__file__).name:
                audit.sha256_file(
                    Path(module.__file__)
                )

            for module in (risk, audit, scan)
        },

        "runner_code_sha256":
            audit.sha256_file(Path(__file__)),

        "risk_screening_completed":
            True,

        "quality_evaluation_completed":
            False,

        "confirmed_same_work_count":
            0,

        "accepted_count":
            0,

        "service_activated":
            False,

        "db_changed":
            False,

        "llm_api_called":
            False,

        "model_inference_performed":
            False,
    }

    # 모든 파일 생성 완료 후 결과 경로 확정

    with tempfile.TemporaryDirectory(
        dir=source,
        prefix=".risk_tmp_",
    ) as tmp:

        stage = Path(tmp) / "result"

        stage.mkdir()

        write_jsonl(
            stage / "metadata_snapshot.jsonl",
            (
                metadata[cid]
                for cid in sorted(metadata)
            ),
        )

        write_jsonl(
            stage / "work_pair_risks.jsonl",
            (
                work_results[pair]
                for pair in sorted(work_results)
            ),
        )

        write_jsonl(
            stage / "topic_pair_risks.jsonl",
            annotated,
        )

        summary["output_sha256"] = {

            name: audit.sha256_file(stage / name)

            for name in (
                "metadata_snapshot.jsonl",
                "work_pair_risks.jsonl",
                "topic_pair_risks.jsonl",
            )
        }

        write_json(
            stage / "summary.json",
            summary,
        )

        stage.rename(out)

    print("\n=== 위험 검사 완료 ===")

    print(json.dumps(
        summary,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n=== HOLD 작품 쌍 예시 ===")

    held = sorted(

        (
            row
            for row in work_results.values()
            if row["decision"] == "HOLD"
        ),

        key=lambda r: -r["topic_pair_count"],
    )

    for row in held[:20]:

        print(

            row["title_a"],

            "<->",

            row["title_b"],

            "| 토픽 쌍:",

            row["topic_pair_count"],

            "|",

            row["hold_reasons"],
        )

    print("\n저장:", out)

    print("기존 후보 변경 없음")
    print("기존 CE 점수 변경 없음")
    print("DB 변경 없음")
    print("LLM API 호출 없음")
    print("모델 추론 없음")


if __name__ == "__main__":
    main()
