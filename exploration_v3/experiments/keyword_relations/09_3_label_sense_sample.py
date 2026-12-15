
#!/usr/bin/env python3
"""09-3: 평가 표본에 대한 LLM 보조 레이블링.

원본 CSV / DB 수정 없음.
중간 결과는 JSONL에 저장하여 중단 후 재개 가능.
"""

import argparse
import csv
import json
import os
from pathlib import Path

from openai import OpenAI

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
BASE = ROOT / "results/09_relation_evaluation"

PROJECT_ROOT = Path(
    "/Users/rim/Desktop/workspace/content-exploration"
)

ENV_PATH = PROJECT_ROOT / ".env"

SOURCE = BASE / "09_2_sense_evaluation.csv"
CHECKPOINT = BASE / "09_3_llm_labels.jsonl"
OUTPUT = BASE / "09_3_labeled_evaluation.csv"
REPORT = BASE / "09_3_label_report.json"

LABELS = [
    "SAME", "SIMILAR", "RELATED",
    "BROADER", "NARROWER",
    "PART_OF", "HAS_PART",
    "UNRELATED", "UNCERTAIN",
]

SYSTEM_PROMPT = """
You are evaluating semantic relationships between short
Korean and English keyword expressions from a media
exploration dictionary.

Label each pair independently using the expressions'
ordinary meanings. Do NOT infer a relationship merely
because the words may occur in the same film.

Relationship direction is always term_a -> term_b.

Labels:
SAME: same concept or referent, including translations.
SIMILAR: very similar meaning but not the same concept.
RELATED: a direct, explainable semantic relationship.
BROADER: A is a broader category than B.
NARROWER: A is a narrower category than B.
PART_OF: A is part of B.
HAS_PART: A contains B as a constituent part.
UNRELATED: no useful direct semantic relationship.
UNCERTAIN: insufficient information for a reliable label.

Do not force SAME for conceptually different expressions.
Do not discard meaningful RELATED relationships.

Also evaluate sense_dependent:
YES: the proposed relationship is valid only for one
specific sense of an ambiguous expression.
NO: the relationship is sufficiently stable under
ordinary relevant uses of the expressions.
UNCERTAIN: cannot determine whether sense changes
the applicability of the relationship.

Important:
- Consider proper names, entertainment groups,
  ordinary nouns, and homonyms.
- e.g. "god" may refer to a deity or a K-pop group.
- A vague possibility of polysemy is NOT enough for YES.
- If a relation holds only under a specified sense,
  record the relation under that sense and set YES.
- If even the relation cannot be determined,
  choose UNCERTAIN.
- For historical dates, verify chronological boundaries.
- A taxonomy relationship must be genuinely categorical,
  not just thematic association.
- Treat Wikidata and embeddings as absent; judge blindly.

Answer in Korean for label_reason and sense_reason.
Confidence is a qualitative judgment, NOT calibrated
probability. Avoid unwarranted HIGH.
"""

SCHEMA = {
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "sample_id": {"type": "string"},
                    "relation_label": {
                        "type": "string", "enum": LABELS,
                    },
                    "label_confidence": {
                        "type": "string",
                        "enum": ["HIGH", "MEDIUM", "LOW"],
                    },
                    "label_reason": {"type": "string"},
                    "sense_dependent": {
                        "type": "string",
                        "enum": ["YES", "NO", "UNCERTAIN"],
                    },
                    "sense_reason": {"type": "string"},
                },
                "required": [
                    "sample_id", "relation_label",
                    "label_confidence", "label_reason",
                    "sense_dependent", "sense_reason",
                ],
                "additionalProperties": False,
            },
        },
    },
    "required": ["results"],
    "additionalProperties": False,
}


def load_sample():
    if not SOURCE.exists():
        raise FileNotFoundError(SOURCE)

    with SOURCE.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fields = list(reader.fieldnames or [])
        rows = list(reader)

    required = {"sample_id", "term_a", "term_b"}
    if not required.issubset(fields):
        raise ValueError(f"입력 컬럼 부족: {required - set(fields)}")

    ids = [r["sample_id"] for r in rows]
    if len(ids) != len(set(ids)):
        raise ValueError("sample_id 중복 발견")

    return fields, rows


