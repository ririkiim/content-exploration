
import json
import hashlib
import re
import tempfile
import argparse

from pathlib import Path
from collections import Counter
from itertools import combinations
from fractions import Fraction


ROOT = Path(__file__).resolve().parents[3]

SNAPSHOT_ID = "20261126T112015675981Z"

BASE = (
    ROOT
    / "data/enrichment/enrichment_v2"
    / "embeddings/topics"
    / SNAPSHOT_ID
    / "b04_topic_candidates_v1"
)

EVAL_DIR = BASE / "evaluation_1"
REVIEW_DIR = EVAL_DIR / "reviews"
OUTPUT_DIR = EVAL_DIR / "evaluation_results_v1"

VERDICTS = (
    "DIRECT",
    "INDIRECT",
    "IRRELEVANT",
    "UNCERTAIN",
)

POSITIVE = {"DIRECT", "INDIRECT"}

RISKS = (
    "NONE",
    "POSSIBLE_SAME_WORK_FAMILY",
    "POSSIBLE_SHARED_BOILERPLATE",
    "UNCERTAIN",
)

REVIEWERS = ("gpt", "claude")


# ==================================================
# 1. 파일 읽기 및 해시 검증
# ==================================================

def sha256_file(path):
    digest = hashlib.sha256()

    with path.open("rb") as f:
        for chunk in iter(
            lambda: f.read(1024 * 1024),
            b"",
        ):
            digest.update(chunk)

    return digest.hexdigest()


def read_json(path):
    text = path.read_text(
        encoding="utf-8-sig"
    ).strip()

    # Markdown 코드 블록으로 저장한 경우도 허용
    match = re.fullmatch(
        r"```(?:json)?\s*(.*?)\s*```",
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )

    if match:
        text = match.group(1)

    return json.loads(text)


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


def index_rows(rows, key="sample_id"):
    result = {}

    for row in rows:
        value = row[key]

        if value in result:
            raise RuntimeError(
                f"중복 ID 발견: {value}"
            )

        result[value] = row

    return result


