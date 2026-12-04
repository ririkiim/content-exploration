
import json
import runpy
import tempfile

from pathlib import Path
from collections import Counter
from difflib import SequenceMatcher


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

OUT = FULL / "work_pair_metadata_scan_v1"

MIN_OVERVIEW_LENGTH = 100
MIN_OVERVIEW_SIMILARITY = 0.90

BANDS = ("S1", "S2", "S3", "S4")

KNOWN_PROJECT_PAIRS = {
    (79969, 80076): "SHARED_EXHIBITION",
    (80399, 80482): "ALTERNATE_CAST",
    (80422, 80425): "SHARED_PROJECT",
}


# ==================================================
# 1. 기존 코드 재사용
# ==================================================

previous = runpy.run_path(
    str(
        Path(__file__).with_name(
            "07_audit_work_pair_risks.py"
        )
    )
)

read_json = previous["read_json"]
write_json = previous["write_json"]
write_jsonl = previous["write_jsonl"]

sha256_file = previous["sha256_file"]
check_hash = previous["check_hash"]

normalize = previous["normalize"]
work_key = previous["work_key"]

load_metadata = previous["load_metadata"]


# ==================================================
# 2. 감독 및 출연진 명칭 추출
# ==================================================

def extract_names(value):

    names = set()

    if not isinstance(value, list):
        return names

    for item in value:

        if isinstance(item, dict):
            name = item.get("name")

        elif isinstance(item, str):
            name = item

        else:
            continue

        if isinstance(name, str):
            normalized = normalize(name)

            if normalized:
                names.add(normalized)

    return names


def prepare_metadata(row):

    meta = row["metadata"]

    creators = (
        extract_names(meta.get("directors"))
        | extract_names(meta.get("creators"))
    )

    cast = (
        extract_names(meta.get("movie_cast"))
        | extract_names(meta.get("tv_cast"))
    )

    return {
        "content_id": row["content_id"],
        "title": row["title"],
        "normalized_title": normalize(row["title"]),
        "release_year": row["release_year"],
        "overview": normalize(row["overview"]),
        "creators": creators,
        "cast": cast,
    }


# ==================================================
# 3. 작품 쌍 비교
# ==================================================

