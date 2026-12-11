
import json
import runpy
import argparse
import tempfile

from pathlib import Path
from collections import Counter
from datetime import datetime, timezone


ROOT = Path(__file__).resolve().parents[3]

FULL = (
    ROOT
    / "data/enrichment/enrichment_v2/embeddings/topics"
    / "20261126T112015675981Z"
    / "b04_topic_candidates_v1"
    / "cross_encoder_full_v1"
)

SCAN = FULL / "work_pair_metadata_scan_v1"

OLD_OUT = FULL / "independent_validation_v2"
OUT = FULL / "independent_validation_v3"

OLD_AMENDMENT = FULL / "validation_amendment_v1.json"
AMENDMENT = FULL / "validation_amendment_v2.json"


# 기존 함수 재사용

old = runpy.run_path(str(
    Path(__file__).with_name(
        "08_sample_independent_validation.py"
    )
))

audit = runpy.run_path(str(
    Path(__file__).with_name(
        "07_audit_work_pair_risks.py"
    )
))

read_json = old["read_json"]
read_jsonl = old["read_jsonl"]
write_json = old["write_json"]
sha256_file = old["sha256_file"]
check_hash = old["check_hash"]

topic_key = old["topic_key"]
work_key = old["work_key"]


# 최종 HOLD 정책

HOLD_POLICY = {
    (79969, 80076): {
        "type": "PROJECT",
        "reason": "SHARED_EXHIBITION",
    },
    (80399, 80482): {
        "type": "VERSION",
        "reason": "ALTERNATE_CAST",
    },
    (80422, 80425): {
        "type": "PROJECT",
        "reason": "SHARED_PROJECT",
    },
    (54050, 56848): {
        "type": "SERIES",
        "reason": "EXPLICIT_SERIES_DESCRIPTION",
    },
    (69806, 80085): {
        "type": None,
        "reason": "CROSS_WORK_DESCRIPTION_RISK",
    },
}

ADDITIONAL_HOLD = {
    (54050, 56848),
    (69806, 80085),
}

EXPECTED_BANDS = {
    "S1": 936,
    "S2": 2041,
    "S3": 4175,
    "S4": 18358,
}