def load_checkpoint():
    results = {}
    if not CHECKPOINT.exists():
        return results

    with CHECKPOINT.open(encoding="utf-8") as f:
        for line in f:
            if line.strip():
                item = json.loads(line)
                results[item["sample_id"]] = item

    return results


def label_batch(client, model, batch):
    payload = [
        {
            "sample_id": r["sample_id"],
            "term_a": r["term_a"],
            "term_b": r["term_b"],
        }
        for r in batch
    ]

    response = client.responses.create(
        model=model,
        instructions=SYSTEM_PROMPT,
        input=json.dumps(payload, ensure_ascii=False),
        text={
            "format": {
                "type": "json_schema",
                "name": "relation_evaluation",
                "strict": True,
                "schema": SCHEMA,
            }
        },
        max_output_tokens=4000,
    )

    if not response.output_text:
        raise ValueError("모델 응답이 비어 있습니다.")

    parsed = json.loads(response.output_text)
    results = parsed["results"]

    expected = {r["sample_id"] for r in batch}
    actual = [r["sample_id"] for r in results]

    if len(actual) != len(expected) or set(actual) != expected:
        raise ValueError(
            "모델이 반환한 sample_id가 요청과 일치하지 않습니다."
        )

    return results


def export(fields, rows, labels, model):
    new_fields = list(fields)
    for field in (
        "sense_dependent", "sense_reason", "label_model"
    ):
        if field not in new_fields:
            new_fields.append(field)

    with OUTPUT.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(
            f, fieldnames=new_fields, extrasaction="ignore"
        )
        writer.writeheader()

        for source in rows:
            row = source.copy()
            label = labels.get(row["sample_id"])

            if label:
                for field in (
                    "relation_label",
                    "label_confidence",
                    "label_reason",
                    "sense_dependent",
                    "sense_reason",
                ):
                    row[field] = label[field]
                row["evaluator"] = "LLM_SAMPLE_ONLY"
                row["label_model"] = model
            writer.writerow(row)

    from collections import Counter

    completed = [labels[r["sample_id"]]
                 for r in rows if r["sample_id"] in labels]

    report = {
        "total_sample": len(rows),
        "labeled": len(completed),
        "remaining": len(rows) - len(completed),
        "relation_counts": dict(
            Counter(r["relation_label"] for r in completed)
        ),
        "sense_dependent_counts": dict(
            Counter(r["sense_dependent"] for r in completed)
        ),
        "evaluation_status": "LLM_PRELIMINARY",
        "auto_approved_relations": 0,
        "database_modified": False,
    }

    REPORT.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="gpt-4.1-mini")
    parser.add_argument("--max-new", type=int, default=12)
    parser.add_argument("--batch-size", type=int, default=6)
    args = parser.parse_args()

    if args.max_new < 0 or args.batch_size < 1:
        parser.error("max-new >= 0, batch-size >= 1이어야 합니다.")

    fields, rows = load_sample()
    labels = load_checkpoint()

    known_ids = {r["sample_id"] for r in rows}
    unknown = set(labels) - known_ids
    if unknown:
        raise ValueError(
            f"현재 표본에 없는 기존 판정 ID {len(unknown)}건 발견"
        )

    pending = [
        r for r in rows if r["sample_id"] not in labels
    ]
    pending = pending[:args.max_new]

    if pending:
        load_dotenv(ENV_PATH)

        if not os.getenv("OPENAI_API_KEY"):
            raise EnvironmentError(
                f"OPENAI_API_KEY를 찾을 수 없습니다: {ENV_PATH}"
            )

    client = OpenAI() if pending else None

    for pos in range(0, len(pending), args.batch_size):
        batch = pending[pos:pos + args.batch_size]

        # API 실패 또는 검증 실패 시 체크포인트는 변경하지 않음.
        result = label_batch(client, args.model, batch)

        with CHECKPOINT.open("a", encoding="utf-8") as f:
            for item in result:
                f.write(
                    json.dumps(item, ensure_ascii=False) + "\n"
                )
                labels[item["sample_id"]] = item

        print(
            f"판정 저장: {len(labels)}/{len(rows)}",
            flush=True,
        )

    export(fields, rows, labels, args.model)


if __name__ == "__main__":
    main()
