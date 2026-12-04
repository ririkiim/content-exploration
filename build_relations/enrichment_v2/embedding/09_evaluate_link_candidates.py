
import argparse
import json
import os
import re
from collections import Counter, defaultdict
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


ROOT = Path(__file__).resolve().parents[3]

EVALUATION_ID = 1

BASE = (
    ROOT
    / "data/enrichment/enrichment_v2"
    / "evaluations/evaluation_1"
)

VERDICTS = {
    "DIRECT",
    "INDIRECT",
    "IRRELEVANT",
    "UNCERTAIN",
}

POSITIVE = {"DIRECT", "INDIRECT"}

STRONG_GROUPS = [
    "STRONG_RANK_1_3",
    "STRONG_RANK_4_5",
    "STRONG_RANK_6_10",
]


def read_json(path):
    text = path.read_text(encoding="utf-8").strip()

    # GPT 등의 Markdown 코드 블록 제거
    text = re.sub(
        r"^```(?:json)?\s*",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"\s*```$", "", text)

    return json.loads(text)


def write_json(path, data):
    path.write_text(
        json.dumps(
            data,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def validate_reviews(path, expected_keys):
    rows = read_json(path)

    if not isinstance(rows, list):
        raise ValueError(f"{path.name}: 배열 형식 필요")

    result = {}

    for row in rows:
        key = row["sample_key"]
        verdict = row["verdict"]
        reason = row.get("reason", "").strip()

        if key in result:
            raise ValueError(
                f"{path.name}: 중복 표본 {key}"
            )

        if verdict not in VERDICTS:
            raise ValueError(
                f"{key}: 잘못된 verdict {verdict}"
            )

        if not reason:
            raise ValueError(f"{key}: reason 누락")

        result[key] = row

    actual_keys = set(result)

    if actual_keys != expected_keys:
        raise ValueError(
            f"{path.name}: 표본 불일치\n"
            f"누락: {expected_keys - actual_keys}\n"
            f"초과: {actual_keys - expected_keys}"
        )

    return result


def summarize(rows):
    counts = Counter(row["verdict"] for row in rows)
    n = len(rows)

    return {
        "n": n,
        "DIRECT": counts["DIRECT"],
        "INDIRECT": counts["INDIRECT"],
        "IRRELEVANT": counts["IRRELEVANT"],
        "UNCERTAIN": counts["UNCERTAIN"],
        "strict": counts["DIRECT"] / n if n else None,
        "relaxed": (
            (counts["DIRECT"] + counts["INDIRECT"]) / n
            if n else None
        ),
    }


def weighted_summary(groups, selected):
    population = 0
    direct = 0.0
    relaxed = 0.0

    for group in selected:
        row = groups[group]
        n = row["population"]

        population += n
        direct += n * row["strict"]
        relaxed += n * row["relaxed"]

    return {
        "population": population,
        "strict": direct / population,
        "relaxed": relaxed / population,
    }


def evaluate(reviews, samples):
    grouped = defaultdict(list)
    populations = {}

    for key, review in reviews.items():
        sample = samples[key]
        stratum = sample["stratum"]
        population = sample["stratum_population"]

        grouped[stratum].append(review)

        if (
            stratum in populations
            and populations[stratum] != population
        ):
            raise ValueError(
                f"모집단 불일치: {stratum}"
            )

        populations[stratum] = population

    groups = {}

    for stratum, rows in grouped.items():
        groups[stratum] = {
            **summarize(rows),
            "population": populations[stratum],
        }

    k_results = {}

    for k, count in [(3, 1), (5, 2), (10, 3)]:
        result = weighted_summary(
            groups,
            STRONG_GROUPS[:count],
        )

        result["passed"] = (
            result["strict"] >= 0.50
            and result["relaxed"] >= 0.80
        )

        k_results[str(k)] = result

    exact = weighted_summary(
        groups,
        [
            "EXACT_NORMALIZED_LOW",
            "EXACT_NORMALIZED_PASS",
        ],
    )

    errors = Counter(
        row.get("error_type") or "UNSPECIFIED"
        for row in reviews.values()
        if row["verdict"] == "IRRELEVANT"
    )

    return {
        "overall_sample": summarize(
            list(reviews.values())
        ),
        "strata": groups,
        "semantic_k": k_results,
        "exact_normalized_weighted": exact,
        "error_types": dict(errors),
    }


def cohen_kappa(a, b):
    if not a or len(a) != len(b):
        raise ValueError("평가자 표본 불일치")

    n = len(a)

    observed = sum(
        x == y for x, y in zip(a, b)
    ) / n

    ca = Counter(a)
    cb = Counter(b)

    expected = sum(
        (ca[label] / n) * (cb[label] / n)
        for label in set(a) | set(b)
    )

    kappa = (
        (observed - expected) / (1 - expected)
        if expected < 1 else None
    )

    return {
        "n": n,
        "observed_agreement": observed,
        "expected_agreement": expected,
        "kappa": kappa,
    }


def compare_reviewers(gpt, claude, samples):
    keys = sorted(samples)

    a = [gpt[k]["verdict"] for k in keys]
    b = [claude[k]["verdict"] for k in keys]

    binary_a = [v in POSITIVE for v in a]
    binary_b = [v in POSITIVE for v in b]

    disagreements = []
    binary_disagreements = []

    for key, x, y in zip(keys, a, b):
        if x == y:
            continue

        row = {
            **samples[key]["blind_payload"],
            "gpt": gpt[key],
            "claude": claude[key],
            "binary_disagreement": (
                (x in POSITIVE) != (y in POSITIVE)
            ),
        }

        disagreements.append(row)

        if row["binary_disagreement"]:
            binary_disagreements.append(row)

    confusion = Counter(zip(a, b))

    return {
        "four_class": cohen_kappa(a, b),
        "binary": cohen_kappa(binary_a, binary_b),
        "confusion_matrix": [
            {
                "gpt": x,
                "claude": y,
                "count": n,
            }
            for (x, y), n in sorted(confusion.items())
        ],
        "disagreement_count": len(disagreements),
        "binary_disagreement_count": len(
            binary_disagreements
        ),
    }, disagreements, binary_disagreements


def save_reviews(
    cur,
    samples,
    reviews,
    reviewer_id,
    model_name,
    prompt_version,
):
    inserted = 0
    existing = 0

    for key, row in reviews.items():
        sample_id = samples[key]["sample_id"]

        cur.execute(
            """
            INSERT INTO enrichment.concept_link_review (
                sample_id,
                reviewer_type,
                reviewer_id,
                model_name,
                prompt_version,
                verdict,
                reason,
                raw_response
            )
            VALUES (
                %s, 'LLM', %s, %s,
                %s, %s, %s, %s
            )
            ON CONFLICT (
                sample_id,
                reviewer_type,
                reviewer_id
            )
            DO NOTHING
            RETURNING review_id
            """,
            (
                sample_id,
                reviewer_id,
                model_name,
                prompt_version,
                row["verdict"],
                row["reason"],
                Jsonb(row),
            ),
        )

        if cur.fetchone():
            inserted += 1
            continue

        # 기존 평가 결과를 조용히 덮어쓰지 않음
        cur.execute(
            """
            SELECT
                model_name,
                prompt_version,
                verdict,
                reason,
                raw_response
            FROM enrichment.concept_link_review
            WHERE sample_id = %s
              AND reviewer_type = 'LLM'
              AND reviewer_id = %s
            """,
            (sample_id, reviewer_id),
        )

        old = cur.fetchone()

        if (
            old is None
            or old["model_name"] != model_name
            or old["prompt_version"] != prompt_version
            or old["verdict"] != row["verdict"]
            or old["reason"] != row["reason"]
            or old["raw_response"] != row
        ):
            raise ValueError(
                f"기존 판정과 충돌: {reviewer_id}/{key}"
            )

        existing += 1

    return {
        "inserted": inserted,
        "existing": existing,
    }


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument("--run", action="store_true")

    parser.add_argument("--gpt-model", required=True)
    parser.add_argument("--claude-model", required=True)

    parser.add_argument(
        "--gpt-prompt-version",
        required=True,
    )

    parser.add_argument(
        "--claude-prompt-version",
        required=True,
    )

    args = parser.parse_args()

    dsn = os.environ["ENRICHMENT_DB_DSN"]

    with psycopg.connect(
        dsn,
        row_factory=dict_row,
    ) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    evaluation_id,
                    frozen_at
                FROM enrichment.concept_link_evaluation
                WHERE evaluation_id = %s
                """,
                (EVALUATION_ID,),
            )

            evaluation = cur.fetchone()

            if not evaluation or not evaluation["frozen_at"]:
                raise ValueError("고정된 평가 표본 없음")

            cur.execute(
                """
                SELECT
                    sample_id,
                    sample_key,
                    stratum,
                    stratum_population,
                    blind_payload
                FROM enrichment.concept_link_sample
                WHERE evaluation_id = %s
                ORDER BY sample_key
                """,
                (EVALUATION_ID,),
            )

            rows = cur.fetchall()

            samples = {
                row["sample_key"]: row
                for row in rows
            }

            expected_keys = {
                f"S{i:03d}" for i in range(1, 101)
            }

            if len(rows) != 100 or set(samples) != expected_keys:
                raise ValueError("DB 표본 100개 불일치")

            gpt = validate_reviews(
                BASE / "gpt_review.json",
                expected_keys,
            )

            claude = validate_reviews(
                BASE / "claude_review.json",
                expected_keys,
            )

            agreement, disagreements, binary_diff = (
                compare_reviewers(
                    gpt,
                    claude,
                    samples,
                )
            )

            report = {
                "evaluation_id": EVALUATION_ID,
                "models": {
                    "gpt": args.gpt_model,
                    "claude": args.claude_model,
                },
                "gpt": evaluate(gpt, samples),
                "claude": evaluate(claude, samples),
                "agreement": agreement,
                "policy_finalized": False,
                "human_review_completed": False,
            }

            print(
                json.dumps(
                    report,
                    ensure_ascii=False,
                    indent=2,
                )
            )

            if not args.run:
                conn.rollback()

                print("\n=== DRY RUN 완료 ===")
                print("DB 변경 없음")
                return

            report["db_import"] = {
                "gpt": save_reviews(
                    cur,
                    samples,
                    gpt,
                    "GPT_BLIND_V1",
                    args.gpt_model,
                    args.gpt_prompt_version,
                ),
                "claude": save_reviews(
                    cur,
                    samples,
                    claude,
                    "CLAUDE_BLIND_V1",
                    args.claude_model,
                    args.claude_prompt_version,
                ),
            }

        conn.commit()

    write_json(
        BASE / "llm_evaluation_report.json",
        report,
    )

    write_json(
        BASE / "all_disagreements.json",
        disagreements,
    )

    write_json(
        BASE / "binary_disagreements.json",
        binary_diff,
    )

    # 사람 추가 판정 시 LLM 결과를 숨김
    write_json(
        BASE / "human_additional_blind.json",
        [
            samples[row["sample_key"]]["blind_payload"]
            for row in binary_diff
        ],
    )

    print("\n=== 평가 결과 적재 완료 ===")

    print(
        json.dumps(
            report["db_import"],
            ensure_ascii=False,
            indent=2,
        )
    )

    print(f"저장 위치: {BASE}")


if __name__ == "__main__":
    main()
