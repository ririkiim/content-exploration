#!/usr/bin/env python3

"""저비용 LLM 개념 관계 검증 성능 평가."""

import json
import hashlib

from pathlib import Path
from collections import Counter
from datetime import datetime, timezone


ROOT = Path(__file__).resolve().parents[2]

BASE = (
    ROOT
    / "build_relations/serving/results"
    / "relation_review_v1"
)

RUN = BASE / "llm_calibration_somsom_v1"

OUT = RUN / "evaluation"

LABELS = [
    "DIRECT",
    "INDIRECT",
    "IRRELEVANT",
    "UNCERTAIN",
]

VALID = {"DIRECT", "INDIRECT"}

POLICIES = {
    "A_IRRELEVANT_ONLY": {"IRRELEVANT"},
    "B_INCLUDE_UNCERTAIN": {
        "IRRELEVANT",
        "UNCERTAIN",
    },
}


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


def save_json(path, data):
    path.write_text(
        json.dumps(
            data,
            ensure_ascii=False,
            indent=2,
        ) + "\n",
        encoding="utf-8",
    )


def save_jsonl(path, rows):
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(
                json.dumps(
                    row,
                    ensure_ascii=False,
                ) + "\n"
            )


def sha256(path):
    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


def index_by_id(rows):
    result = {}

    for row in rows:
        rid = row["review_id"]

        if rid in result:
            raise ValueError(f"중복 ID: {rid}")

        result[rid] = row

    return result


def ratio(n, d):
    return n / d if d else None


def pct(n, d):
    return f"{n / d * 100:.2f}%" if d else "N/A"


# ==================================================
# 1. 평가 자료 로딩 및 검증
# ==================================================

def load_data():

    plan = read_json(RUN / "plan.json")

    gold = index_by_id(
        read_jsonl(
            BASE / "merged_judgments.jsonl"
        )
    )

    rules = index_by_id(
        read_jsonl(
            BASE / "relation_rule_analysis.jsonl"
        )
    )

    luna_rows = []
    usage = []

    for i in range(1, 6):

        stem = f"batch_{i:02d}"

        blind_path = (
            BASE / "blind"
            / f"blind_{stem}.json"
        )

        judgment_path = (
            RUN / "judgments"
            / f"{stem}.json"
        )

        usage_path = (
            RUN / "usage"
            / f"{stem}.json"
        )

        blind = read_json(blind_path)
        judged = read_json(judgment_path)
        report = read_json(usage_path)

        if (
            sha256(blind_path)
            != plan["batch_sha256"][blind_path.name]
        ):
            raise ValueError("입력 해시 불일치")

        if (
            report["input_sha256"]
            != sha256(blind_path)
        ):
            raise ValueError("실행 입력 불일치")

        if (
            report["prompt_sha256"]
            != plan["prompt_sha256"]
        ):
            raise ValueError("프롬프트 불일치")

        if not report["output_validated"]:
            raise ValueError("미검증 응답")

        if [
            r["review_id"] for r in blind
        ] != [
            r["review_id"] for r in judged
        ]:
            raise ValueError("블라인드 ID 불일치")

        for item in judged:
            if item["label"] not in LABELS:
                raise ValueError("잘못된 판정")

        luna_rows.extend(judged)
        usage.append(report)

    luna = index_by_id(luna_rows)

    if not (
        set(gold) == set(luna) == set(rules)
    ):
        raise ValueError("평가 대상 ID 불일치")

    assert len(gold) == 220

    merged = []

    for rid in sorted(gold):

        g = gold[rid]

        rule = rules[rid]

        if not rule.get("rule_id"):
            raise ValueError(
                f"rule_id 확인 필요: {rid}"
            )

        merged.append({

            "review_id": rid,

            "relations": g["relations"],

            "concept_a": g["concept_a"],

            "concept_b": g["concept_b"],

            "rule_id": rule["rule_id"],

            "decision": g["decision"],

            "gpt": g["gpt"],

            "claude": g["claude"],

            "luna": luna[rid],

            "sources": g.get("sources", []),

        })

    return merged, usage, plan


# ==================================================
# 2. 모델 간 일치율 및 Cohen's Kappa
# ==================================================

def collapse(label):
    if label in VALID:
        return "VALID"
    return label


def agreement(rows, model_a, model_b, collapsed):

    a = [
        r[model_a]["label"]
        for r in rows
    ]

    b = [
        r[model_b]["label"]
        for r in rows
    ]

    if collapsed:
        a = [collapse(x) for x in a]
        b = [collapse(x) for x in b]

    n = len(a)

    counts_a = Counter(a)
    counts_b = Counter(b)

    labels = sorted(
        set(a) | set(b)
    )

    matrix = {
        x: {y: 0 for y in labels}
        for x in labels
    }

    for x, y in zip(a, b):
        matrix[x][y] += 1

    observed = sum(
        x == y
        for x, y in zip(a, b)
    ) / n

    expected = sum(
        counts_a[label]
        * counts_b[label]
        / (n * n)
        for label in labels
    )

    kappa = (
        (observed - expected)
        / (1 - expected)
        if expected < 1
        else None
    )

    return {
        "model_a": model_a,
        "model_b": model_b,
        "collapsed": collapsed,
        "n": n,
        "agreement_count": sum(
            x == y
            for x, y in zip(a, b)
        ),
        "agreement_rate": observed,
        "kappa": kappa,
        "matrix": matrix,
    }


