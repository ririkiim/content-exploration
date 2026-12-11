
import os
import json
import math
import hashlib
import tempfile
import unicodedata

from pathlib import Path
from collections import Counter, defaultdict
from difflib import SequenceMatcher

import psycopg

from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[3]

load_dotenv(ROOT / ".env")

SNAPSHOT_ID = "20261126T112015675981Z"

BASE = (
    ROOT
    / "data/enrichment/enrichment_v2"
    / "embeddings/topics"
    / SNAPSHOT_ID
    / "b04_topic_candidates_v1"
)

FULL = BASE / "cross_encoder_full_v1"

EVAL = BASE / "evaluation_1"

OUT = FULL / "work_pair_risk_audit_v1"

# 이전 분석에서 추가 확인이 필요했던 작품 쌍.
# 동일 작품으로 확정하는 것이 아니라 조사 대상으로 지정.
WATCH_PAIRS = {
    (80422, 80425): "POSSIBLE_SHARED_PROJECT"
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
    digest = hashlib.sha256()

    with path.open("rb") as f:
        for chunk in iter(
            lambda: f.read(1024 * 1024), b""
        ):
            digest.update(chunk)

    return digest.hexdigest()


def check_hash(path, expected):

    if sha256_file(path) != expected:
        raise RuntimeError(
            f"해시 불일치: {path}"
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


def normalize(text):

    return " ".join(
        unicodedata.normalize(
            "NFC", text or ""
        ).split()
    ).casefold()


def write_json(path, data):

    path.write_text(
        json.dumps(
            data,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        ) + "\n",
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
                ) + "\n"
            )


# ==================================================
# 2. 기존 실험 데이터 검증
# ==================================================

def load_inputs():

    plan_path = FULL / "validation_plan.json"

    summary_path = FULL / "summary.json"

    scored_path = FULL / "scored_candidates.jsonl"

    candidate_path = BASE / "candidates.jsonl"

    audit_path = EVAL / "sample_audit.json"

    plan = read_json(plan_path)

    summary = read_json(summary_path)

    check_hash(
        plan_path,
        summary["plan_sha256"],
    )

    check_hash(
        scored_path,
        summary["output_sha256"],
    )

    check_hash(
        candidate_path,
        plan["input_manifest"]["candidate_sha256"],
    )

    check_hash(
        audit_path,
        plan["input_manifest"]["sample_audit_sha256"],
    )

    candidates = read_jsonl(candidate_path)

    scored = read_jsonl(scored_path)

    audit = read_json(audit_path)

    original_map = {
        topic_key(row): row
        for row in candidates
    }

    scored_map = {
        topic_key(row): row
        for row in scored
    }

    if (
        len(candidates) != 25927
        or len(original_map) != 25927
        or len(scored) != 25918
        or len(scored_map) != 25918
        or len(audit) != 117
    ):
        raise RuntimeError(
            "기존 후보 또는 평가 수량 불일치"
        )

    if not set(scored_map) <= set(original_map):

        raise RuntimeError(
            "원본에 없는 점수 후보 발견"
        )

    excluded = (
        set(original_map) - set(scored_map)
    )

    g0 = {
        topic_key(row["candidate"])
        for row in audit
        if row["group"] == "G0_DUPLICATE_RISK"
    }

    if excluded != g0 or len(g0) != 9:

        raise RuntimeError(
            "기존 G0 제외 후보 불일치"
        )

    previous_work_pairs = {
        work_key(row["candidate"])
        for row in audit
    }

    for row in scored:

        original = original_map[topic_key(row)]

        if work_key(row) != work_key(original):

            raise RuntimeError(
                "작품 쌍 ID 불일치"
            )

        expected = (
            work_key(row) in previous_work_pairs
        )

        if (
            row["previously_reviewed_work_pair"]
            != expected
        ):
            raise RuntimeError(
                "이전 평가 작품 쌍 표시 불일치"
            )

        if row["relation_accepted"]:

            raise RuntimeError(
                "예상하지 못한 채택 상태"
            )

        score = row["cross_encoder_score"]

        if not math.isfinite(score):

            raise RuntimeError(
                "유효하지 않은 점수"
            )

        if (
            row["primary_score_eligible"]
            != (score > -4.5)
        ):
            raise RuntimeError(
                "점수 하한 표시 불일치"
            )

    actual_primary = sum(
        r["cross_encoder_score"] > -4.5
        and not r["previously_reviewed_work_pair"]
        for r in scored
    )

    if actual_primary != 2994:

        raise RuntimeError(
            "기존 주요 검증 모집단 불일치"
        )

    manifest = {
        str(path.relative_to(ROOT)): sha256_file(path)
        for path in (
            plan_path,
            summary_path,
            scored_path,
            candidate_path,
            audit_path,
        )
    }

    print("[PASS] 기존 실험 및 파일 검증")
    print("[PASS] G0 제외 대상 9개 확인")
    print("[PASS] 기존 독립 검증 모집단 2,994개 확인")

    return (
        candidates,
        scored,
        original_map,
        g0,
        previous_work_pairs,
        manifest,
    )


# ==================================================
# 3. 위험 작품 쌍에 대한 메타데이터 확인
# ==================================================

def load_metadata(content_ids):

    result = {}

    with psycopg.connect(
        os.environ["ENRICHMENT_DB_DSN"]
    ) as conn:

        with conn.cursor() as cur:

            cur.execute(
                "SET TRANSACTION ISOLATION LEVEL "
                "REPEATABLE READ"
            )

            cur.execute(
                "SET TRANSACTION READ ONLY"
            )

            cur.execute("""
                SET LOCAL statement_timeout = '120s'
            """)

            cur.execute("""
                SELECT
                    c.content_id,
                    c.title,
                    c.original_title,
                    c.content_type,
                    c.release_year,

                    COALESCE(
                        m.overview,
                        t.overview,
                        ''
                    ),

                    jsonb_build_object(
                        'directors',
                        to_jsonb(m)->'directors',

                        'creators',
                        to_jsonb(t)->'creators',

                        'movie_cast',
                        to_jsonb(m)->'cast_members',

                        'tv_cast',
                        to_jsonb(t)->'cast_members',

                        'runtime',
                        to_jsonb(m)->'runtime',

                        'release_date',
                        to_jsonb(m)->'release_date',

                        'movie_production_companies',
                        to_jsonb(m)->'production_companies',

                        'tv_production_companies',
                        to_jsonb(t)->'production_companies'
                    )

                FROM public.content c

                LEFT JOIN public.movie_detail m
                  ON m.content_id = c.content_id

                LEFT JOIN public.tv_detail t
                  ON t.content_id = c.content_id

                WHERE c.content_id = ANY(%s)

                ORDER BY c.content_id
            """, (sorted(content_ids),))

            for row in cur.fetchall():

                result[int(row[0])] = {
                    "content_id": int(row[0]),
                    "title": row[1],
                    "original_title": row[2],
                    "content_type": row[3],
                    "release_year": row[4],
                    "overview": row[5],
                    "metadata": row[6],
                }

    if set(result) != set(content_ids):

        raise RuntimeError(
            "위험 작품의 메타데이터 누락"
        )

    return result


def compare_metadata(a, b):

    overview_a = normalize(a["overview"])
    overview_b = normalize(b["overview"])

    comparable = bool(
        overview_a and overview_b
    )

    return {

        "same_normalized_title": (
            normalize(a["title"])
            == normalize(b["title"])
        ),

        "same_release_year": (
            a["release_year"] == b["release_year"]
            if (
                a["release_year"] is not None
                and b["release_year"] is not None
            )
            else None
        ),

        "same_normalized_overview": (
            overview_a == overview_b
            if comparable
            else None
        ),

        "overview_character_similarity": (
            SequenceMatcher(
                None,
                overview_a,
                overview_b,
                autojunk=False,
            ).ratio()
            if comparable
            else None
        ),

        "overview_length_a": len(overview_a),

        "overview_length_b": len(overview_b),

        "directors_a": (
            a["metadata"]["directors"]
        ),

        "directors_b": (
            b["metadata"]["directors"]
        ),

        "identity_confirmed": False,
    }


# ==================================================
# 4. 작품 쌍 단위 위험 분석
# ==================================================

def analyze(
    candidates,
    scored,
    original_map,
    g0,
    previous_work_pairs,
):

    original_by_work = defaultdict(list)

    scored_by_work = defaultdict(list)

    g0_by_work = defaultdict(list)

    for row in candidates:

        original_by_work[
            work_key(row)
        ].append(row)

    for row in scored:

        scored_by_work[
            work_key(row)
        ].append(row)

    for key in sorted(g0):

        row = original_map[key]

        g0_by_work[
            work_key(row)
        ].append(row)

    risk_pairs = set(g0_by_work)

    if not set(WATCH_PAIRS) <= set(original_by_work):

        raise RuntimeError(
            "추가 조사 작품 쌍 ID 확인 필요"
        )

    inspected_pairs = (
        risk_pairs | set(WATCH_PAIRS)
    )

    metadata = load_metadata({
        cid
        for pair in inspected_pairs
        for cid in pair
    })

    reports = []

    for pair in sorted(inspected_pairs):

        rows = scored_by_work[pair]

        originals = original_by_work[pair]

        a = metadata[pair[0]]
        b = metadata[pair[1]]

        reasons = []

        if pair in risk_pairs:

            reasons.append(
                "G0_RISK_PROPAGATED"
            )

        if pair in WATCH_PAIRS:

            reasons.append(
                WATCH_PAIRS[pair]
            )

        reports.append({

            "content_a": pair[0],

            "content_b": pair[1],

            "title_a": a["title"],

            "title_b": b["title"],

            "risk_reasons": reasons,

            "g0_topic_pair_count": len(
                g0_by_work.get(pair, [])
            ),

            "original_candidate_count": len(
                originals
            ),

            "scored_candidate_count": len(rows),

            "score_band_counts": dict(Counter(
                r["score_band"]
                for r in rows
            )),

            "primary_candidate_count": sum(
                r["cross_encoder_score"] > -4.5
                and not r[
                    "previously_reviewed_work_pair"
                ]
                for r in rows
            ),

            "previously_reviewed_work_pair": (
                pair in previous_work_pairs
            ),

            "metadata_a": a,

            "metadata_b": b,

            "metadata_comparison": (
                compare_metadata(a, b)
            ),

            "highest_scoring_topic_pairs": [

                {
                    "topic_a": r["topic_a"],

                    "topic_b": r["topic_b"],

                    "topic_name_a": original_map[
                        topic_key(r)
                    ]["topic_name_a"],

                    "topic_name_b": original_map[
                        topic_key(r)
                    ]["topic_name_b"],

                    "context_a": original_map[
                        topic_key(r)
                    ]["context_a"],

                    "context_b": original_map[
                        topic_key(r)
                    ]["context_b"],

                    "score": r[
                        "cross_encoder_score"
                    ],
                }

                for r in sorted(
                    rows,
                    key=lambda r: (
                        -r["cross_encoder_score"],
                        topic_key(r),
                    )
                )[:5]
            ],

            "confirmed_same_work": False,

            "decision": (
                "G0_RISK_HOLD"
                if pair in risk_pairs
                else "INSPECTION_REQUIRED"
            ),
        })

    return reports, risk_pairs


# ==================================================
# 5. 위험 표시 전후 비교
# ==================================================

def annotate_scores(
    scored,
    risk_pairs,
):

    result = []

    for row in scored:

        pair = work_key(row)

        reasons = []

        if pair in risk_pairs:

            reasons.append(
                "G0_RISK_PROPAGATED"
            )

        if pair in WATCH_PAIRS:

            reasons.append(
                WATCH_PAIRS[pair]
            )

        result.append({

            **row,

            "work_pair_risk_flags": reasons,

            "g0_work_pair_risk": (
                pair in risk_pairs
            ),

            "additional_inspection_required": (
                pair in WATCH_PAIRS
            ),

            "confirmed_same_work": False,

            # 기존 점수 및 평가 대상 여부는
            # 그대로 보존한다.

            "validation_population_finalized": False,

            "relation_accepted": False,
        })

    return result


def summarize_population(rows):

    def stats(subset):

        bands = Counter(
            r["score_band"]
            for r in subset
        )

        return {

            "candidate_count": len(subset),

            "unique_work_pair_count": len({
                work_key(r)
                for r in subset
            }),

            "score_band_counts": {
                band: bands[band]
                for band in (
                    "S1", "S2", "S3", "S4"
                )
            },
        }

    original_primary = [
        r for r in rows
        if r["cross_encoder_score"] > -4.5
        and not r[
            "previously_reviewed_work_pair"
        ]
    ]

    g0_removed = [
        r for r in original_primary
        if not r["g0_work_pair_risk"]
    ]

    additional_removed = [
        r for r in g0_removed
        if not r[
            "additional_inspection_required"
        ]
    ]

    return {

        "all_scored": stats(rows),

        "g0_propagated_candidates": stats([
            r for r in rows
            if r["g0_work_pair_risk"]
        ]),

        "additional_inspection_candidates": stats([
            r for r in rows
            if r["additional_inspection_required"]
        ]),

        "original_primary_population": stats(
            original_primary
        ),

        "primary_excluding_g0_work_pairs": stats(
            g0_removed
        ),

        # 추가 조사 대상까지 제외했을 경우의
        # 민감도 분석. 아직 최종 제외 결정은 아님.

        "primary_excluding_all_inspected_pairs": stats(
            additional_removed
        ),
    }


# ==================================================
# 6. 허브 분포 확인
# ==================================================

def summarize_hubs(rows):

    result = {}

    for band in ("S1", "S2", "S3", "S4"):

        subset = [
            r for r in rows

            if r["score_band"] == band

            and not r[
                "previously_reviewed_work_pair"
            ]

            and not r["g0_work_pair_risk"]
        ]

        topic_counts = Counter()

        work_counts = Counter()

        pair_counts = Counter()

        for row in subset:

            topic_counts.update(
                topic_key(row)
            )

            work_counts.update(
                work_key(row)
            )

            pair_counts[
                work_key(row)
            ] += 1

        result[band] = {

            "candidate_count": len(subset),

            "unique_topics": len(topic_counts),

            "unique_works": len(work_counts),

            "unique_work_pairs": len(pair_counts),

            "top_10_topics": [
                {
                    "topic_id": tid,
                    "candidate_count": count,
                }
                for tid, count
                in topic_counts.most_common(10)
            ],

            "top_10_works": [
                {
                    "content_id": cid,
                    "candidate_count": count,
                }
                for cid, count
                in work_counts.most_common(10)
            ],

            "top_10_work_pairs": [
                {
                    "content_pair": list(pair),
                    "candidate_count": count,
                }
                for pair, count
                in pair_counts.most_common(10)
            ],

            "high_direction_difference_count": sum(
                r["directional_difference"] >= 3.0
                for r in subset
            ),
        }

    return result


# ==================================================
# 7. Main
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
    ) = load_inputs()

    reports, risk_pairs = analyze(
        candidates,
        scored,
        original_map,
        g0,
        previous_work_pairs,
    )

    annotated = annotate_scores(
        scored,
        risk_pairs,
    )

    population = summarize_population(
        annotated
    )

    hubs = summarize_hubs(
        annotated
    )

    for relative, expected in manifest.items():

        check_hash(
            ROOT / relative,
            expected,
        )

    summary = {

        "audit_version": "work_pair_risk_audit_v1",

        "snapshot_id": SNAPSHOT_ID,

        "input_sha256": manifest,

        "original_g0_topic_pair_count": len(g0),

        "g0_work_pair_count": len(risk_pairs),

        "additional_inspection_pair_count": len(
            WATCH_PAIRS
        ),

        "inspected_unique_work_pair_count": len(
            reports
        ),

        "population": population,

        "same_work_confirmed": False,

        "validation_population_finalized": False,

        "validation_plan_changed": False,

        "samples_generated": False,

        "policy_changed": False,

        "db_changed": False,

        "model_inference_performed": False,

        "llm_api_called": False,
    }

    temp = Path(tempfile.mkdtemp(
        prefix=".work_pair_risk_audit_v1_",
        dir=FULL,
    ))

    write_json(
        temp / "inspected_work_pairs.json",
        reports,
    )

    write_jsonl(
        temp / "annotated_scores.jsonl",
        annotated,
    )

    write_json(
        temp / "hub_report.json",
        hubs,
    )

    summary["output_sha256"] = {

        name: sha256_file(temp / name)

        for name in (

            "inspected_work_pairs.json",

            "annotated_scores.jsonl",

            "hub_report.json",
        )
    }

    write_json(
        temp / "summary.json",
        summary,
    )

    temp.rename(OUT)

    print("\n=== 작품 쌍 중복 위험 분석 완료 ===")

    print(json.dumps(
        summary,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n=== 조사 대상 작품 쌍 ===")

    for report in reports:

        print(
            "\n",
            report["title_a"],
            "<->",
            report["title_b"],
        )

        print(
            "위험:",
            report["risk_reasons"],
        )

        print(
            "점수 계산 후보:",
            report["scored_candidate_count"],
        )

        print(
            "주요 모집단 후보:",
            report["primary_candidate_count"],
        )

        print(
            "기존 평가 작품:",
            report[
                "previously_reviewed_work_pair"
            ],
        )

        print(json.dumps(
            report["metadata_comparison"],
            ensure_ascii=False,
            indent=2,
        ))

        if (
            report["content_a"],
            report["content_b"],
        ) in WATCH_PAIRS:

            print("\n--- 작품 A ---")

            print(json.dumps(
                report["metadata_a"],
                ensure_ascii=False,
                indent=2,
            ))

            print("\n--- 작품 B ---")

            print(json.dumps(
                report["metadata_b"],
                ensure_ascii=False,
                indent=2,
            ))

    print("\n저장:", OUT)

    print("DB 변경 없음")
    print("모델 추론 없음")
    print("기존 평가 계획 변경 없음")


if __name__ == "__main__":
    main()