def load_inputs():

    (
        candidates,
        scored,
        original_map,
        g0,
        previous_work_pairs,
        manifest,
    ) = audit["load_inputs"]()

    scan_summary = read_json(
        SCAN / "summary.json"
    )

    # 전체 작품 쌍 검사에 사용한 원본 검증

    manifest = dict(
        scan_summary["input_sha256"]
    )

    for relative, expected in manifest.items():
        check_hash(ROOT / relative, expected)

    for name, expected in (
        scan_summary["output_sha256"].items()
    ):
        check_hash(SCAN / name, expected)

    reports = read_jsonl(
        SCAN / "work_pair_metadata.jsonl"
    )

    report_map = {
        work_key(r): r
        for r in reports
    }

    assert len(reports) == 14266
    assert len(report_map) == 14266

    assert set(report_map) == {
        work_key(r) for r in candidates
    }

    original_hold = {
        work_key(r)
        for r in reports
        if r["decision"] == "HOLD"
    }

    review_pairs = {
        work_key(r)
        for r in reports
        if r["decision"] == "REVIEW_FLAG_ONLY"
    }

    assert review_pairs == ADDITIONAL_HOLD

    assert (
        original_hold | ADDITIONAL_HOLD
        == set(HOLD_POLICY)
    )

    # 기존 평가 결과 검증

    previous_summary = read_json(
        OLD_OUT / "summary.json"
    )

    for name, expected in (
        previous_summary["output_sha256"].items()
    ):
        check_hash(OLD_OUT / name, expected)

    check_hash(
        OLD_AMENDMENT,
        previous_summary["amendment_sha256"],
    )

    previous_samples = read_json(
        OLD_OUT / "sample_audit.json"
    )

    assert len(previous_samples) == 130

    affected_samples = [
        r["sample_id"]
        for r in previous_samples
        if work_key(
            r["scored_candidate"]
        ) in ADDITIONAL_HOLD
    ]

    assert not affected_samples

    review_files = [
        p for p in (
            OLD_OUT / "reviews"
        ).rglob("*")
        if p.is_file()
    ]

    if review_files:
        raise RuntimeError(
            "기존 평가 결과 존재: 별도 분석 필요"
        )

    # 전체 검사 점수와 기존 점수 비교

    rows = read_jsonl(
        SCAN / "annotated_scores.jsonl"
    )

    scored_map = {
        topic_key(r): r
        for r in scored
    }

    assert len(rows) == 25918

    assert len({
        topic_key(r) for r in rows
    }) == 25918

    assert {
        topic_key(r) for r in rows
    } == set(scored_map)

    for row in rows:

        key = topic_key(row)

        for field, value in scored_map[key].items():
            if row.get(field) != value:
                raise RuntimeError(
                    f"원본 점수 변경: {key} {field}"
                )

        pair = work_key(row)

        if row["previously_reviewed_work_pair"] != (
            pair in previous_work_pairs
        ):
            raise RuntimeError(
                "기존 평가 표시 불일치"
            )

        if row["work_pair_decision"] != (
            report_map[pair]["decision"]
        ):
            raise RuntimeError(
                "작품 쌍 판정 불일치"
            )

        assert not row["relation_accepted"]

    # 최종 평가 모집단 구성

    independent = sorted(
        [
            r for r in rows
            if not r[
                "previously_reviewed_work_pair"
            ]
            and work_key(r) not in HOLD_POLICY
        ],
        key=topic_key,
    )

    primary = [
        r for r in independent
        if r["cross_encoder_score"] > -4.5
    ]

    actual_bands = dict(Counter(
        r["score_band"]
        for r in independent
    ))

    assert actual_bands == EXPECTED_BANDS
    assert len(independent) == 25510
    assert len(primary) == 2977

    assert len({
        work_key(r) for r in primary
    }) == 2262

    potential_service = [
        r for r in rows
        if r["cross_encoder_score"] > -4.5
        and work_key(r) not in HOLD_POLICY
    ]

    plan = read_json(
        FULL / "validation_plan.json"
    )

    # 최종 변경 근거 파일 보존

    paths = [
        SCAN / "summary.json",
        OLD_AMENDMENT,
        OLD_OUT / "summary.json",
    ]

    paths.extend(
        SCAN / name
        for name in scan_summary[
            "output_sha256"
        ]
    )

    paths.extend(
        OLD_OUT / name
        for name in previous_summary[
            "output_sha256"
        ]
    )

    for path in paths:
        manifest[str(
            path.relative_to(ROOT)
        )] = sha256_file(path)

    amendment = {
        "amendment_version":
            "b04-validation-amendment-v2",

        "snapshot_id":
            "20261126T112015675981Z",

        "parent_amendment_sha256":
            sha256_file(OLD_AMENDMENT),

        "original_plan_sha256":
            sha256_file(
                FULL / "validation_plan.json"
            ),

        "input_sha256": manifest,

        "reason": (
            "Finalize population after full metadata "
            "scan and inspection of two review flags."
        ),

        "excluded_work_pairs": [
            list(pair)
            for pair in sorted(HOLD_POLICY)
        ],

        "hold_policy": [
            {
                "content_pair": list(pair),
                **policy,
                "confirmed_same_work": False,
            }
            for pair, policy in sorted(
                HOLD_POLICY.items()
            )
        ],

        "previous_primary_population": 2980,

        "amended_primary_population": 2977,

        "amended_primary_work_pairs": 2262,

        "amended_score_band_counts":
            EXPECTED_BANDS,

        "independent_all_band_population":
            len(independent),

        "potential_service_candidates":
            len(potential_service),

        "validation_population_finalized": True,

        "original_threshold_changed": False,

        "original_success_criteria_changed": False,

        "primary_validation":
            plan["primary_validation"],

        "secondary_diagnostics":
            plan["secondary_diagnostics"],

        "evaluation":
            plan["evaluation"],

        "success_criteria":
            plan["success_criteria"],

        "sampling_method": (
            "RESAMPLE_FINAL_POPULATION_WITH_ORIGINAL_SEEDS"
        ),

        "previous_sample_preserved": True,

        "previous_affected_samples":
            affected_samples,

        "previous_local_review_file_count": 0,

        "full_scores_already_observed": True,

        "new_labels_observed_assumption": False,

        "db_changed": False,
    }

    print("[PASS] 기존 추론 결과 검증")
    print("[PASS] 기존 평가 파일 검증")
    print("[PASS] 전체 작품 쌍 검사 검증")
    print("[PASS] 최종 HOLD 5쌍 확인")
    print("[PASS] 주요 모집단 2,977개 확정")

    return (
        amendment,
        plan,
        independent,
        primary,
        original_map,
        report_map,
    )


def prepare():

    if AMENDMENT.exists():
        raise FileExistsError(AMENDMENT)

    amendment, *_ = load_inputs()

    amendment["created_at"] = datetime.now(
        timezone.utc
    ).isoformat()

    with AMENDMENT.open(
        "x", encoding="utf-8"
    ) as f:

        json.dump(
            amendment,
            f,
            ensure_ascii=False,
            indent=2,
        )

        f.write("\n")

    print("\n최종 평가 계획 저장:", AMENDMENT)
    print("SHA-256:", sha256_file(AMENDMENT))
    print("표본 생성 없음")


