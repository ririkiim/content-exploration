
#!/usr/bin/env python3
"""09-1: 관계 평가 파일럿 48쌍 준비.

입력: 09_evaluation_sample.csv (325쌍)
출력: 09_1_pilot_batch.csv, 09_1_label_guide.txt, report.json

- 원본 파일 수정 없음
- LLM/API 호출 없음
- DB 수정 없음
- 관계 자동 승인 없음
"""

import csv
import json
import random
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
BASE = HERE / "results/09_relation_evaluation"
SOURCE = BASE / "09_evaluation_sample.csv"
OUT = BASE / "pilot"

SEED = 20261121
PER_BUCKET = 6

FIELDS = [
    "sample_id",
    "evidence_bucket",
    "sampling_stratum",
    "term_a",
    "term_b",
    "source_types",
    "jina_max_similarity",
    "jina_mutual_top1",
    "cross_source_cooccurrence",
    "cross_source_mutual_rank1",
    "wikidata_shared_qids",
    "wikidata_p279",
    "wikidata_p361",
    "risk_flags",
    "relation_label",
    "label_confidence",
    "label_reason",
    "evaluator",
    "entity_a",
    "entity_b",
]


def load_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def select_pilot(rows, n, seed):
    """위험·점수별 층이 다양하게 포함되도록 순환 추출."""
    by_stratum = defaultdict(list)
    for row in rows:
        by_stratum[row["sampling_stratum"]].append(row)

    rng = random.Random(seed)

    for group in by_stratum.values():
        rng.shuffle(group)

    picked = []
    strata = sorted(by_stratum)

    while len(picked) < min(n, len(rows)):
        progress = False

        for stratum in strata:
            if len(picked) >= n:
                break

            if by_stratum[stratum]:
                picked.append(by_stratum[stratum].pop())
                progress = True

        if not progress:
            break

    return picked


def main():
    if not SOURCE.exists():
        raise FileNotFoundError(SOURCE)

    OUT.mkdir(parents=True, exist_ok=True)

    output_path = OUT / "09_1_pilot_batch.csv"
    if output_path.exists():
        raise FileExistsError(
            f"이미 파일이 있습니다: {output_path}\n"
            "기존 평가 결과를 보호하기 위해 덮어쓰지 않습니다."
        )

    rows = load_rows(SOURCE)
    by_bucket = defaultdict(list)

    for row in rows:
        by_bucket[row["evidence_bucket"]].append(row)

    pilot = []

    for bucket in sorted(by_bucket):
        selected = select_pilot(
            by_bucket[bucket],
            PER_BUCKET,
            SEED + sum(map(ord, bucket)),
        )

        for row in selected:
            item = {key: row.get(key, "") for key in FIELDS}
            item["relation_label"] = ""
            item["label_confidence"] = ""
            item["label_reason"] = ""
            item["evaluator"] = ""
            pilot.append(item)

    with output_path.open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(pilot)

    guide = """09-1 관계 판정 기준

방향: term_a → term_b

SAME
  실질적으로 같은 개념/동일 지시 대상.
  같은 작품에 함께 등장한다는 이유만으로 사용하지 않음.

SIMILAR
  의미나 기능이 매우 가깝지만 동일 개념은 아님.

RELATED
  서로 다른 개념이며 직접 설명 가능한 의미 관계가 있음.
  단순 공동 출현, 같은 분위기만으로는 부족.

BROADER
  term_a가 term_b의 상위 개념.
  예: 스포츠 → 야구

NARROWER
  term_a가 term_b의 하위 개념.
  예: 야구 → 스포츠

PART_OF
  term_a가 term_b의 구성 요소/부분.

HAS_PART
  term_a가 term_b를 부분으로 포함.

UNRELATED
  탐색 사전에 사용할 직접적인 의미 관계가 없음.

UNCERTAIN
  다의어·문맥 부족·판정 불가능.

추가 기록:
- label_confidence: HIGH / MEDIUM / LOW
- label_reason: 관계가 성립하는 이유를 간단히 기재
- evaluator: 판정 주체(예: LLM_PILOT)

주의:
- Jina 유사도는 정답이 아님.
- Wikidata 검색 QID 후보도 확정 식별자가 아님.
- 관계가 SAME이 아니라고 무조건 오류로 보지 않음.
- UNCERTAIN은 억지로 확정하지 않음.
- 판정 결과는 자동으로 DB에 반영하지 않음.
"""

    (OUT / "09_1_label_guide.txt").write_text(
        guide, encoding="utf-8"
    )

    report = {
        "original_sample_count": len(rows),
        "pilot_count": len(pilot),
        "per_bucket": dict(
            Counter(r["evidence_bucket"] for r in pilot)
        ),
        "seed": SEED,
        "sample_type": "STRATIFIED_DIAGNOSTIC_PILOT",
        "labels_completed": 0,
        "auto_approved_relations": 0,
        "database_modified": False,
    }

    with (OUT / "09_1_pilot_report.json").open(
        "w", encoding="utf-8"
    ) as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print(json.dumps(report, ensure_ascii=False, indent=2))
    print("\n파일:", output_path.resolve())


if __name__ == "__main__":
    main()