def load_experiment():
    plan = read_json(
        EVAL_DIR / "evaluation_plan.json"
    )

    if plan["snapshot_id"] != SNAPSHOT_ID:
        raise RuntimeError("스냅샷 불일치")

    for name, expected in plan["output_sha256"].items():
        actual = sha256_file(EVAL_DIR / name)

        if actual != expected:
            raise RuntimeError(
                f"평가 원본 파일 해시 불일치: {name}"
            )

    candidate_file = BASE / "candidates.jsonl"

    if (
        sha256_file(candidate_file)
        != plan["source_candidate_sha256"]
    ):
        raise RuntimeError("원본 후보 해시 불일치")

    audit = index_rows(
        read_json(EVAL_DIR / "sample_audit.json")
    )

    expected_ids = {
        f"T{i:03d}"
        for i in range(
            1, plan["actual_sample_count"] + 1
        )
    }

    if set(audit) != expected_ids:
        raise RuntimeError("Audit 표본 ID 불일치")

    observed = Counter(
        row["group"]
        for row in audit.values()
    )

    for group, config in plan["groups"].items():
        if (
            observed[group]
            != config["actual_sample_count"]
        ):
            raise RuntimeError(
                f"그룹별 표본 수 불일치: {group}"
            )

    if sum(
        g["population_count"]
        for g in plan["groups"].values()
    ) != plan["population_count"]:
        raise RuntimeError("모집단 수 불일치")

    # 표본이 실제 원본 후보와 일치하는지 확인
    sample_pairs = {
        (
            x["candidate"]["topic_a"],
            x["candidate"]["topic_b"],
        ): x["candidate"]
        for x in audit.values()
    }

    if len(sample_pairs) != len(audit):
        raise RuntimeError("중복 토픽 쌍 발견")

    matched = set()
    total = 0

    with candidate_file.open(encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue

            row = json.loads(line)
            total += 1

            key = (
                row["topic_a"],
                row["topic_b"],
            )

            if key in sample_pairs:
                if row != sample_pairs[key]:
                    raise RuntimeError(
                        f"원본 후보와 Audit 불일치: {key}"
                    )

                if key in matched:
                    raise RuntimeError(
                        f"원본 내 표본 중복: {key}"
                    )

                matched.add(key)

    if total != plan["population_count"]:
        raise RuntimeError("원본 후보 수 불일치")

    if matched != set(sample_pairs):
        raise RuntimeError("원본 후보 누락")

    print("[PASS] 평가 계획 및 원본 파일 해시")
    print("[PASS] 모집단 및 표본 정합성")

    return plan, audit


# ==================================================
# 2. GPT / Claude 평가 파일 읽기
# ==================================================

def validate_review(row):
    if row["verdict"] not in VERDICTS:
        raise RuntimeError(
            f"잘못된 verdict: {row}"
        )

    if row["risk"] not in RISKS:
        raise RuntimeError(
            f"잘못된 risk: {row}"
        )

    if (
        not isinstance(row["reason"], str)
        or not row["reason"].strip()
    ):
        raise RuntimeError("평가 사유 누락")


def load_reviews(plan, audit):
    reviews = {
        reviewer: {}
        for reviewer in REVIEWERS
    }

    input_hashes = {}

    batches = sorted(
        name
        for name in plan["output_sha256"]
        if re.fullmatch(
            r"blind_batch_\d+\.json",
            name,
        )
    )

    all_blind_ids = set()

    for batch_name in batches:
        batch_no = batch_name.removeprefix(
            "blind_batch_"
        ).removesuffix(".json")

        blind = index_rows(
            read_json(EVAL_DIR / batch_name)
        )

        expected = set(blind)

        if all_blind_ids & expected:
            raise RuntimeError(
                "블라인드 배치 간 중복"
            )

        all_blind_ids.update(expected)

        # 블라인드 데이터와 Audit 원본 비교
        for sid, item in blind.items():
            candidate = audit[sid]["candidate"]

            expected_payload = {
                "sample_id": sid
            }

            for side in ("a", "b"):
                expected_payload[side] = {
                    "title": candidate[f"title_{side}"],
                    "release_year": candidate[
                        f"release_year_{side}"
                    ],
                    "content_type": candidate[
                        f"content_type_{side}"
                    ],
                    "topic": candidate[
                        f"topic_name_{side}"
                    ],
                    "context": candidate[
                        f"context_{side}"
                    ],
                }

            if item != expected_payload:
                raise RuntimeError(
                    f"블라인드 데이터 불일치: {sid}"
                )

        for reviewer in REVIEWERS:
            path = (
                REVIEW_DIR
                / f"{reviewer}_batch_{batch_no}.json"
            )

            rows = index_rows(read_json(path))

            missing = expected - set(rows)
            unexpected = set(rows) - expected

            if missing or unexpected:
                raise RuntimeError(
                    f"{path.name}: "
                    f"누락={sorted(missing)}, "
                    f"초과={sorted(unexpected)}"
                )

            for row in rows.values():
                validate_review(row)

            if set(rows) & set(reviews[reviewer]):
                raise RuntimeError(
                    f"{reviewer} 중복 평가"
                )

            reviews[reviewer].update(rows)

            input_hashes[path.name] = sha256_file(path)

            print(
                f"[PASS] {path.name}: "
                f"{len(rows)}개"
            )

    if all_blind_ids != set(audit):
        raise RuntimeError("블라인드 표본 전체 불일치")

    for reviewer in REVIEWERS:
        if set(reviews[reviewer]) != set(audit):
            raise RuntimeError(
                f"{reviewer} 평가 누락"
            )

    return reviews, input_hashes


# ==================================================
# 3. 평가 결과 결합
# ==================================================

def combine(audit, reviews):
    combined = []

    for sid in sorted(audit):
        item = audit[sid]

        gpt = reviews["gpt"][sid]
        claude = reviews["claude"][sid]

        gpt_positive = gpt["verdict"] in POSITIVE
        claude_positive = claude["verdict"] in POSITIVE

        if gpt_positive and claude_positive:
            consensus = "BOTH_POSITIVE"

        elif (
            gpt["verdict"] == "IRRELEVANT"
            and claude["verdict"] == "IRRELEVANT"
        ):
            consensus = "BOTH_NEGATIVE"

        elif gpt_positive != claude_positive:
            consensus = "DISAGREEMENT"

        else:
            consensus = "UNRESOLVED"

        combined.append({
            **item,
            "gpt": gpt,
            "claude": claude,
            "consensus": consensus,
            "binary_agreement": (
                gpt_positive == claude_positive
            ),
            "verdict_agreement": (
                gpt["verdict"] == claude["verdict"]
            ),
            "risk_agreement": (
                gpt["risk"] == claude["risk"]
            ),
        })

    return combined


# ==================================================
# 4. 관련성 비율 계산
# ==================================================

def metrics(rows, reviewer):
    counts = Counter(
        row[reviewer]["verdict"]
        for row in rows
    )

    n = len(rows)

    direct = counts["DIRECT"]

    relaxed = (
        counts["DIRECT"]
        + counts["INDIRECT"]
    )

    return {
        "sample_count": n,
        "counts": {
            label: counts[label]
            for label in VERDICTS
        },
        "strict_rate": direct / n if n else None,
        "relaxed_rate": relaxed / n if n else None,
    }


def group_metrics(rows, plan):
    result = {}

    for group, config in plan["groups"].items():
        subset = [
            row for row in rows
            if row["group"] == group
        ]

        result[group] = {
            "population_count": (
                config["population_count"]
            ),
            "sample_count": len(subset),
            "gpt": metrics(subset, "gpt"),
            "claude": metrics(subset, "claude"),
            "consensus": dict(Counter(
                row["consensus"]
                for row in subset
            )),
        }

    return result


def weighted_metrics(groups, reviewer):
    total_population = sum(
        row["population_count"]
        for row in groups.values()
    )

    estimated_counts = {
        label: Fraction(0)
        for label in VERDICTS
    }

    for group in groups.values():
        n = group["sample_count"]
        population = group["population_count"]

        if population == 0:
            continue

        if n == 0:
            raise RuntimeError(
                "표본이 없는 모집단 존재"
            )

        counts = group[reviewer]["counts"]

        for label in VERDICTS:
            estimated_counts[label] += Fraction(
                counts[label] * population,
                n,
            )

    strict = estimated_counts["DIRECT"]

    relaxed = (
        estimated_counts["DIRECT"]
        + estimated_counts["INDIRECT"]
    )

    return {
        "population_count": total_population,
        "estimated_counts": {
            label: float(value)
            for label, value in estimated_counts.items()
        },
        "strict_rate": (
            float(strict / total_population)
        ),
        "relaxed_rate": (
            float(relaxed / total_population)
        ),
        "interpretation": (
            "STRATIFIED_MODEL_LABEL_ESTIMATE"
        ),
    }


# ==================================================
# 5. 평가자 일치도
# ==================================================

def cohen_kappa(a, b, labels):
    if len(a) != len(b) or not a:
        raise RuntimeError("Kappa 입력 오류")

    n = len(a)

    observed = sum(
        x == y
        for x, y in zip(a, b)
    ) / n

    ca = Counter(a)
    cb = Counter(b)

    expected = sum(
        (ca[label] / n) * (cb[label] / n)
        for label in labels
    )

    kappa = (
        (observed - expected) / (1 - expected)
        if expected < 1
        else None
    )

    return {
        "agreement_rate": observed,
        "expected_agreement": expected,
        "cohen_kappa": kappa,
    }


def agreement_metrics(rows):
    gpt = [
        row["gpt"]["verdict"]
        for row in rows
    ]

    claude = [
        row["claude"]["verdict"]
        for row in rows
    ]

    cross = Counter(zip(gpt, claude))

    binary_gpt = [
        int(x in POSITIVE)
        for x in gpt
    ]

    binary_claude = [
        int(x in POSITIVE)
        for x in claude
    ]

    return {
        "sample_count": len(rows),

        "binary": cohen_kappa(
            binary_gpt,
            binary_claude,
            (0, 1),
        ),

        "four_class": cohen_kappa(
            gpt,
            claude,
            VERDICTS,
        ),

        "risk": cohen_kappa(
            [r["gpt"]["risk"] for r in rows],
            [r["claude"]["risk"] for r in rows],
            RISKS,
        ),

        "verdict_cross_table": {
            a: {
                b: cross[(a, b)]
                for b in VERDICTS
            }
            for a in VERDICTS
        },

        "consensus_counts": dict(Counter(
            row["consensus"]
            for row in rows
        )),

        "gpt_positive_claude_nonpositive": sum(
            a == 1 and b == 0
            for a, b in zip(
                binary_gpt, binary_claude
            )
        ),

        "claude_positive_gpt_nonpositive": sum(
            a == 0 and b == 1
            for a, b in zip(
                binary_gpt, binary_claude
            )
        ),
    }


# ==================================================
# 6. 사전등록한 v1 정책 검증
# ==================================================

def evaluate_policy(groups, plan):
    config = plan["policy_selection"]

    min_strict = Fraction(str(
        config["minimum_direct_rate"]
    ))

    min_relaxed = Fraction(str(
        config["minimum_relaxed_positive_rate"]
    ))

    if not config["require_both_reviewers"]:
        raise RuntimeError(
            "기존 평가 정책과 불일치"
        )

    eligible = [
        group for group in plan["group_precedence"]
        if group != "G0_DUPLICATE_RISK"
        and groups[group]["population_count"] > 0
    ]

    def check_union(names):
        population = sum(
            groups[name]["population_count"]
            for name in names
        )

        result = {
            "groups": list(names),
            "population_count": population,
        }

        passes = []

        for reviewer in REVIEWERS:
            estimated_direct = Fraction(0)
            estimated_positive = Fraction(0)

            for name in names:
                group = groups[name]
                n = group["sample_count"]
                size = group["population_count"]

                if not n:
                    raise RuntimeError(
                        f"표본 없음: {name}"
                    )

                counts = group[reviewer]["counts"]

                estimated_direct += Fraction(
                    counts["DIRECT"] * size,
                    n,
                )

                estimated_positive += Fraction(
                    (
                        counts["DIRECT"]
                        + counts["INDIRECT"]
                    ) * size,
                    n,
                )

            strict = estimated_direct / population
            relaxed = estimated_positive / population

            passed = (
                strict >= min_strict
                and relaxed >= min_relaxed
            )

            result[reviewer] = {
                "strict_rate": float(strict),
                "relaxed_rate": float(relaxed),
                "passed": passed,
            }

            passes.append(passed)

        result["passed"] = all(passes)

        return result

    individual = [
        check_union((name,))
        for name in eligible
    ]

    # 사전등록 범위 내의 그룹 합집합도 확인
    all_unions = []

    for k in range(1, len(eligible) + 1):
        for names in combinations(eligible, k):
            all_unions.append(
                check_union(names)
            )

    passing = [
        row for row in all_unions
        if row["passed"]
    ]

    passing.sort(
        key=lambda row: (
            -row["population_count"],
            row["groups"],
        )
    )

    return {
        "criteria": config,
        "individual_groups": individual,

        "tested_union_count": len(all_unions),
        "passing_unions": passing,

        "duplicate_risk_action": "HOLD",

        "decision_preview": (
            {
                "accepted": 0,
                "held": plan["population_count"],
                "rejected": 0,
            }
            if not passing
            else None
        ),

        "policy_registered": False,
        "policy_finalized": False,

        "selection_status": (
            "ALL_HELD_RECOMMENDED"
            if not passing
            else "POLICY_REVIEW_REQUIRED"
        ),

        "human_review_completed": False,
    }


# ==================================================
# 7. Cross-Encoder 진단 데이터 준비
# ==================================================

def build_diagnostic_data(rows):
    eligible = []
    excluded = []

    for row in rows:
        reasons = []

        if row["group"] == "G0_DUPLICATE_RISK":
            reasons.append("G0_DUPLICATE_RISK")

        for reviewer in REVIEWERS:
            if row[reviewer]["risk"] != "NONE":
                reasons.append(
                    f"{reviewer.upper()}_RISK"
                )

        if reasons:
            excluded.append({
                **row,
                "diagnostic_exclusion_reasons": reasons,
            })

            continue

        label = {
            "BOTH_POSITIVE": 1,
            "BOTH_NEGATIVE": 0,
        }.get(row["consensus"])

        candidate = row["candidate"]

        eligible.append({
            "sample_id": row["sample_id"],
            "group": row["group"],

            "topic_a": candidate["topic_a"],
            "topic_b": candidate["topic_b"],

            "content_a": candidate["content_a"],
            "content_b": candidate["content_b"],

            "title_a": candidate["title_a"],
            "title_b": candidate["title_b"],

            "topic_name_a": candidate["topic_name_a"],
            "topic_name_b": candidate["topic_name_b"],

            "context_a": candidate["context_a"],
            "context_b": candidate["context_b"],

            "name_similarity": candidate[
                "name_similarity"
            ],

            "name_context_similarity": candidate[
                "name_context_similarity"
            ],

            "shared_anchor_count": candidate[
                "shared_anchor_count"
            ],

            "shared_b03_concept_count": candidate[
                "shared_b03_concept_count"
            ],

            "consensus": row["consensus"],
            "diagnostic_label": label,

            "gpt_verdict": row["gpt"]["verdict"],
            "claude_verdict": row["claude"]["verdict"],

            "population_weight": row[
                "population_weight"
            ],

            "label_source": "LLM_CONSENSUS_V1",
            "human_verified": False,
        })

    summary = {
        "eligible_count": len(eligible),
        "excluded_count": len(excluded),

        "consensus_positive": sum(
            r["diagnostic_label"] == 1
            for r in eligible
        ),

        "consensus_negative": sum(
            r["diagnostic_label"] == 0
            for r in eligible
        ),

        "unlabeled_or_disagreement": sum(
            r["diagnostic_label"] is None
            for r in eligible
        ),

        "purpose": "EXPLORATORY_RERANKER_DIAGNOSTIC",
        "independent_test_set": False,
        "human_review_completed": False,
    }

    return eligible, excluded, summary


# ==================================================
# 8. 결과 출력
# ==================================================

def pct(value):
    if value is None:
        return "N/A"

    return f"{100 * value:.2f}%"


def print_results(report):
    print("\n=== 전체 평가 결과 ===")

    for reviewer in REVIEWERS:
        stats = report["overall"][reviewer]

        print(f"\n[{reviewer.upper()}]")
        print(stats["counts"])

        print(
            "DIRECT:",
            pct(stats["strict_rate"]),
        )

        print(
            "DIRECT + INDIRECT:",
            pct(stats["relaxed_rate"]),
        )

    print("\n=== 그룹별 평가 ===")

    for group, row in report["groups"].items():
        print(
            f"{group:30s} | "
            f"N={row['population_count']:6,} | "
            f"n={row['sample_count']:2}"
        )

        for reviewer in REVIEWERS:
            stats = row[reviewer]

            print(
                f"  {reviewer.upper():7s} | "
                f"DIRECT={pct(stats['strict_rate']):>7s} | "
                f"POSITIVE={pct(stats['relaxed_rate']):>7s}"
            )

    print("\n=== 모집단 가중치 반영 ===")

    for reviewer in REVIEWERS:
        stats = report["weighted"][reviewer]

        print(
            f"{reviewer.upper():7s} | "
            f"DIRECT={pct(stats['strict_rate'])} | "
            f"POSITIVE={pct(stats['relaxed_rate'])}"
        )

    print("\n=== 평가자 일치도 ===")

    for key in ("binary", "four_class", "risk"):
        stats = report["agreement"][key]

        kappa = stats["cohen_kappa"]

        print(
            f"{key:12s} | "
            f"일치율={pct(stats['agreement_rate'])} | "
            f"Kappa="
            f"{kappa:.6f}"
            if kappa is not None
            else f"{key}: Kappa N/A"
        )

    print(
        "Consensus:",
        report["agreement"]["consensus_counts"],
    )

    print("\n=== v1 정책 검증 ===")

    policy = report["policy"]

    print(
        "검사한 그룹 합집합:",
        policy["tested_union_count"],
    )

    print(
        "통과한 그룹 합집합:",
        len(policy["passing_unions"]),
    )

    print(
        "정책 적용 예상:",
        policy["decision_preview"],
    )

    print("\n=== Cross-Encoder 진단 데이터 ===")

    print(json.dumps(
        report["diagnostic_summary"],
        ensure_ascii=False,
        indent=2,
    ))


# ==================================================
# 9. Main
# ==================================================

def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--confirm-reviewer-mapping",
        action="store_true",
        help="실제 GPT/Claude 파일 구분 확인",
    )

    args = parser.parse_args()

    if not args.confirm_reviewer_mapping:
        raise RuntimeError(
            "원래 평가 채팅에서 GPT/Claude 구분을 "
            "확인한 후 옵션을 추가하세요."
        )

    if OUTPUT_DIR.exists():
        raise FileExistsError(
            f"기존 평가 결과 보존: {OUTPUT_DIR}"
        )

    plan, audit = load_experiment()

    reviews, review_hashes = load_reviews(
        plan, audit
    )

    rows = combine(audit, reviews)

    groups = group_metrics(rows, plan)

    policy = evaluate_policy(groups, plan)

    diagnostic, excluded, diagnostic_summary = (
        build_diagnostic_data(rows)
    )

    risk_rows = [
        row for row in rows
        if any(
            row[reviewer]["risk"] != "NONE"
            for reviewer in REVIEWERS
        )
    ]

    report = {
        "evaluation_key": plan["evaluation_key"],
        "snapshot_id": SNAPSHOT_ID,

        "population_count": plan["population_count"],
        "sample_count": len(rows),

        "review_count": sum(
            len(reviews[r])
            for r in REVIEWERS
        ),

        "reviewer_mapping": (
            "OPERATOR_CONFIRMED"
        ),

        "model_versions": {
            "gpt": "UNSPECIFIED",
            "claude": "UNSPECIFIED",
        },

        "evaluation_plan_sha256": sha256_file(
            EVAL_DIR / "evaluation_plan.json"
        ),

        "source_candidate_sha256": (
            plan["source_candidate_sha256"]
        ),

        "review_file_sha256": review_hashes,

        "overall": {
            r: metrics(rows, r)
            for r in REVIEWERS
        },

        "groups": groups,

        "weighted": {
            r: weighted_metrics(groups, r)
            for r in REVIEWERS
        },

        "agreement": agreement_metrics(rows),

        "risk_analysis": {
            "risk_flagged_count": len(risk_rows),

            "risk_inside_g0": sum(
                r["group"] == "G0_DUPLICATE_RISK"
                for r in risk_rows
            ),

            "risk_outside_g0": sum(
                r["group"] != "G0_DUPLICATE_RISK"
                for r in risk_rows
            ),

            "identity_verified": False,
        },

        "policy": policy,

        "diagnostic_summary": diagnostic_summary,

        "human_review_completed": False,
        "policy_finalized": False,
        "db_changed": False,
        "llm_api_called": False,
    }

    temp_dir = Path(tempfile.mkdtemp(
        prefix=".evaluation_results_v1_",
        dir=EVAL_DIR,
    ))

    outputs = {
        "combined_reviews.json": rows,

        "binary_disagreements.json": [
            r for r in rows
            if not r["binary_agreement"]
        ],

        "cross_encoder_diagnostic.json": diagnostic,

        "duplicate_risk_samples.json": excluded,
    }

    output_hashes = {}

    for name, data in outputs.items():
        path = temp_dir / name

        write_json(path, data)

        output_hashes[name] = sha256_file(path)

    report["output_sha256"] = output_hashes

    write_json(
        temp_dir / "evaluation_report.json",
        report,
    )

    temp_dir.rename(OUTPUT_DIR)

    print_results(report)

    print("\n=== 공식 평가 결과 저장 완료 ===")

    for path in sorted(OUTPUT_DIR.iterdir()):
        print(path)

    print("\nDB 변경 없음")
    print("LLM API 호출 없음")
    print("정책 등록 없음")


if __name__ == "__main__":
    main()