def compare_pair(pair, prepared, g0_pairs):

    a = prepared[pair[0]]
    b = prepared[pair[1]]

    shared_creators = (
        a["creators"] & b["creators"]
    )

    shared_cast = a["cast"] & b["cast"]

    same_creator = bool(shared_creators)

    text_a = a["overview"]
    text_b = b["overview"]

    sufficient_overview = (
        min(len(text_a), len(text_b))
        >= MIN_OVERVIEW_LENGTH
    )

    exact_overview = (
        sufficient_overview
        and text_a == text_b
    )

    title_a_in_b = bool(
        a["normalized_title"]
        and a["normalized_title"] in text_b
    )

    title_b_in_a = bool(
        b["normalized_title"]
        and b["normalized_title"] in text_a
    )

    similarity = None

    # 완전 일치는 모든 작품 쌍에서 검사.
    # 유사도 비교는 동일 감독/창작자 후보에만 수행.
    if exact_overview:

        similarity = 1.0

    elif same_creator and sufficient_overview:

        # 길이가 너무 다르면 0.9에 도달할 수 없으므로
        # 계산 비용을 줄이기 위해 상한부터 확인한다.

        length_upper_bound = (
            2 * min(len(text_a), len(text_b))
            / (len(text_a) + len(text_b))
        )

        if (
            length_upper_bound
            >= MIN_OVERVIEW_SIMILARITY
        ):

            similarity = SequenceMatcher(
                None,
                text_a,
                text_b,
                autojunk=False,
            ).ratio()

    hold_reasons = []
    review_flags = []

    if pair in g0_pairs:
        hold_reasons.append(
            "G0_RISK_PROPAGATED"
        )

    if pair in KNOWN_PROJECT_PAIRS:
        hold_reasons.append(
            "KNOWN_PROJECT_OR_VERSION_RISK"
        )

    if exact_overview:
        hold_reasons.append(
            "EXACT_LONG_OVERVIEW"
        )

    elif (
        same_creator
        and similarity is not None
        and similarity >= MIN_OVERVIEW_SIMILARITY
    ):
        hold_reasons.append(
            "SAME_CREATOR_HIGH_OVERVIEW_SIMILARITY"
        )

    # 배우 및 제목 일치는 오탐 가능성이 높으므로
    # 단독 HOLD 조건으로 사용하지 않는다.

    if same_creator and len(shared_cast) >= 2:
        review_flags.append(
            "SAME_CREATOR_SHARED_CAST"
        )

    if same_creator and (
        title_a_in_b or title_b_in_a
    ):
        review_flags.append(
            "SAME_CREATOR_CROSS_TITLE_MENTION"
        )

    if (
        a["normalized_title"]
        and a["normalized_title"]
        == b["normalized_title"]
    ):
        review_flags.append(
            "SAME_NORMALIZED_TITLE"
        )

    missing = []

    if not a["creators"] or not b["creators"]:
        missing.append("CREATOR_MISSING")

    if not a["cast"] or not b["cast"]:
        missing.append("CAST_MISSING")

    if not sufficient_overview:
        missing.append(
            "OVERVIEW_MISSING_OR_SHORT"
        )

    if hold_reasons:
        decision = "HOLD"

    elif review_flags:
        decision = "REVIEW_FLAG_ONLY"

    elif same_creator:
        decision = "SAME_CREATOR_ONLY"

    else:
        decision = "NO_RULE_TRIGGER"

    return {
        "content_a": pair[0],
        "content_b": pair[1],

        "title_a": a["title"],
        "title_b": b["title"],

        "release_year_a": a["release_year"],
        "release_year_b": b["release_year"],

        "shared_creator_names": sorted(
            shared_creators
        ),

        "shared_cast_names": sorted(
            shared_cast
        ),

        "shared_cast_count": len(shared_cast),

        "same_creator_name": same_creator,

        "overview_length_a": len(text_a),
        "overview_length_b": len(text_b),

        "exact_long_overview": exact_overview,

        "overview_character_similarity": similarity,

        "title_a_in_overview_b": title_a_in_b,

        "title_b_in_overview_a": title_b_in_a,

        "known_relationship": (
            KNOWN_PROJECT_PAIRS.get(pair)
        ),

        "hold_reasons": hold_reasons,

        "review_flags": review_flags,

        "missing_metadata": missing,

        "decision": decision,

        "confirmed_same_work": False,
    }


# ==================================================
# 4. 모집단 및 활용 후보 집계
# ==================================================

def population_stats(rows):

    counts = Counter(
        row["score_band"]
        for row in rows
    )

    return {
        "candidate_count": len(rows),

        "unique_work_pair_count": len({
            work_key(row)
            for row in rows
        }),

        "unique_topic_count": len({
            tid
            for row in rows
            for tid in (
                row["topic_a"],
                row["topic_b"],
            )
        }),

        "score_band_counts": {
            band: counts[band]
            for band in BANDS
        },
    }


# ==================================================
# 5. Main
# ==================================================

