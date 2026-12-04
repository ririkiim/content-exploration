
import json
import math
import random
import hashlib
import runpy
import argparse
import tempfile

from pathlib import Path
from collections import Counter
from datetime import datetime, timezone


ROOT = Path(__file__).resolve().parents[3]

SNAPSHOT_ID = "20261126T112015675981Z"

BASE = (
    ROOT
    / "data/enrichment/enrichment_v2"
    / "embeddings/topics"
    / SNAPSHOT_ID
    / "b04_topic_candidates_v1"
)

FULL = BASE / "cross_encoder_full_v1"

AUDIT = FULL / "work_pair_risk_audit_v1"

OUT = FULL / "independent_validation_v2"

AMENDMENT = FULL / "validation_amendment_v1.json"

BANDS = ("S1", "S2", "S3", "S4")

EXPECTED_POPULATION = {
    "S1": 939,
    "S2": 2041,
    "S3": 4182,
    "S4": 18375,
}


# ==================================================
# 1. 공통 함수
# ==================================================

def read_json(path):
    return json.loads(
        path.read_text(encoding="utf-8")
    )


def read_jsonl(path):
    with path.open(encoding="utf-8") as f:
        return [
            json.loads(line)
            for line in f
            if line.strip()
        ]


def sha256_file(path):
    h = hashlib.sha256()

    with path.open("rb") as f:
        for chunk in iter(
            lambda: f.read(1024 * 1024), b""
        ):
            h.update(chunk)

    return h.hexdigest()


def check_hash(path, expected):
    if sha256_file(path) != expected:
        raise RuntimeError(
            f"해시 불일치: {path}"
        )


def write_json(path, value):
    path.write_text(
        json.dumps(
            value,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        ) + "\n",
        encoding="utf-8",
    )


def topic_key(row):
    return (
        int(row["topic_a"]),
        int(row["topic_b"]),
    )


def work_key(row):
    return tuple(sorted((
        int(row["content_a"]),
        int(row["content_b"]),
    )))


# ==================================================
# 2. 기존 파일 및 위험 표시 검증
# ==================================================