# ==================================================
# 3. 기존 합의 결과 기준 검증
# ==================================================

def evaluate(rows, targets):

    keep = [
        r for r in rows
        if r["decision"] == "KEEP"
    ]

    block = [
        r for r in rows
        if r["decision"] == "BLOCK_CANDIDATE"
    ]

    other = [
        r for r in rows
        if r["decision"] not in {
            "KEEP", "BLOCK_CANDIDATE"
        }
    ]

    def flagged(row):
        return row["luna"]["label"] in targets

    tp = sum(flagged(r) for r in block)
    fp = sum(flagged(r) for r in keep)

    fn = len(block) - tp
    tn = len(keep) - fp

    other_flagged = sum(
        flagged(r) for r in other
    )

    return {

        "total": len(rows),

        "keep": len(keep),
        "block": len(block),
        "other": len(other),

        "flagged": tp + fp + other_flagged,

        "flagged_rate": ratio(
            tp + fp + other_flagged,
            len(rows),
        ),

        "true_positive": tp,
        "false_positive": fp,

        "false_negative": fn,
        "true_negative": tn,

        "other_flagged": other_flagged,

        "error_detection_rate": ratio(
            tp, len(block)
        ),

        "normal_flag_rate": ratio(
            fp, len(keep)
        ),

        "normal_preservation_rate": ratio(
            tn, len(keep)
        ),

        "precision_consensus_only": ratio(
            tp, tp + fp
        ),

        "f1_consensus_only": ratio(
            2 * tp,
            2 * tp + fp + fn,
        ),

    }


def print_metrics(name, result):

    r = result

    print(f"\n--- {name} ---")

    print(
        "대상:",
        r["total"],
        "| KEEP:", r["keep"],
        "| BLOCK:", r["block"],
        "| 기타:", r["other"],
    )

    print(
        "오류 탐지:",
        f'{r["true_positive"]}/{r["block"]}',
        pct(r["true_positive"], r["block"]),
    )

    print(
        "정상 오탐:",
        f'{r["false_positive"]}/{r["keep"]}',
        pct(r["false_positive"], r["keep"]),
    )

    print(
        "정상 보존:",
        f'{r["true_negative"]}/{r["keep"]}',
        pct(r["true_negative"], r["keep"]),
    )

    print(
        "추가 검토:",
        f'{r["flagged"]}/{r["total"]}',
        pct(r["flagged"], r["total"]),
    )

    print(
        "합의 표본 기준 정밀도:",
        pct(
            r["true_positive"],
            r["true_positive"]
            + r["false_positive"],
        ),
    )


# ==================================================
# 4. 주요 사례 출력
# ==================================================

def print_cases(title, rows):

    print(f"\n=== {title}: {len(rows)}개 ===")

    for r in rows:

        print(
            r["review_id"],
            "|", r["rule_id"],
            "|", " / ".join(r["relations"]),
        )

        print(
            "  기존:", r["decision"],
            "| GPT:", r["gpt"]["label"],
            "| Claude:", r["claude"]["label"],
        )

        print(
            "  Luna:", r["luna"]["label"],
            "|", r["luna"]["risk_type"],
        )

        print(
            "  이유:", r["luna"]["reason"]
        )


# ==================================================
# 5. 실행
# ==================================================