def run():

    if OUT.exists():
        raise FileExistsError(OUT)

    (
        amendment,
        plan,
        independent,
        primary,
        original_map,
        report_map,
    ) = load_inputs()

    saved = read_json(AMENDMENT)

    assert {
        k: v
        for k, v in saved.items()
        if k != "created_at"
    } == amendment

    amendment_hash = sha256_file(AMENDMENT)

    # 기존 난수 시드 및 표본 설계 재사용

    selected = old["select_samples"](
        independent,
        primary,
        plan,
    )

    audit_rows, blind_rows = old[
        "build_outputs"
    ](
        selected,
        original_map,
    )

    assert len(audit_rows) == 130
    assert len(blind_rows) == 130

    assert len({
        topic_key(r["scored_candidate"])
        for r in audit_rows
    }) == 130

    assert all(
        work_key(r["scored_candidate"])
        not in HOLD_POLICY
        for r in audit_rows
    )

    expected_cohorts = {
        "PRIMARY": 60,
        "DIAGNOSTIC_S1": 15,
        "DIAGNOSTIC_S2": 15,
        "DIAGNOSTIC_S3": 15,
        "DIAGNOSTIC_S4": 15,
        "DIAGNOSTIC_HIGH_GAP": 10,
    }

    assert dict(Counter(
        r["cohort"] for r in audit_rows
    )) == expected_cohorts

    # 동일성 및 제작 관계 후보 보존
    # 실제 서비스 관계 채택은 아님

    relation_candidates = []

    for pair, policy in sorted(
        HOLD_POLICY.items()
    ):

        report = report_map[pair]

        if policy["type"] is None:
            continue

        relation_candidates.append({
            "content_a": pair[0],
            "content_b": pair[1],
            "title_a": report["title_a"],
            "title_b": report["title_b"],
            "relation": "RELATED_WORK",
            "type": policy["type"],
            "reason": policy["reason"],
            "evidence": report,
            "source": "METADATA_SCAN_AND_INSPECTION",
            "status": "CANDIDATE",
            "direction_confirmed": False,
            "service_activated": False,
        })

    # 입력 오염은 확정 오류가 아니라 의심 표시

    contamination_flags = []

    for pair in sorted(ADDITIONAL_HOLD):

        report = report_map[pair]

        contamination_flags.append({
            "content_pair": list(pair),
            "titles": [
                report["title_a"],
                report["title_b"],
            ],
            "status":
                "POSSIBLE_CROSS_WORK_DESCRIPTION",

            "reason":
                HOLD_POLICY[pair]["reason"],

            "scope": "SOURCE_DESCRIPTION",

            "topic_level_contamination_confirmed":
                False,

            "requires_paragraph_review": True,
        })

    # 출력 생성 전 원본 재검증

    for relative, expected in (
        amendment["input_sha256"].items()
    ):
        check_hash(ROOT / relative, expected)

    check_hash(AMENDMENT, amendment_hash)

    temp = Path(tempfile.mkdtemp(
        prefix=".independent_validation_v3_",
        dir=FULL,
    ))

    write_json(
        temp / "sample_audit.json",
        audit_rows,
    )

    write_json(
        temp / "work_relation_candidates.json",
        relation_candidates,
    )

    write_json(
        temp / "input_contamination_flags.json",
        contamination_flags,
    )

    batch_names = []

    for i, start in enumerate(
        range(0, 130, 45), 1
    ):

        name = f"blind_batch_{i:02d}.json"

        write_json(
            temp / name,
            blind_rows[start:start + 45],
        )

        batch_names.append(name)

    # 기존 평가 프롬프트 그대로 복사

    (temp / "evaluation_prompt.txt").write_bytes(
        (OLD_OUT / "evaluation_prompt.txt")
        .read_bytes()
    )

    (temp / "reviews").mkdir()

    output_names = [
        "sample_audit.json",
        "work_relation_candidates.json",
        "input_contamination_flags.json",
        "evaluation_prompt.txt",
        *batch_names,
    ]

    summary = {
        "evaluation_key":
            "b04-independent-validation-v3",

        "snapshot_id":
            amendment["snapshot_id"],

        "original_plan_sha256":
            amendment["original_plan_sha256"],

        "amendment_sha256": amendment_hash,

        "validation_population_finalized": True,

        "primary_population_count": 2977,

        "primary_sample_count": 60,

        "diagnostic_sample_count": 70,

        "total_sample_count": 130,

        "review_count_expected": 260,

        "potential_service_candidates":
            amendment["potential_service_candidates"],

        "hold_work_pair_count": 5,

        "work_relation_candidate_count": 4,

        "input_contamination_flag_count": 2,

        "cohort_stats":
            old["sample_stats"](audit_rows),

        "batch_files": batch_names,

        "output_sha256": {
            name: sha256_file(temp / name)
            for name in output_names
        },

        "evaluation_completed": False,
        "human_review_completed": False,

        "accepted_count": 0,
        "db_changed": False,
        "llm_api_called": False,
        "model_inference_performed": False,
    }

    write_json(
        temp / "summary.json",
        summary,
    )

    temp.rename(OUT)

    print("\n=== 최종 표본 생성 완료 ===")

    print(json.dumps(
        summary,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n저장:", OUT)
    print("기존 평가 계획 및 표본 보존")
    print("DB 변경 없음")
    print("모델 추론 없음")


if __name__ == "__main__":

    parser = argparse.ArgumentParser()

    mode = parser.add_mutually_exclusive_group(
        required=True
    )

    mode.add_argument(
        "--prepare", action="store_true"
    )

    mode.add_argument(
        "--run", action="store_true"
    )

    args = parser.parse_args()

    if args.prepare:
        prepare()
    else:
        run()
