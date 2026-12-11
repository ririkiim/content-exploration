import argparse
import json
import os
import random

from collections import Counter, defaultdict
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


ROOT = Path(__file__).resolve().parents[3]

OUTPUT_ROOT = (
    ROOT
    / "data/enrichment/enrichment_v2/evaluations"
)

PROMPT_VERSION = "topic-concept-blind-v1"

SEED = 20261126

SAMPLE_PLAN = {
    "SOURCE_KEYWORD": 12,
    "EXACT_NORMALIZED_LOW": 12,
    "EXACT_NORMALIZED_PASS": 8,
    "STRONG_RANK_1_3": 15,
    "STRONG_RANK_4_5": 15,
    "STRONG_RANK_6_10": 15,
    "SEMANTIC_WEAK": 15,
    "WIKIDATA_HOLD": 8,
}

RUBRIC = {
    "DIRECT": (
        "토픽의 핵심 내용과 직접적으로 관련되며 "
        "다른 콘텐츠 탐색에 유용한 개념"
    ),
    "INDIRECT": (
        "핵심 개념은 아니지만 맥락상 의미 있는 "
        "간접 탐색 연결을 제공하는 개념"
    ),
    "IRRELEVANT": (
        "관련성이 없거나 지나치게 일반적이거나 "
        "잘못된 탐색 경로를 유도하는 개념"
    ),
    "UNCERTAIN": (
        "제공된 토픽과 맥락만으로 "
        "적절성을 판단하기 어려운 개념"
    ),
}


def connect():
    return psycopg.connect(
        os.environ["ENRICHMENT_DB_DSN"],
        row_factory=dict_row,
    )


# ==================================================
# 01. DB 후보 로드
# ==================================================

def load_candidates(cur, run_id):

    cur.execute(
        """
        SELECT
            c.candidate_id,
            c.topic_id,
            c.concept_id,

            t.original_name AS topic_name,
            t.context_text AS context,

            d.concept_label,

            array_agg(
                e.method ORDER BY e.method
            ) AS methods,

            MAX(e.candidate_tier)
                AS candidate_tier,

            MAX(e.rrf_rank)
                AS rrf_rank,

            MAX(e.rrf_score)
                AS rrf_score,

            MAX(e.name_similarity)
                AS name_similarity,

            MAX(e.anchor_similarity)
                AS anchor_similarity,

            MAX(e.concept_idf)
                AS idf,

            MAX(e.concept_df)
                AS content_df,

            bool_or(
                e.is_existing_content_concept
            ) AS already_in_content

        FROM enrichment.topic_concept_candidate c

        JOIN enrichment.topic_concept_evidence e
          ON e.candidate_id = c.candidate_id

        JOIN enrichment.topic_candidate t
          ON t.topic_id = c.topic_id

        JOIN dictionary_v2.concept d
          ON d.concept_id = c.concept_id

        WHERE e.run_id = %s

        GROUP BY
            c.candidate_id,
            c.topic_id,
            c.concept_id,
            t.original_name,
            t.context_text,
            d.concept_label

        ORDER BY c.candidate_id
        """,
        (run_id,),
    )

    return cur.fetchall()


# ==================================================
# 02. 평가 구간 분류
# ==================================================

def classify(row):

    methods = set(row["methods"])
    tier = row["candidate_tier"]
    rank = row["rrf_rank"]

    if "SOURCE_KEYWORD" in methods:
        return "SOURCE_KEYWORD"

    if methods & {"EXACT", "NORMALIZED"}:

        if tier in {"STRONG", "WEAK"}:
            return "EXACT_NORMALIZED_PASS"

        return "EXACT_NORMALIZED_LOW"

    if "SEMANTIC" in methods:

        if tier == "STRONG":

            if rank is None or not 1 <= rank <= 10:
                raise RuntimeError(
                    f"잘못된 STRONG 순위: {row}"
                )

            if rank <= 3:
                return "STRONG_RANK_1_3"

            if rank <= 5:
                return "STRONG_RANK_4_5"

            return "STRONG_RANK_6_10"

        if tier == "WEAK":
            return "SEMANTIC_WEAK"

    if "WIKIDATA_SEARCH" in methods:
        return "WIKIDATA_HOLD"

    return "EXCLUDED_BELOW_THRESHOLD"


# ==================================================
# 03. 고정 seed 표본 추출
# ==================================================