def main():

    rows, usage, plan = load_data()

    OUT.mkdir(
        parents=True,
        exist_ok=True,
    )

    print("=== 입력 검증 완료 ===")
    print("평가 대상:", len(rows))

    print(
        "기존 합의:",
        dict(Counter(
            r["decision"] for r in rows
        )),
    )

    print(
        "Luna 판정:",
        dict(Counter(
            r["luna"]["label"]
            for r in rows
        )),
    )

    print(
        "실제 응답 모델:",
        dict(Counter(
            u["response_model"]
            for u in usage
        )),
    )

    # ------------------------------------------
    # 전체 및 R3 평가
    # ------------------------------------------

    r3 = [
        r for r in rows
        if r["rule_id"] == "R3"
        or r["rule_id"].startswith("R3-")
    ]

    if len(r3) != 115:
        raise ValueError(
            f"R3 표본 확인 필요: {len(r3)}"
        )

    assert Counter(
        r["decision"] for r in r3
    )["KEEP"] == 85

    assert Counter(
        r["decision"] for r in r3
    )["BLOCK_CANDIDATE"] == 19

    groups = {
        "ALL": rows,
        "R3": r3,
    }

    metrics = {}

    for group_name, subset in groups.items():

        metrics[group_name] = {}

        for name, targets in POLICIES.items():

            result = evaluate(
                subset, targets
            )

            metrics[group_name][name] = result

            print_metrics(
                f"{group_name} | {name}",
                result,
            )

    # ------------------------------------------
    # 세부 규칙별 성능
    # ------------------------------------------

    print("\n=== 규칙별 성능 ===")

    rule_metrics = {}

    for rule in sorted({
        r["rule_id"] for r in rows
    }):

        subset = [
            r for r in rows
            if r["rule_id"] == rule
        ]

        result = evaluate(
            subset,
            POLICIES["A_IRRELEVANT_ONLY"],
        )

        rule_metrics[rule] = result

        print(
            rule,
            "| n:", len(subset),
            "| 오류 탐지:",
            f'{result["true_positive"]}/{result["block"]}',
            "| 정상 오탐:",
            f'{result["false_positive"]}/{result["keep"]}',
        )

    # ------------------------------------------
    # 모델 간 합의도
    # ------------------------------------------

    print("\n=== 모델 간 합의도 ===")

    agreements = []

    for a, b in [
        ("gpt", "claude"),
        ("gpt", "luna"),
        ("claude", "luna"),
    ]:

        for collapsed in [False, True]:

            result = agreement(
                rows,
                a,
                b,
                collapsed,
            )

            agreements.append(result)

            mode = (
                "3-class"
                if collapsed
                else "4-class"
            )

            kappa = result["kappa"]

            print(
                a, "vs", b,
                "|", mode,
                "| 일치:",
                f'{result["agreement_rate"]:.2%}',
                "| kappa:",
                f"{kappa:.4f}"
                if kappa is not None
                else "N/A",
            )

    # ------------------------------------------
    # 오탐 / 미탐 사례
    # ------------------------------------------

    false_positive = [
        r for r in rows
        if r["decision"] == "KEEP"
        and r["luna"]["label"] == "IRRELEVANT"
    ]

    false_negative = [
        r for r in rows
        if r["decision"] == "BLOCK_CANDIDATE"
        and r["luna"]["label"] != "IRRELEVANT"
    ]

    true_positive = [
        r for r in rows
        if r["decision"] == "BLOCK_CANDIDATE"
        and r["luna"]["label"] == "IRRELEVANT"
    ]

    unsettled = [
        r for r in rows
        if r["decision"] not in {
            "KEEP", "BLOCK_CANDIDATE"
        }
    ]

    print_cases(
        "기존 오류 정상 탐지",
        true_positive,
    )

    print_cases(
        "기존 정상 관계 오탐",
        false_positive,
    )

    print_cases(
        "기존 오류 미탐",
        false_negative,
    )

    print_cases(
        "기존 미확정 관계",
        unsettled,
    )

    # ------------------------------------------
    # 사전 성공 기준
    # ------------------------------------------

    print("\n=== R3 사전 성공 기준 ===")

    criteria = {}

    for name, result in metrics["R3"].items():

        passed = (
            result["false_positive"] <= 4
            and result["true_positive"] >= 10
        )

        criteria[name] = {

            "max_false_positive": 4,

            "min_true_positive": 10,

            "observed_false_positive":
                result["false_positive"],

            "observed_true_positive":
                result["true_positive"],

            "passed": passed,

        }

        print(
            name,
            "| 정상 오탐:",
            result["false_positive"],
            "/ 최대 4",
            "| 오류 탐지:",
            result["true_positive"],
            "/ 최소 10",
            "|",
            "PASS" if passed else "FAIL",
        )

    # ------------------------------------------
    # 사용량 및 결과 저장
    # ------------------------------------------

    summary = {

        "evaluated_at": datetime.now(
            timezone.utc
        ).isoformat(),

        "model": plan["model"],

        "reference_type":
            "GPT_CLAUDE_CONSENSUS_PROXY",

        "sample_representative": False,

        "metrics": metrics,

        "rule_metrics": rule_metrics,

        "agreements": agreements,

        "criteria": criteria,

        "usage": {

            "input_tokens": sum(
                u["input_tokens"]
                for u in usage
            ),

            "output_tokens": sum(
                u["output_tokens"]
                for u in usage
            ),

            "estimated_cost_usd": sum(
                u["estimated_cost_usd"]
                for u in usage
            ),

            "elapsed_seconds": sum(
                u["elapsed_seconds"]
                for u in usage
            ),

        },

        "api_called": False,

        "db_changed": False,

    }

    save_json(
        OUT / "evaluation_report.json",
        summary,
    )

    save_jsonl(
        OUT / "merged_evaluation.jsonl",
        rows,
    )

    save_jsonl(
        OUT / "false_positives.jsonl",
        false_positive,
    )

    save_jsonl(
        OUT / "false_negatives.jsonl",
        false_negative,
    )

    save_jsonl(
        OUT / "true_positives.jsonl",
        true_positive,
    )

    save_jsonl(
        OUT / "unsettled.jsonl",
        unsettled,
    )

    print("\n=== 저장 완료 ===")
    print(OUT)

    print("API 호출 없음")
    print("DB 변경 없음")


if __name__ == "__main__":
    main()