def load_inputs():

    previous = runpy.run_path(
        str(
            Path(__file__).with_name(
                "07_audit_work_pair_risks.py"
            )
        )
    )

    (
        candidates,
        scored,
        original_map,
        g0,
        previous_work_pairs,
        manifest,
    ) = previous["load_inputs"]()

    audit_summary = read_json(
        AUDIT / "summary.json"
    )

    if audit_summary["input_sha256"] != manifest:
        raise RuntimeError(
            "작품 위험 분석 입력 불일치"
        )

    for name, expected in (
        audit_summary["output_sha256"].items()
    ):
        check_hash(AUDIT / name, expected)

    annotated = read_jsonl(
        AUDIT / "annotated_scores.jsonl"
    )

    reports = read_json(
        AUDIT / "inspected_work_pairs.json"
    )

    plan = read_json(
        FULL / "validation_plan.json"
    )

    primary_plan = plan["primary_validation"]

    if (
        primary_plan["score_gt"] != -4.5
        or primary_plan["sample_size"] != 60
        or not primary_plan[
            "exclude_previous_work_pairs"
        ]
        or plan["secondary_diagnostics"][
            "sample_per_score_band"
        ] != 15
        or plan["secondary_diagnostics"][
            "high_direction_difference"
        ]["additional_sample_size"] != 10
    ):
        raise RuntimeError(
            "기존 사전등록 기준 불일치"
        )

    if len(annotated) != 25918:
        raise RuntimeError("후보 수 불일치")

    scored_map = {
        topic_key(r): r
        for r in scored
    }

    annotated_map = {
        topic_key(r): r
        for r in annotated
    }

    if (
        len(annotated_map) != 25918
        or set(annotated_map) != set(scored_map)
    ):
        raise RuntimeError(
            "위험 표시 데이터의 토픽 ID 불일치"
        )

    g0_pairs = {
        work_key(original_map[key])
        for key in g0
    }

    expected_risk_pairs = g0_pairs | {
        (80422, 80425)
    }

    if len(g0_pairs) != 2:
        raise RuntimeError("G0 작품 쌍 수 불일치")

    if {
        work_key(r) for r in reports
    } != expected_risk_pairs:
        raise RuntimeError(
            "위험 작품 쌍 조사 결과 불일치"
        )

    watch = next(
        r for r in reports
        if work_key(r) == (80422, 80425)
    )

    if {
        watch["title_a"],
        watch["title_b"],
    } != {"첨벙", "파도"}:
        raise RuntimeError("작품 제목 불일치")

    if "첨벙 프로젝트" not in (
        watch["metadata_a"]["overview"]
        + watch["metadata_b"]["overview"]
    ):
        raise RuntimeError(
            "동일 프로젝트 근거 확인 실패"
        )

    for row in annotated:

        key = topic_key(row)

        original_score = scored_map[key]

        # 기존 점수 파일의 모든 필드 보존 여부
        for field, value in original_score.items():

            if row.get(field) != value:
                raise RuntimeError(
                    f"원본 점수 변경: {key} {field}"
                )

        pair = work_key(row)

        expected_flags = []

        if pair in g0_pairs:
            expected_flags.append(
                "G0_RISK_PROPAGATED"
            )

        if pair == (80422, 80425):
            expected_flags.append(
                "POSSIBLE_SHARED_PROJECT"
            )

        if sorted(
            row["work_pair_risk_flags"]
        ) != sorted(expected_flags):
            raise RuntimeError(
                f"위험 표시 불일치: {key}"
            )

        if row["relation_accepted"]:
            raise RuntimeError(
                "기존 관계 채택 상태 오류"
            )

    # 이전 평가 작품 쌍과 위험 작품 쌍 제외

    independent = sorted(
        [
            r for r in annotated
            if not r[
                "previously_reviewed_work_pair"
            ]
            and not r["work_pair_risk_flags"]
        ],
        key=topic_key,
    )

    actual_bands = dict(Counter(
        r["score_band"]
        for r in independent
    ))

    if actual_bands != EXPECTED_POPULATION:
        raise RuntimeError(
            "수정 모집단 구간별 수량 불일치"
        )

    primary = [
        r for r in independent
        if r["cross_encoder_score"] > -4.5
    ]

    if (
        len(primary) != 2980
        or len({
            work_key(r)
            for r in primary
        }) != 2263
    ):
        raise RuntimeError(
            "주요 모집단 수량 불일치"
        )

    service_count = sum(
        r["cross_encoder_score"] > -4.5
        and not r["work_pair_risk_flags"]
        for r in annotated
    )

    if service_count != 3052:
        raise RuntimeError(
            "활용 검토 대상 수량 불일치"
        )

    # 기존 계획 및 새로운 분석 산출물 해시

    manifest = dict(manifest)

    for path in [
        AUDIT / "summary.json",
        *[
            AUDIT / name
            for name in audit_summary[
                "output_sha256"
            ]
        ],
    ]:

        manifest[str(
            path.relative_to(ROOT)
        )] = sha256_file(path)

    # 전체 작품 쌍 검사 결과 검증
    scan_dir = FULL / "work_pair_metadata_scan_v1"

    scan_summary_path = scan_dir / "summary.json"
    scan_summary = read_json(scan_summary_path)

    if scan_summary["input_sha256"] != manifest:
        raise RuntimeError("전체 검사 입력 불일치")

    for name, expected_hash in (
        scan_summary["output_sha256"].items()
    ):
        check_hash(
            scan_dir / name,
            expected_hash,
        )

    if (
        scan_summary["scanned_work_pair_count"] != 14266
        or scan_summary["new_hold_work_pair_count"] != 0
        or scan_summary["total_hold_work_pair_count"] != 3
    ):
        raise RuntimeError("전체 검사 결과 변경 감지")

    scan_pairs = read_jsonl(
        scan_dir / "work_pair_metadata.jsonl"
    )

    scan_pair_map = {
        work_key(r): r
        for r in scan_pairs
    }

    if (
        len(scan_pairs) != 14266
        or len(scan_pair_map) != 14266
        or set(scan_pair_map) != {
            work_key(r) for r in candidates
        }
    ):
        raise RuntimeError("작품 쌍 검사 범위 불일치")

    scan_hold_pairs = {
        work_key(r)
        for r in scan_pairs
        if r["decision"] == "HOLD"
    }

    if scan_hold_pairs != expected_risk_pairs:
        raise RuntimeError("HOLD 작품 쌍 불일치")

    scan_scores = read_jsonl(
        scan_dir / "annotated_scores.jsonl"
    )

    scan_score_map = {
        topic_key(r): r
        for r in scan_scores
    }

    if (
        len(scan_scores) != 25918
        or len(scan_score_map) != 25918
        or set(scan_score_map) != set(scored_map)
    ):
        raise RuntimeError("전체 검사 점수 ID 불일치")

    for row in scan_scores:

        key = topic_key(row)

        for field, value in scored_map[key].items():
            if row.get(field) != value:
                raise RuntimeError(
                    f"기존 점수 변경: {key} {field}"
                )

        pair_report = scan_pair_map[work_key(row)]

        if (
            row["work_pair_decision"]
            != pair_report["decision"]
            or row["work_pair_hold_reasons"]
            != pair_report["hold_reasons"]
            or row["work_pair_review_flags"]
            != pair_report["review_flags"]
        ):
            raise RuntimeError("작품 위험 표시 불일치")

        expected_eligible = (
            not row["previously_reviewed_work_pair"]
            and pair_report["decision"] != "HOLD"
        )

        if (
            row["proposed_validation_eligible"]
            != expected_eligible
        ):
            raise RuntimeError("모집단 표시 불일치")

    scan_independent = {
        topic_key(r)
        for r in scan_scores
        if r["proposed_validation_eligible"]
    }

    if scan_independent != {
        topic_key(r) for r in independent
    }:
        raise RuntimeError("최종 독립 모집단 불일치")

    scan_primary = {
        topic_key(r)
        for r in scan_scores
        if r["proposed_validation_eligible"]
        and r["cross_encoder_score"] > -4.5
    }

    if scan_primary != {
        topic_key(r) for r in primary
    }:
        raise RuntimeError("최종 주요 모집단 불일치")

    # 최종 검사 근거도 평가 계획에 포함
    for path in [
        scan_summary_path,
        *[
            scan_dir / name
            for name in scan_summary["output_sha256"]
        ],
    ]:
        manifest[str(
            path.relative_to(ROOT)
        )] = sha256_file(path)

    print("[PASS] 전체 작품 쌍 검사 결과 검증")
    print("[PASS] 최종 주요 모집단 2,980개 확정")

    print("[PASS] 기존 추론 결과 검증")
    print("[PASS] 작품 쌍 위험 표시 검증")
    print("[PASS] 최종 독립 검증 모집단 확인")

    return (
        plan,
        independent,
        primary,
        original_map,
        expected_risk_pairs,
        manifest,
    )