def sample_candidates(candidates):

    groups = defaultdict(list)

    for row in candidates:
        groups[classify(row)].append(row)

    rng = random.Random(SEED)

    selected = []

    population = {
        name: len(rows)
        for name, rows in sorted(groups.items())
    }

    for stratum, count in SAMPLE_PLAN.items():

        pool = sorted(
            groups[stratum],
            key=lambda r: r["candidate_id"],
        )

        if len(pool) < count:
            raise RuntimeError(
                f"{stratum}: 모집단 {len(pool)}개, "
                f"요구 표본 {count}개"
            )

        picked = rng.sample(pool, count)

        for row in picked:
            selected.append({
                **row,
                "stratum": stratum,
                "stratum_population": len(pool),
                "stratum_sample_size": count,
                "sampling_weight": len(pool) / count,
            })

    # GPT가 표본 순서를 통해
    # 발견 방식을 추측하지 못하도록 섞는다.

    rng.shuffle(selected)

    assert len(selected) == 100

    assert len({
        r["candidate_id"]
        for r in selected
    }) == 100

    # 사람 검토 대상도 평가 전에 미리 선택
    human_rng = random.Random(SEED + 1)

    human_indices = set(
        human_rng.sample(range(100), 20)
    )

    for i, row in enumerate(selected):

        row["sample_key"] = f"S{i + 1:03d}"

        row["human_review_selected"] = (
            i in human_indices
        )

    return selected, population


# ==================================================
# 04. 평가 실험과 표본 DB 저장
# ==================================================

def save_evaluation(
    cur,
    run_id,
    policy_id,
    evaluation_key,
    selected,
    population,
):

    cur.execute(
        """
        INSERT INTO enrichment.concept_link_evaluation (
            evaluation_key,
            run_id,
            policy_id,
            sampling_seed,
            requested_sample_size,
            sampling_plan,
            population_summary,
            prompt_version,
            rubric
        )
        VALUES (
            %s, %s, %s, %s, %s,
            %s, %s, %s, %s
        )
        RETURNING evaluation_id
        """,
        (
            evaluation_key,
            run_id,
            policy_id,
            SEED,
            100,
            Jsonb({
                "strata": SAMPLE_PLAN,
                "human_sample_size": 20,
                "human_seed": SEED + 1,
                "human_selection": (
                    "simple_random_from_fixed_sample"
                ),
                "sampling_method": (
                    "stratified_without_replacement"
                ),
            }),
            Jsonb(population),
            PROMPT_VERSION,
            Jsonb(RUBRIC),
        ),
    )

    evaluation_id = cur.fetchone()["evaluation_id"]

    records = []

    for row in selected:

        blind = {
            "sample_key": row["sample_key"],
            "topic_name": row["topic_name"],
            "context": row["context"],
            "concept_label": row["concept_label"],
        }

        audit = dict(row)

        records.append((
            evaluation_id,
            row["candidate_id"],
            row["sample_key"],
            row["stratum"],
            row["stratum_population"],
            Jsonb(blind),
            Jsonb(audit),
        ))

    cur.executemany(
        """
        INSERT INTO enrichment.concept_link_sample (
            evaluation_id,
            candidate_id,
            sample_key,
            stratum,
            stratum_population,
            blind_payload,
            audit_payload
        )
        VALUES (
            %s, %s, %s, %s, %s, %s, %s
        )
        """,
        records,
    )

    cur.execute(
        """
        SELECT COUNT(*) AS count
        FROM enrichment.concept_link_sample
        WHERE evaluation_id = %s
        """,
        (evaluation_id,),
    )

    if cur.fetchone()["count"] != 100:
        raise RuntimeError("표본 적재 수 불일치")

    cur.execute(
        """
        UPDATE enrichment.concept_link_evaluation
        SET frozen_at = now()
        WHERE evaluation_id = %s
          AND frozen_at IS NULL
        """,
        (evaluation_id,),
    )

    return evaluation_id


# ==================================================
# 05. GPT 평가용 파일 내보내기
# ==================================================

