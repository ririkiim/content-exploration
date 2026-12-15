
#!/usr/bin/env python3
"""09-2: 기존 평가표에 출처 비대칭 및 의미 의존성 항목 추가."""

import csv
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BASE = ROOT / "results/09_relation_evaluation"

CAND_FILE = (
    ROOT / "results/08_entity_relations/"
    "08_3_entity_relation_candidates.csv"
)

SAMPLE_FILE = BASE / "09_evaluation_sample.csv"
PILOT_FILE = BASE / "pilot/09_1_pilot_batch.csv"

ADDED_FIELDS = [
    "alignment_support",
    "alignment_p_en_given_ko",
    "alignment_p_ko_given_en",
    "alignment_asymmetry",
    "alignment_min_directional_prob",
    "sense_dependent",
    "sense_reason",
]


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        yield from csv.DictReader(f)


def pair_key(a, b):
    return tuple(sorted((a, b)))


def augment(source, target, features):
    if not source.exists():
        return None

    if target.exists():
        raise FileExistsError(
            f"기존 파일 보호를 위해 덮어쓰지 않습니다: {target}"
        )

    count = 0
    matched = 0

    with source.open(
        encoding="utf-8-sig", newline=""
    ) as inp, target.open(
        "w", encoding="utf-8-sig", newline=""
    ) as out:
        reader = csv.DictReader(inp)

        if not {"entity_a", "entity_b"}.issubset(
            reader.fieldnames or []
        ):
            raise ValueError(
                f"{source.name}: entity_a/entity_b 컬럼이 필요합니다."
            )

        fieldnames = list(reader.fieldnames)

        for field in ADDED_FIELDS:
            if field not in fieldnames:
                fieldnames.append(field)

        writer = csv.DictWriter(
            out, fieldnames=fieldnames
        )
        writer.writeheader()

        for row in reader:
            count += 1
            pair = pair_key(row["entity_a"], row["entity_b"])
            data = features.get(pair)

            if data:
                matched += 1

            for field in ADDED_FIELDS:
                row.setdefault(field, "")

            if data:
                for field in ADDED_FIELDS[:5]:
                    row[field] = data.get(field, "")

            writer.writerow(row)

    return {
        "file": str(target),
        "rows": count,
        "rows_with_alignment": matched,
    }


def main():
    if not CAND_FILE.exists():
        raise FileNotFoundError(
            "먼저 08_3_add_alignment_features.py를 실행하세요."
        )

    features = {}

    for row in read_csv(CAND_FILE):
        key = pair_key(row["entity_a"], row["entity_b"])

        features[key] = {
            field: row.get(field, "")
            for field in ADDED_FIELDS[:5]
        }

    reports = []

    tasks = [
        (
            SAMPLE_FILE,
            BASE / "09_2_sense_evaluation.csv",
        ),
        (
            PILOT_FILE,
            BASE / "pilot/09_2_sense_pilot.csv",
        ),
    ]

    for source, target in tasks:
        result = augment(source, target, features)
        if result:
            reports.append(result)

    guide = """09-2 의미 의존성 판정 지침

기존 relation_label과 별도로 판정한다.

sense_dependent:
YES
- 두 표현 중 하나의 특정 의미일 때만 관계가 성립한다.
- 다른 의미에서는 잘못된 관계가 될 수 있다.
- 예: 하나님 ↔ god (신 / 음악 그룹 god)

NO
- 일반적인 단어 의미에서 관계가 안정적으로 성립한다.
- 단, NO가 전역 자동 승인 허가는 아니다.

UNCERTAIN
- 단어 뜻이나 작품 맥락이 부족해 판단하기 어렵다.

sense_reason:
- YES면 가능한 의미 충돌을 간결하게 설명한다.
- UNCERTAIN이면 부족한 근거를 설명한다.

주의:
- 조건부 비율과 비대칭 점수는 참고 정보다.
- Jina 유사도는 관계 판정의 정답이 아니다.
- 같은 작품에 등장했다는 사실만으로 RELATED를 부여하지 않는다.
- SAME이 아닌 직접적인 의미 관계도 유효할 수 있다.
- LLM 결과는 보조 판정이며 확정된 정답이 아니다.
- 현재 단계에서 DB 쓰기와 자동 관계 승인은 금지한다.
"""

    (BASE / "09_2_sense_label_guide.txt").write_text(
        guide, encoding="utf-8"
    )

    report = {
        "outputs": reports,
        "approved_relations": 0,
        "database_modified": False,
    }

    (BASE / "09_2_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