# ==================================================
# 3. 기존 계획 변경 이력 작성
# ==================================================

def make_amendment(
    plan,
    risk_pairs,
    manifest,
):

    return {

        "amendment_version": (
            "b04-validation-amendment-v1"
        ),

        "snapshot_id": SNAPSHOT_ID,

        "original_plan_sha256": sha256_file(
            FULL / "validation_plan.json"
        ),

        "input_sha256": manifest,

        "reason": (
            "Propagate existing G0 risks to work pairs "
            "and hold a documented shared project."
        ),

        "excluded_work_pairs": [
            list(pair)
            for pair in sorted(risk_pairs)
        ],

        "shared_project_evidence": {

            "content_pair": [80422, 80425],

            "titles": ["파도", "첨벙"],

            "evidence": [
                "SAME_DIRECTOR",
                "SAME_RELEASE_YEAR",
                "SAME_STORED_CAST",
                "EXPLICIT_PROJECT_MENTION",
            ],

            "decision": "SHARED_PROJECT_RISK_HOLD",

            "same_work_confirmed": False,
        },

        "original_primary_population": 2994,

        "amended_primary_population": 2980,

        "amended_primary_work_pairs": 2263,

        "amended_score_band_counts": (
            EXPECTED_POPULATION
        ),

        "potential_service_candidates": 3052,

        "validation_population_finalized": True,

        "full_work_pair_scan": {
            "scanned_work_pairs": 14266,
            "hold_work_pairs": 3,
            "additional_hold_work_pairs": 0,
            "independent_candidates_all_bands": 25537,
            "review_flagged_primary_candidates": 3,
            "review_flags_are_automatic_exclusion": False,
            "creator_identity_method": "NAME_ONLY",
            "min_overview_length": 100,
            "min_overview_similarity": 0.90,
            "summary_sha256": sha256_file(
                FULL
                / "work_pair_metadata_scan_v1"
                / "summary.json"
            ),
        },

        "primary_validation": (
            plan["primary_validation"]
        ),

        "secondary_diagnostics": (
            plan["secondary_diagnostics"]
        ),

        "evaluation": plan["evaluation"],

        "success_criteria": (
            plan["success_criteria"]
        ),

        "sampling_details": {

            "primary_unit": "TOPIC_PAIR",

            "canonical_sort": [
                "topic_a",
                "topic_b",
            ],

            "primary_random_seed": (
                plan["primary_validation"]["seed"]
            ),

            "diagnostic_random_seed": (
                plan["secondary_diagnostics"]["seed"]
            ),

            "diagnostic_order": [
                "S1", "S2", "S3", "S4",
                "HIGH_DIRECTION_DIFFERENCE",
            ],

            "diagnostic_samples_mutually_disjoint": True,

            "high_direction_population": (
                "ALL_SCORE_BANDS_AFTER_EXCLUSIONS"
            ),

            "sample_id_shuffle_seed": 20261129,

            "blind_batch_size": 45,

            "work_topic_caps_in_primary": False,

            "diagnostics_used_for_policy": False,
        },

        "full_scores_already_observed": True,

        "new_evaluation_labels_observed": False,

        "original_threshold_changed": False,

        "original_success_criteria_changed": False,

        "original_plan_overwritten": False,

        "limitations": [
            "Population amended after observing scores",
            "No new independent labels observed",
            "Previous work pairs excluded",
            "Individual works and topics may repeat",
            "LLM consensus is not human ground truth",
        ],
    }