def export_sample(cur, evaluation_id):

    cur.execute(
        """
        SELECT
            blind_payload,
            audit_payload
        FROM enrichment.concept_link_sample
        WHERE evaluation_id = %s
        ORDER BY sample_key
        """,
        (evaluation_id,),
    )

    rows = cur.fetchall()

    if len(rows) != 100:
        raise RuntimeError("고정 표본 수 불일치")

    blind = [
        r["blind_payload"]
        for r in rows
    ]

    audit = [
        r["audit_payload"]
        for r in rows
    ]

    human = [
        r["blind_payload"]
        for r in rows
        if r["audit_payload"][
            "human_review_selected"
        ]
    ]

    assert len(human) == 20

    output = OUTPUT_ROOT / f"evaluation_{evaluation_id}"

    output.mkdir(
        parents=True,
        exist_ok=True,
    )

    files = {
        "blind_sample.json": blind,
        "sample_audit.json": audit,
        "human_review_sample.json": human,
        "rubric.json": RUBRIC,
    }

    for name, data in files.items():

        path = output / name

        path.write_text(
            json.dumps(
                data,
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    print("\n저장:", output)

    for name in files:
        print(" -", name)


# ==================================================
# 06. 실행
# ==================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--run-id",
        type=int,
        default=1,
    )

    parser.add_argument(
        "--policy-id",
        type=int,
        default=1,
    )

    parser.add_argument(
        "--run",
        action="store_true",
    )

    args = parser.parse_args()

    evaluation_key = (
        f"topic-concept-blind-v1"
        f"-run{args.run_id}"
        f"-policy{args.policy_id}"
        f"-seed{SEED}"
    )

    with connect() as conn:

        with conn.cursor() as cur:

            if args.run:
                cur.execute(
                    """
                    SELECT pg_advisory_xact_lock(3210808)
                    """
                )

            cur.execute(
                """
                SELECT
                    evaluation_id,
                    frozen_at
                FROM enrichment.concept_link_evaluation
                WHERE evaluation_key = %s
                """,
                (evaluation_key,),
            )

            existing = cur.fetchone()

            if existing:

                if existing["frozen_at"] is None:
                    raise RuntimeError(
                        "기존 평가 표본이 고정되지 않음"
                    )

                print("이미 고정된 평가 표본 존재")
                print("표본 재추출하지 않음")

                if args.run:
                    export_sample(
                        cur,
                        existing["evaluation_id"],
                    )

                return

            cur.execute(
                """
                SELECT candidate_count
                FROM enrichment.concept_link_run
                WHERE run_id = %s
                """,
                (args.run_id,),
            )

            run = cur.fetchone()

            if not run:
                raise RuntimeError("실행 이력 없음")

            cur.execute(
                """
                SELECT policy_stage
                FROM enrichment.concept_link_policy
                WHERE policy_id = %s
                """,
                (args.policy_id,),
            )

            policy = cur.fetchone()

            if (
                not policy
                or policy["policy_stage"]
                != "PREREGISTERED"
            ):
                raise RuntimeError(
                    "사전등록 정책 확인 실패"
                )

            candidates = load_candidates(
                cur,
                args.run_id,
            )

            if len(candidates) != run["candidate_count"]:
                raise RuntimeError(
                    "실행 이력과 후보 수 불일치"
                )

            selected, population = sample_candidates(
                candidates
            )

            sampled_counts = Counter(
                r["stratum"]
                for r in selected
            )

            print("\n=== 전체 평가 모집단 ===")

            for name, count in population.items():
                print(name, count)

            print("\n=== 표본 추출 결과 ===")

            for name, count in sampled_counts.items():
                print(name, count)

            print("\n전체 후보:", len(candidates))
            print("평가 표본:", len(selected))
            print("사람 평가 대상: 20")
            print("Sampling seed:", SEED)

            print("\n=== 블라인드 입력 예시 ===")

            for row in selected[:3]:

                print(json.dumps({
                    "sample_key": row["sample_key"],
                    "topic_name": row["topic_name"],
                    "context": row["context"],
                    "concept_label": row["concept_label"],
                }, ensure_ascii=False, indent=2))

            if not args.run:

                conn.rollback()

                print("\n[DRY RUN]")
                print("DB 변경 없음")
                print("API 호출 없음")

                return

            evaluation_id = save_evaluation(
                cur,
                args.run_id,
                args.policy_id,
                evaluation_key,
                selected,
                population,
            )

            conn.commit()

            print("\n=== 표본 고정 완료 ===")
            print("Evaluation ID:", evaluation_id)
            print("DB COMMIT 완료")

            export_sample(
                cur,
                evaluation_id,
            )

            print("API 호출 없음")
            print("LLM 평가 아직 미실행")


if __name__ == "__main__":
    main()