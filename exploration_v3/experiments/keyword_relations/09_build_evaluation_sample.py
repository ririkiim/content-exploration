
#!/usr/bin/env python3
"""09: 관계 후보를 근거 그룹별로 표본 추출하고 레이블을 평가한다.

명령:
  uv run python 09_build_evaluation_sample.py sample
  uv run python 09_build_evaluation_sample.py evaluate

- LLM/API 호출 없음
- 모든 레이블은 초기에는 비어 있음
- ACCEPTED 관계 생성 없음
- DB 수정 없음
"""

import argparse
import csv
import hashlib
import json
import random
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE = (
    HERE / "results/08_entity_relations/"
    "08_2_entity_relation_candidates.csv"
)
OUT = HERE / "results/09_relation_evaluation"

SEED = 20261121

TARGETS = {
    "JINA_TOP1_AND_CROSS_SOURCE_STRONG": 15,
    "JINA_AND_CROSS_SOURCE": 60,
    "JINA_AND_WIKIDATA": 2,
    "WIKIDATA_EVIDENCE": 8,
    "JINA_MUTUAL_TOP1": 60,
    "JINA_MUTUAL": 60,
    "JINA_OTHER": 60,
    "CROSS_SOURCE_ONLY": 60,
    "CROSS_SOURCE_AND_WIKIDATA": 20,
}

# 왼쪽 개념(entity_a)에서 오른쪽(entity_b)을 바라보는 방향.
LABELS = {
    "SAME",
    "SIMILAR",
    "RELATED",
    "BROADER",
    "NARROWER",
    "PART_OF",
    "HAS_PART",
    "UNRELATED",
    "UNCERTAIN",
}

SAMPLE_FIELDS = [
    "sample_id",
    "evidence_bucket",
    "sampling_stratum",
    "entity_a",
    "entity_b",
    "term_a",
    "term_b",
    "source_types",
    "jina_max_similarity",
    "jina_mutual",
    "jina_mutual_top1",
    "jina_cross_lingual",
    "jina_lexical_overlap",
    "jina_data_issue",
    "cross_source_cooccurrence",
    "cross_source_best_dice",
    "cross_source_best_lift",
    "cross_source_mutual_rank1",
    "wikidata_shared_qids",
    "wikidata_p279",
    "wikidata_p361",
    "risk_flags",
    "relation_label",
    "label_confidence",
    "label_reason",
    "evaluator",
]

VALID_RELATIONS = {
    "SAME", "SIMILAR", "RELATED",
    "BROADER", "NARROWER", "PART_OF", "HAS_PART",
}


def read_csv(path):
    if not path.exists():
        raise FileNotFoundError(path)

    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        return list(reader)


def write_csv(path, rows, fields):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(
            f, fieldnames=fields, extrasaction="ignore"
        )
        writer.writeheader()
        writer.writerows(rows)


def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def is_true(value):
    return str(value).strip().lower() in {
        "1", "true", "yes"
    }


def display_terms(value):
    """JSON 배열을 읽되 원본 표현을 보존한다."""
    try:
        terms = json.loads(value)
        if isinstance(terms, list):
            return " / ".join(map(str, terms))
    except (TypeError, ValueError):
        pass
    return str(value or "")


def get_stratum(row):
    """점수·위험별 층화. 관계의 정답을 추측하지 않는다."""
    risk = bool(row.get("risk_flags"))
    if risk or is_true(row.get("jina_data_issue")):
        return "RISK"

    support = number(row.get("cross_source_cooccurrence"))
    sim = number(row.get("jina_max_similarity"))

    if support is not None and support >= 3:
        return "CROSS_SUPPORT_3PLUS"

    if sim is not None and sim >= 0.90:
        return "JINA_HIGH"

    if sim is not None and sim >= 0.80:
        return "JINA_MID"

    return "OTHER"


def allocate_sample(rows, n, seed):
    """존재하는 층에 우선 1개씩, 나머지는 비례 배분.

    층화 표본은 품질 진단용이며 전체 정확도를
    그대로 추정하는 대표 무작위 표본은 아니다.
    """
    by_stratum = defaultdict(list)
    for row in rows:
        by_stratum[get_stratum(row)].append(row)

    rng = random.Random(seed)
    for group in by_stratum.values():
        rng.shuffle(group)

    n = min(n, len(rows))
    picked = []
    strata = sorted(by_stratum)

    # 각 층이 존재하면 최소 1개
    for stratum in strata:
        if len(picked) >= n:
            break
        if by_stratum[stratum]:
            picked.append(by_stratum[stratum].pop())

    remaining = n - len(picked)

    # 나머지 무작위 선택: 남은 풀 크기에 비례
    pool = []
    for group in by_stratum.values():
        pool.extend(group)

    if remaining:
        picked.extend(rng.sample(pool, remaining))

    return picked