def main():

    if OUT.exists():
        raise FileExistsError(
            f"기존 결과 보존: {OUT}"
        )

    (
        candidates,
        scored,
        original_map,
        g0,
        previous_work_pairs,
        manifest,
    ) = previous["load_inputs"]()

    # 이전 위험 분석 산출물 검증

    audit_summary = read_json(
        AUDIT / "summary.json"
    )

    if audit_summary["input_sha256"] != manifest:
        raise RuntimeError(
            "기존 위험 분석 입력 불일치"
        )

    for name, expected in (
        audit_summary["output_sha256"].items()
    ):
        check_hash(AUDIT / name, expected)

    reports = read_json(
        AUDIT / "inspected_work_pairs.json"
    )

    if {
        work_key(row)
        for row in reports
    } != set(KNOWN_PROJECT_PAIRS):
        raise RuntimeError(
            "기존 조사 작품 쌍 불일치"
        )

    g0_pairs = {
        work_key(original_map[key])
        for key in g0
    }

    pairs = sorted({
        work_key(row)
        for row in candidates
    })

    if len(pairs) != 14266:
        raise RuntimeError(
            "전체 고유 작품 쌍 수 불일치"
        )

    content_ids = {
        cid
        for pair in pairs
        for cid in pair
    }

    print("전체 작품 수:", len(content_ids))
    print("전체 작품 쌍:", len(pairs))

    # DB에서 작품 메타데이터 한 번만 조회

    metadata = load_metadata(content_ids)

    # 이전 위험 점검 이후 주요 작품 데이터가
    # 달라지지 않았는지 확인한다.

    for report in reports:

        for side in ("a", "b"):

            cid = report[f"content_{side}"]

            if (
                metadata[cid]
                != report[f"metadata_{side}"]
            ):
                raise RuntimeError(
                    f"기존 조사 메타데이터 변경: {cid}"
                )

    prepared = {
        cid: prepare_metadata(row)
        for cid, row in metadata.items()
    }

    pair_reports = []

    print("\n=== 전체 작품 쌍 검사 ===")

    for i, pair in enumerate(pairs, 1):

        pair_reports.append(
            compare_pair(
                pair,
                prepared,
                g0_pairs,
            )
        )

        if i % 2000 == 0:
            print(
                f"[{i}/{len(pairs)}]",
                flush=True,
            )

    pair_map = {
        work_key(row): row
        for row in pair_reports
    }

    hold_pairs = {
        work_key(row)
        for row in pair_reports
        if row["decision"] == "HOLD"
    }

    if not set(KNOWN_PROJECT_PAIRS) <= hold_pairs:
        raise RuntimeError(
            "기존 위험 작품 쌍 보존 실패"
        )

    new_hold_pairs = (
        hold_pairs - set(KNOWN_PROJECT_PAIRS)
    )

    # ------------------------------------------------
    # 주요 평가 모집단 및 서비스 활용 후보 비교
    # ------------------------------------------------

    original_primary = [
        row for row in scored

        if row["cross_encoder_score"] > -4.5

        and not row[
            "previously_reviewed_work_pair"
        ]
    ]

    previous_audit_primary = [
        row for row in original_primary

        if work_key(row)
        not in KNOWN_PROJECT_PAIRS
    ]

    if len(original_primary) != 2994:
        raise RuntimeError(
            "기존 모집단 수량 불일치"
        )

    if len(previous_audit_primary) != 2980:
        raise RuntimeError(
            "이전 위험 검사 모집단 불일치"
        )

    independent = [
        row for row in scored

        if not row[
            "previously_reviewed_work_pair"
        ]

        and work_key(row) not in hold_pairs
    ]

    proposed_primary = [
        row for row in independent
        if row["cross_encoder_score"] > -4.5
    ]

    potential_service = [
        row for row in scored

        if row["cross_encoder_score"] > -4.5

        and work_key(row) not in hold_pairs
    ]

    held_scored = [
        row for row in scored
        if work_key(row) in hold_pairs
    ]

    same_creator_primary = [
        row for row in proposed_primary
        if pair_map[
            work_key(row)
        ]["same_creator_name"]
    ]

    review_flag_primary = [
        row for row in proposed_primary
        if pair_map[
            work_key(row)
        ]["review_flags"]
    ]

    # 기존 추론 결과는 별도 보존하고
    # 새로운 위험 분석 정보만 추가한다.

    annotated = []

    for row in scored:

        pair_report = pair_map[
            work_key(row)
        ]

        annotated.append({
            **row,

            "work_pair_decision": (
                pair_report["decision"]
            ),

            "work_pair_hold_reasons": (
                pair_report["hold_reasons"]
            ),

            "work_pair_review_flags": (
                pair_report["review_flags"]
            ),

            "same_creator_name": (
                pair_report["same_creator_name"]
            ),

            "known_relationship": (
                pair_report["known_relationship"]
            ),

            "proposed_validation_eligible": (
                not row[
                    "previously_reviewed_work_pair"
                ]
                and pair_report[
                    "decision"
                ] != "HOLD"
            ),

            "relation_accepted": False,
        })

    # ------------------------------------------------
    # 결과 및 출처 보존
    # ------------------------------------------------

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

    for relative, expected in manifest.items():
        check_hash(ROOT / relative, expected)

    summary = {
        "scan_version": (
            "work_pair_metadata_scan_v1"
        ),

        "snapshot_id": SNAPSHOT_ID,

        "input_sha256": manifest,

        "content_count": len(content_ids),

        "scanned_work_pair_count": len(pairs),

        "rules": {
            "min_overview_length": (
                MIN_OVERVIEW_LENGTH
            ),

            "min_overview_similarity": (
                MIN_OVERVIEW_SIMILARITY
            ),

            "creator_comparison": "NAME_ONLY",

            "cast_overlap_is_hold_rule": False,

            "title_mention_is_hold_rule": False,
        },

        "decision_counts": dict(Counter(
            row["decision"]
            for row in pair_reports
        )),

        "hold_reason_counts": dict(Counter(
            reason
            for row in pair_reports
            for reason in row["hold_reasons"]
        )),

        "review_flag_counts": dict(Counter(
            flag
            for row in pair_reports
            for flag in row["review_flags"]
        )),

        "missing_metadata_counts": dict(Counter(
            flag
            for row in pair_reports
            for flag in row["missing_metadata"]
        )),

        "known_hold_work_pair_count": len(
            KNOWN_PROJECT_PAIRS
        ),

        "total_hold_work_pair_count": len(
            hold_pairs
        ),

        "new_hold_work_pair_count": len(
            new_hold_pairs
        ),

        "new_hold_work_pairs": [
            pair_map[pair]
            for pair in sorted(new_hold_pairs)
        ],

        "population": {

            "original_primary": population_stats(
                original_primary
            ),

            "previous_audit_primary": population_stats(
                previous_audit_primary
            ),

            "proposed_primary": population_stats(
                proposed_primary
            ),

            "proposed_independent_all_bands": (
                population_stats(independent)
            ),

            "potential_service_candidates": (
                population_stats(potential_service)
            ),

            "held_scored_candidates": (
                population_stats(held_scored)
            ),

            "same_creator_primary": (
                population_stats(same_creator_primary)
            ),

            "review_flag_primary": (
                population_stats(review_flag_primary)
            ),
        },

        "validation_population_finalized": False,

        "samples_generated": False,
        "policy_changed": False,
        "db_changed": False,
        "model_inference_performed": False,
        "llm_api_called": False,
    }

    temp = Path(tempfile.mkdtemp(
        prefix=".work_pair_metadata_scan_v1_",
        dir=FULL,
    ))

    outputs = {
        "metadata_snapshot.jsonl": [
            metadata[cid]
            for cid in sorted(metadata)
        ],

        "work_pair_metadata.jsonl": pair_reports,

        "annotated_scores.jsonl": annotated,
    }

    for name, rows in outputs.items():
        write_jsonl(temp / name, rows)

    summary["output_sha256"] = {
        name: sha256_file(temp / name)
        for name in outputs
    }

    write_json(
        temp / "summary.json",
        summary,
    )

    temp.rename(OUT)

    print("\n=== 전체 작품 쌍 검사 완료 ===")

    print(json.dumps(
        summary,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n=== 새롭게 발견된 HOLD 작품 쌍 ===")

    for pair in sorted(new_hold_pairs):

        row = pair_map[pair]

        print(
            row["title_a"],
            "<->",
            row["title_b"],
            "|", row["hold_reasons"],
            "| 유사도:",
            row["overview_character_similarity"],
        )

    print("\n저장:", OUT)

    print("DB 변경 없음")
    print("모델 추론 없음")
    print("외부 API 호출 없음")


if __name__ == "__main__":
    main()