def prepare():

    if AMENDMENT.exists():
        raise FileExistsError(
            "기존 변경 이력 보존"
        )

    (
        plan,
        independent,
        primary,
        original_map,
        risk_pairs,
        manifest,
    ) = load_inputs()

    amendment = make_amendment(
        plan, risk_pairs, manifest
    )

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

    print("\n=== 평가 계획 변경 이력 저장 완료 ===")

    print("주요 모집단:", len(primary))
    print("점수 하한 변경 없음")
    print("합격 기준 변경 없음")
    print("표본 생성 없음")
    print("Amendment:", AMENDMENT)
    print("SHA-256:", sha256_file(AMENDMENT))


# ==================================================
# 4. 독립 표본 생성
# ==================================================

def select_samples(
    independent,
    primary,
    plan,
):

    selected = []

    used = set()

    primary_rng = random.Random(
        plan["primary_validation"]["seed"]
    )

    diagnostic_rng = random.Random(
        plan["secondary_diagnostics"]["seed"]
    )

    def take(pool, count, cohort, rng):

        available = [
            r for r in pool
            if topic_key(r) not in used
        ]

        if len(available) < count:
            raise RuntimeError(
                f"표본 부족: {cohort}"
            )

        for row in rng.sample(
            available, count
        ):

            used.add(topic_key(row))

            selected.append({
                "cohort": cohort,
                "scored_candidate": row,
            })

    # 주요 표본: 수정 모집단의 균등 무작위 추출

    take(
        primary,
        60,
        "PRIMARY",
        primary_rng,
    )

    # 점수 구간별 별도 진단

    for band in BANDS:

        pool = [
            r for r in independent
            if r["score_band"] == band
        ]

        take(
            pool,
            15,
            f"DIAGNOSTIC_{band}",
            diagnostic_rng,
        )

    # 방향 차이가 큰 후보 진단

    high_gap = [
        r for r in independent
        if r["directional_difference"] >= 3.0
    ]

    take(
        high_gap,
        10,
        "DIAGNOSTIC_HIGH_GAP",
        diagnostic_rng,
    )

    if len(selected) != 130:
        raise RuntimeError("표본 수 불일치")

    # 평가자에게 점수 구간과 평가 목적이
    # 드러나지 않도록 전체 표본을 섞는다.

    random.Random(20261129).shuffle(selected)

    return selected


# ==================================================
# 5. 블라인드 데이터 생성
# ==================================================

def blind_side(row, side):

    return {

        "title": row[f"title_{side}"],

        "release_year": row[
            f"release_year_{side}"
        ],

        "content_type": row[
            f"content_type_{side}"
        ],

        "topic": row[
            f"topic_name_{side}"
        ],

        "context": row[
            f"context_{side}"
        ],
    }


def build_outputs(selected, original_map):

    audit_rows = []

    blind_rows = []

    for i, sample in enumerate(
        selected, 1
    ):

        sample_id = f"V{i:03d}"

        scored = sample["scored_candidate"]

        original = original_map[
            topic_key(scored)
        ]

        audit_rows.append({

            "sample_id": sample_id,

            "cohort": sample["cohort"],

            "scored_candidate": scored,

            "original_candidate": original,
        })

        blind_rows.append({

            "sample_id": sample_id,

            "a": blind_side(original, "a"),

            "b": blind_side(original, "b"),
        })

    return audit_rows, blind_rows


