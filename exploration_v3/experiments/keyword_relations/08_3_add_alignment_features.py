
#!/usr/bin/env python3
"""08-3: 엔터티 관계 후보에 출처 대응 비대칭 특징 추가."""

import csv
import json
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent

MAP_FILE = ROOT / "results/07_provisional_entities/07_term_entity_map.csv"
ALIGN_FILE = ROOT / "results/08_source_alignment/08_1_cross_source_pairs.csv"
CAND_FILE = ROOT / "results/08_entity_relations/08_2_entity_relation_candidates.csv"

OUT_DIR = ROOT / "results/08_entity_relations"
OUT_FILE = OUT_DIR / "08_3_entity_relation_candidates.csv"
REPORT_FILE = OUT_DIR / "08_3_report.json"

EXTRA = [
    "alignment_ko_term",
    "alignment_en_term",
    "alignment_support",
    "alignment_p_en_given_ko",
    "alignment_p_ko_given_en",
    "alignment_asymmetry",
    "alignment_min_directional_prob",
    "alignment_support_3plus",
]


def read_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        yield from csv.DictReader(f)


def entity_pair(a, b):
    return tuple(sorted((a, b)))


def main():
    for path in (MAP_FILE, ALIGN_FILE, CAND_FILE):
        if not path.exists():
            raise FileNotFoundError(path)

    if OUT_FILE.exists():
        raise FileExistsError(
            f"출력 파일이 이미 있습니다: {OUT_FILE}"
        )

    # 단어 -> 임시 엔터티. 중의적인 매핑은 자동 사용하지 않음.
    term_entities = defaultdict(set)

    for row in read_rows(MAP_FILE):
        if row.get("term") and row.get("entity_uid"):
            term_entities[row["term"]].add(row["entity_uid"])

    term_to_entity = {
        term: next(iter(entities))
        for term, entities in term_entities.items()
        if len(entities) == 1
    }

    # 동일 엔터티 쌍에 여러 키워드 근거가 있다면
    # 가장 많이 공동 등장한 대응을 대표 특징으로 선택.
    best_alignment = {}
    unmapped = 0
    internal = 0
    mapped = 0

    for row in read_rows(ALIGN_FILE):
        ko_term = row["kmdb_term"]
        en_term = row["tmdb_term"]

        ko_uid = term_to_entity.get(ko_term)
        en_uid = term_to_entity.get(en_term)

        if not ko_uid or not en_uid:
            unmapped += 1
            continue

        if ko_uid == en_uid:
            internal += 1
            continue

        mapped += 1

        key = entity_pair(ko_uid, en_uid)
        support = int(row["cooccurrence"])
        p_en_ko = float(row["p_en_given_ko"])
        p_ko_en = float(row["p_ko_given_en"])

        item = {
            "alignment_ko_term": ko_term,
            "alignment_en_term": en_term,
            "alignment_support": support,
            "alignment_p_en_given_ko": round(p_en_ko, 6),
            "alignment_p_ko_given_en": round(p_ko_en, 6),
            "alignment_asymmetry": round(abs(p_en_ko - p_ko_en), 6),
            "alignment_min_directional_prob": round(
                min(p_en_ko, p_ko_en), 6
            ),
            "alignment_support_3plus": int(support >= 3),
        }

        previous = best_alignment.get(key)

        if previous is None or (
            support,
            min(p_en_ko, p_ko_en),
            ko_term,
            en_term,
        ) > (
            previous["alignment_support"],
            previous["alignment_min_directional_prob"],
            previous["alignment_ko_term"],
            previous["alignment_en_term"],
        ):
            best_alignment[key] = item

    OUT_DIR.mkdir(parents=True, exist_ok=True)

    total = 0
    enriched = 0
    support_3plus = 0

    with CAND_FILE.open(
        encoding="utf-8-sig", newline=""
    ) as source, OUT_FILE.open(
        "w", encoding="utf-8", newline=""
    ) as target:
        reader = csv.DictReader(source)

        if not {"entity_a", "entity_b"}.issubset(
            reader.fieldnames or []
        ):
            raise ValueError("08-2 엔터티 식별자 컬럼을 확인하세요.")

        if any(field in reader.fieldnames for field in EXTRA):
            raise ValueError("입력에 이미 08-3 특징 컬럼이 존재합니다.")

        writer = csv.DictWriter(
            target,
            fieldnames=reader.fieldnames + EXTRA,
        )
        writer.writeheader()

        for row in reader:
            total += 1
            key = entity_pair(row["entity_a"], row["entity_b"])
            features = best_alignment.get(key)

            if features:
                enriched += 1
                support_3plus += features["alignment_support_3plus"]

            row.update(
                features or {field: "" for field in EXTRA}
            )
            writer.writerow(row)

    report = {
        "input_entity_relation_pairs": total,
        "output_entity_relation_pairs": total,
        "entity_pairs_with_alignment": enriched,
        "entity_pairs_alignment_support_3plus": support_3plus,
        "source_alignment_rows_mapped": mapped,
        "source_alignment_rows_unmapped": unmapped,
        "source_alignment_rows_internal": internal,
        "unique_entity_alignment_pairs": len(best_alignment),
        "feature_definition": (
            "Asymmetry = abs(P(EN|KO) - P(KO|EN)). "
            "This is not a confirmed polysemy label."
        ),
        "auto_approved_relations": 0,
        "database_modified": False,
    }

    REPORT_FILE.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