def sample():
    OUT.mkdir(parents=True, exist_ok=True)

    output_path = OUT / "09_evaluation_sample.csv"
    if output_path.exists():
        raise FileExistsError(
            f"{output_path} 이미 존재합니다. "
            "기존 평가 파일을 보호하기 위해 덮어쓰지 않습니다."
        )

    source = read_csv(SOURCE)

    groups = defaultdict(list)
    for row in source:
        groups[row["evidence_bucket"]].append(row)

    samples = []
    counts = {}

    for bucket in sorted(groups):
        rows = groups[bucket]
        n = TARGETS.get(bucket, 30)

        # 별도 고정 시드로 실행 순서 변경에 영향 없게
        bucket_seed = int(
            hashlib.sha256(
                f"{SEED}:{bucket}".encode()
            ).hexdigest()[:12], 16
        )

        selected = allocate_sample(rows, n, bucket_seed)
        counts[bucket] = {
            "population": len(rows),
            "sampled": len(selected),
        }

        for row in selected:
            entity_a = row["entity_a"]
            entity_b = row["entity_b"]

            samples.append({
                "sample_id": hashlib.sha256(
                    f"{entity_a}|{entity_b}".encode()
                ).hexdigest()[:16],
                "evidence_bucket": bucket,
                "sampling_stratum": get_stratum(row),
                "entity_a": entity_a,
                "entity_b": entity_b,
                "term_a": display_terms(
                    row["entity_a_terms"]
                ),
                "term_b": display_terms(
                    row["entity_b_terms"]
                ),
                "source_types": row["source_types"],
                "jina_max_similarity": row.get(
                    "jina_max_similarity", ""
                ),
                "jina_mutual": row.get("jina_mutual", ""),
                "jina_mutual_top1": row.get(
                    "jina_mutual_top1", ""
                ),
                "jina_cross_lingual": row.get(
                    "jina_cross_lingual", ""
                ),
                "jina_lexical_overlap": row.get(
                    "jina_lexical_overlap", ""
                ),
                "jina_data_issue": row.get(
                    "jina_data_issue", ""
                ),
                "cross_source_cooccurrence": row.get(
                    "cross_source_cooccurrence", ""
                ),
                "cross_source_best_dice": row.get(
                    "cross_source_best_dice", ""
                ),
                "cross_source_best_lift": row.get(
                    "cross_source_best_lift", ""
                ),
                "cross_source_mutual_rank1": row.get(
                    "cross_source_mutual_rank1", ""
                ),
                "wikidata_shared_qids": row.get(
                    "wikidata_shared_qids", ""
                ),
                "wikidata_p279": row.get(
                    "wikidata_p279", ""
                ),
                "wikidata_p361": row.get(
                    "wikidata_p361", ""
                ),
                "risk_flags": row.get("risk_flags", ""),
                "relation_label": "",
                "label_confidence": "",
                "label_reason": "",
                "evaluator": "",
            })

    samples.sort(
        key=lambda r: (
            r["evidence_bucket"],
            r["sampling_stratum"],
            r["sample_id"],
        )
    )
    write_csv(output_path, samples, SAMPLE_FIELDS)

    report = {
        "population_pairs": len(source),
        "sample_pairs": len(samples),
        "seed": SEED,
        "per_bucket": counts,
        "label_status": "NOT_LABELED",
        "sampling": "STRATIFIED_DIAGNOSTIC",
        "auto_approved_relations": 0,
        "database_modified": False,
    }

    with (OUT / "09_sample_report.json").open(
        "w", encoding="utf-8"
    ) as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print(json.dumps(report, ensure_ascii=False, indent=2))
    print("\n평가 파일:", output_path.resolve())


def evaluate():
    path = OUT / "09_evaluation_sample.csv"
    rows = read_csv(path)

    by_bucket = defaultdict(list)
    by_stratum = defaultdict(list)
    invalid_labels = []

    for row in rows:
        label = row["relation_label"].strip().upper()

        if not label:
            continue

        if label not in LABELS:
            invalid_labels.append(
                (row["sample_id"], label)
            )
            continue

        by_bucket[row["evidence_bucket"]].append(label)
        by_stratum[
            (row["evidence_bucket"], row["sampling_stratum"])
        ].append(label)

    if invalid_labels:
        raise ValueError(
            f"알 수 없는 레이블: {invalid_labels[:10]}"
        )

    def stats(labels):
        n = len(labels)
        c = Counter(labels)
        valid = sum(
            c[label] for label in VALID_RELATIONS
        )

        return {
            "evaluated": n,
            "same_count": c["SAME"],
            "same_rate": round(c["SAME"] / n, 4) if n else None,
            "valid_relation_count": valid,
            "valid_relation_rate": round(
                valid / n, 4
            ) if n else None,
            "uncertain_count": c["UNCERTAIN"],
            "label_counts": dict(c),
        }

    report = {
        "evaluated_total": sum(
            len(v) for v in by_bucket.values()
        ),
        "unlabeled_total": len(rows) - sum(
            len(v) for v in by_bucket.values()
        ),
        "by_bucket": {
            k: stats(v) for k, v in sorted(by_bucket.items())
        },
        "by_bucket_and_stratum": {
            f"{k[0]}::{k[1]}": stats(v)
            for k, v in sorted(by_stratum.items())
        },
        "warning": (
            "진단용 층화 표본의 비율입니다. "
            "전체 후보군에 대한 정밀도나 "
            "자동 승인 기준으로 직접 사용하지 마세요."
        ),
        "auto_approved_relations": 0,
        "database_modified": False,
    }

    output_path = OUT / "09_evaluation_report.json"
    with output_path.open("w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command",
        choices=["sample", "evaluate"],
    )
    args = parser.parse_args()

    if args.command == "sample":
        sample()
    else:
        evaluate()