def sample_stats(rows):

    result = {}

    for cohort in sorted({
        r["cohort"] for r in rows
    }):

        subset = [
            r["scored_candidate"]
            for r in rows
            if r["cohort"] == cohort
        ]

        topics = Counter(
            tid
            for r in subset
            for tid in topic_key(r)
        )

        works = Counter(
            cid
            for r in subset
            for cid in work_key(r)
        )

        result[cohort] = {

            "sample_count": len(subset),

            "score_bands": dict(Counter(
                r["score_band"]
                for r in subset
            )),

            "unique_topics": len(topics),

            "unique_works": len(works),

            "unique_work_pairs": len({
                work_key(r)
                for r in subset
            }),

            "max_topic_frequency": max(
                topics.values()
            ),

            "max_work_frequency": max(
                works.values()
            ),

            "high_direction_difference_count": sum(
                r["directional_difference"] >= 3
                for r in subset
            ),
        }

    return result


# ==================================================
# 6. 실행
# ==================================================

def run():

    if OUT.exists():
        raise FileExistsError(
            f"기존 평가 표본 보존: {OUT}"
        )

    if not AMENDMENT.exists():
        raise RuntimeError(
            "--prepare 먼저 실행"
        )

    (
        plan,
        independent,
        primary,
        original_map,
        risk_pairs,
        manifest,
    ) = load_inputs()

    amendment = read_json(AMENDMENT)

    actual = {
        k: v
        for k, v in amendment.items()
        if k != "created_at"
    }

    expected = make_amendment(
        plan, risk_pairs, manifest
    )

    if actual != expected:
        raise RuntimeError(
            "변경 이력 또는 입력 설정 불일치"
        )

    amendment_hash = sha256_file(
        AMENDMENT
    )

    selected = select_samples(
        independent,
        primary,
        plan,
    )

    audit_rows, blind_rows = build_outputs(
        selected,
        original_map,
    )

    if len({
        topic_key(r["scored_candidate"])
        for r in audit_rows
    }) != 130:
        raise RuntimeError("중복 표본 발견")

    if any(
        r["scored_candidate"][
            "previously_reviewed_work_pair"
        ]
        or r["scored_candidate"][
            "work_pair_risk_flags"
        ]
        for r in audit_rows
    ):
        raise RuntimeError(
            "제외 대상이 표본에 포함됨"
        )

    cohort_stats = sample_stats(audit_rows)

    if (
        cohort_stats["PRIMARY"]["sample_count"]
        != 60
    ):
        raise RuntimeError("주요 표본 수 오류")

    for relative, expected in manifest.items():
        check_hash(ROOT / relative, expected)

    check_hash(AMENDMENT, amendment_hash)

    temp = Path(tempfile.mkdtemp(
        prefix=".independent_validation_v2_",
        dir=FULL,
    ))

    write_json(
        temp / "sample_audit.json",
        audit_rows,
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

    # 기존 사전등록 평가 프롬프트를 그대로 재사용

    prompt = plan["evaluation"]["prompt"]

    (temp / "evaluation_prompt.txt").write_text(
        prompt + "\n",
        encoding="utf-8",
    )

    (temp / "reviews").mkdir()

    summary = {

        "evaluation_key": (
            "b04-independent-validation-v2"
        ),

        "snapshot_id": SNAPSHOT_ID,

        "original_plan_sha256": sha256_file(
            FULL / "validation_plan.json"
        ),

        "amendment_sha256": amendment_hash,

        "primary_population_count": 2980,
        "validation_population_finalized": True,

        "primary_sample_count": 60,

        "diagnostic_sample_count": 70,

        "total_sample_count": 130,

        "review_count_expected": 260,

        "cohort_stats": cohort_stats,

        "batch_files": batch_names,

        "output_sha256": {

            name: sha256_file(temp / name)

            for name in [
                "sample_audit.json",
                "evaluation_prompt.txt",
                *batch_names,
            ]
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

    print("\n=== 독립 검증 표본 생성 완료 ===")

    print(json.dumps(
        summary,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n저장:", OUT)
    print("DB 변경 없음")
    print("추론 및 외부 API 호출 없음")


def main():

    parser = argparse.ArgumentParser()

    mode = parser.add_mutually_exclusive_group(
        required=True
    )

    mode.add_argument(
        "--prepare",
        action="store_true",
    )

    mode.add_argument(
        "--run",
        action="store_true",
    )

    args = parser.parse_args()

    if args.prepare:
        prepare()
    else:
        run()


if __name__ == "__main__":
    main()
