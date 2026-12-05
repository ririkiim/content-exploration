import json
from pathlib import Path
from collections import Counter


ROOT = Path(__file__).resolve().parents[4]

BASE = (
    ROOT
    / "build_relations/serving/integration/results"
    / "topic_relation_quality_v1"
)

LABELS = (
    "DIRECT",
    "INDIRECT",
    "IRRELEVANT",
    "UNCERTAIN",
)

RISKS = {
    "NONE",
    "FALSE_MATCH",
    "POLYSEMY",
    "ENTITY_CONFUSION",
    "BROAD_RELATION",
    "RELATION_MISMATCH",
    "OTHER",
}

POSITIVE = {"DIRECT", "INDIRECT"}

BANDS = (
    "CE_0_PLUS",
    "CE_MINUS_1",
    "CE_MINUS_2",
    "CE_MINUS_3",
)

CONSENSUS_LABELS = (
    "KEEP",
    "BLOCK",
    "DISAGREE",
    "HOLD",
)


# ============================================================
# 1. 평가 데이터 로드
# ============================================================

def read_json(path):

    return json.loads(
        path.read_text(encoding="utf-8")
    )


def load_manifest():

    rows = [
        json.loads(line)
        for line in (
            BASE / "sample_manifest.jsonl"
        ).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    if len(rows) != 80:
        raise ValueError("표본 수 불일치")

    if len({r["review_id"] for r in rows}) != 80:
        raise ValueError("표본 ID 중복")

    bands = Counter(
        r["evaluation_band"] for r in rows
    )

    if bands != Counter({b: 20 for b in BANDS}):
        raise ValueError("점수 구간별 표본 수 불일치")

    pairs = {
        tuple(sorted((
            r["source_topic_id"],
            r["target_topic_id"],
        )))
        for r in rows
    }

    if len(pairs) != 80:
        raise ValueError("토픽 쌍 중복")

    return rows


def load_judgments(model):

    result = {}

    for i in range(1, 5):

        blind = read_json(
            BASE / f"blind_batch_{i:02d}.json"
        )

        path = (
            BASE
            / "judgments"
            / model
            / f"batch_{i:02d}.json"
        )

        rows = read_json(path)

        if not isinstance(rows, list):
            raise ValueError(f"{path}: 배열 형식 오류")

        expected = [r["review_id"] for r in blind]
        actual = [r["review_id"] for r in rows]

        if expected != actual:
            raise ValueError(f"{path}: ID 또는 순서 불일치")

        for row in rows:

            if set(row) != {
                "review_id",
                "label",
                "risk_type",
                "reason",
            }:
                raise ValueError(f"{path}: 필드 오류")

            rid = row["review_id"]

            if rid in result:
                raise ValueError(f"중복 ID: {rid}")

            if row["label"] not in LABELS:
                raise ValueError(f"잘못된 label: {row}")

            if row["risk_type"] not in RISKS:
                raise ValueError(f"잘못된 risk_type: {row}")

            if not isinstance(row["reason"], str):
                raise ValueError(f"잘못된 reason: {row}")

            if not row["reason"].strip():
                raise ValueError(f"빈 reason: {row}")

            result[rid] = row

    return result


# ============================================================
# 2. 합의 판정
# ============================================================

def consensus(a, b):

    if a in POSITIVE and b in POSITIVE:
        return "KEEP"

    if a == b == "IRRELEVANT":
        return "BLOCK"

    if "UNCERTAIN" in (a, b):
        return "HOLD"

    return "DISAGREE"


def merge_results(manifest, gpt, claude):

    expected = {
        r["review_id"] for r in manifest
    }

    if set(gpt) != expected:
        raise ValueError("GPT ID 불일치")

    if set(claude) != expected:
        raise ValueError("Claude ID 불일치")

    rows = []

    for row in manifest:

        rid = row["review_id"]

        g = gpt[rid]
        c = claude[rid]

        rows.append({
            **row,
            "gpt": g,
            "claude": c,
            "consensus": consensus(
                g["label"],
                c["label"],
            ),
        })

    return rows


# ============================================================
# 3. 평가 지표
# ============================================================

def summarize(rows):

    n = len(rows)

    counts = Counter(
        r["consensus"] for r in rows
    )

    result = {
        "n": n,
        **{
            label: counts[label]
            for label in CONSENSUS_LABELS
        },
        "keep_rate": (
            counts["KEEP"] / n if n else 0
        ),
        "block_rate": (
            counts["BLOCK"] / n if n else 0
        ),
    }

    for model in ("gpt", "claude"):

        labels = Counter(
            r[model]["label"] for r in rows
        )

        result[model] = {
            label: labels[label]
            for label in LABELS
        }

        result[f"{model}_positive_rate"] = (
            sum(labels[x] for x in POSITIVE) / n
            if n else 0
        )

    return result


def cohen_kappa(a, b):

    n = len(a)

    if not n:
        return None

    ca = Counter(a)
    cb = Counter(b)

    observed = sum(
        x == y for x, y in zip(a, b)
    ) / n

    expected = sum(
        ca[k] * cb[k]
        for k in set(a) | set(b)
    ) / (n * n)

    if expected == 1:
        return None

    return (observed - expected) / (1 - expected)


def collapse_label(label):

    if label in POSITIVE:
        return "RELATED"

    return label


def agreement(rows):

    a = [r["gpt"]["label"] for r in rows]
    b = [r["claude"]["label"] for r in rows]

    a3 = [collapse_label(x) for x in a]
    b3 = [collapse_label(x) for x in b]

    return {
        "exact_agreement": sum(
            x == y for x, y in zip(a, b)
        ) / len(rows),

        "four_class_kappa": cohen_kappa(a, b),

        "three_class_agreement": sum(
            x == y for x, y in zip(a3, b3)
        ) / len(rows),

        "three_class_kappa": cohen_kappa(a3, b3),
    }


# ============================================================
# 4. 점수 기준별 유지 효과
# ============================================================

def threshold_analysis(rows):

    results = []

    total_keep = sum(
        r["consensus"] == "KEEP"
        for r in rows
    )

    total_block = sum(
        r["consensus"] == "BLOCK"
        for r in rows
    )

    for threshold in (-3, -2, -1, 0):

        retained = [
            r for r in rows
            if r["score"] > -3
            and r["score"] >= threshold
        ]

        removed = [
            r for r in rows
            if r not in retained
        ]

        stats = summarize(retained)

        results.append({
            "threshold": threshold,
            "retained": len(retained),
            "removed": len(removed),

            "keep_retained": stats["KEEP"],
            "block_retained": stats["BLOCK"],
            "disagree_retained": stats["DISAGREE"],
            "hold_retained": stats["HOLD"],

            "keep_lost": sum(
                r["consensus"] == "KEEP"
                for r in removed
            ),

            "block_removed": sum(
                r["consensus"] == "BLOCK"
                for r in removed
            ),

            "keep_retention_rate": (
                stats["KEEP"] / total_keep
                if total_keep else None
            ),

            "block_removal_rate": (
                1 - stats["BLOCK"] / total_block
                if total_block else None
            ),

            "retained_keep_rate": stats["keep_rate"],
        })

    return results


# ============================================================
# 5. 상세 사례 출력
# ============================================================

def print_case(row):

    print(
        f"\n[{row['review_id']}] "
        f"CE={row['score']:.4f} "
        f"| {row['consensus']}"
    )

    print(
        f"  {row['source_title']}"
        f" ↔ {row['target_title']}"
    )

    print(
        f"  {row['source_topic']}"
        f" ↔ {row['target_topic']}"
    )

    print(
        "  양방향 차이:",
        row["directional_difference"],
    )

    for model in ("gpt", "claude"):

        judgment = row[model]

        print(
            f"  {model}: "
            f"{judgment['label']} / "
            f"{judgment['risk_type']}"
        )

        print("   ", judgment["reason"])


# ============================================================
# 6. MAIN
# ============================================================

def main():

    manifest = load_manifest()

    gpt = load_judgments("gpt")
    claude = load_judgments("claude")

    rows = merge_results(
        manifest, gpt, claude
    )

    print("=== 입력 무결성 검증 ===")

    print("표본:", len(rows))
    print("GPT:", len(gpt))
    print("Claude:", len(claude))
    print("검증 통과")

    overall = summarize(rows)
    agreement_result = agreement(rows)

    print("\n=== 전체 평가 ===")

    print(json.dumps(
        overall,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n=== 모델 간 일치도 ===")

    print(json.dumps(
        agreement_result,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n=== 점수 구간별 평가 ===")

    by_band = {}

    for band in BANDS:

        subset = [
            r for r in rows
            if r["evaluation_band"] == band
        ]

        stats = summarize(subset)

        by_band[band] = stats

        print(f"\n{band}")

        print(json.dumps(
            stats,
            ensure_ascii=False,
            indent=2,
        ))

    print("\n=== 양방향 점수 차이 위험 분석 ===")

    by_direction = {}

    for flag in (False, True):

        subset = [
            r for r in rows
            if r["high_direction_difference"] is flag
        ]

        stats = summarize(subset)

        by_direction[str(flag)] = stats

        print(f"\nhigh_direction_difference={flag}")

        print(json.dumps(
            stats,
            ensure_ascii=False,
            indent=2,
        ))

    print("\n=== 점수 기준별 유지 효과 ===")

    thresholds = threshold_analysis(rows)

    print(json.dumps(
        thresholds,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n=== 모델별 위험 유형 ===")

    risk_counts = {}

    for model in ("gpt", "claude"):

        risk_counts[model] = dict(Counter(
            r[model]["risk_type"]
            for r in rows
        ))

        print(model, risk_counts[model])

    print("\n=== 두 모델 모두 부적절 판정 ===")

    for row in rows:
        if row["consensus"] == "BLOCK":
            print_case(row)

    print("\n=== 모델 간 관련성 의견 불일치 ===")

    for row in rows:
        if row["consensus"] in {"DISAGREE", "HOLD"}:
            print_case(row)

    print("\n=== CE -2 미만의 합의 관련 관계 ===")

    for row in rows:

        if (
            row["score"] < -2
            and row["consensus"] == "KEEP"
        ):
            print_case(row)

    report = {
        "evaluation_version": "topic-relation-quality-v1",
        "sampling": "equal_stratified_by_ce_band",
        "sample_size": len(rows),
        "overall": overall,
        "agreement": agreement_result,
        "by_band": by_band,
        "by_direction": by_direction,
        "threshold_analysis": thresholds,
        "risk_counts": risk_counts,
        "population_weighted": False,
        "service_activated": False,
        "db_changed": False,
        "api_called": False,
    }

    (BASE / "evaluation_summary.json").write_text(
        json.dumps(
            report,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    with (
        BASE / "merged_judgments.jsonl"
    ).open("w", encoding="utf-8") as f:

        for row in rows:

            f.write(
                json.dumps(
                    row,
                    ensure_ascii=False,
                ) + "\n"
            )

    print("\n=== 분석 완료 ===")
    print("저장:", BASE / "evaluation_summary.json")
    print("저장:", BASE / "merged_judgments.jsonl")
    print("DB 변경 없음")
    print("API 호출 없음")


if __name__ == "__main__":
    main()