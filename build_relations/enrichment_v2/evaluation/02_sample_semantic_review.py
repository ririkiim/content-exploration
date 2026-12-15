import csv
import json
import random
from pathlib import Path
from collections import Counter


# ============================================================
# 01. 설정
# ============================================================

ROOT = Path("data/enrichment/pilot_v321_final")

INPUT = ROOT / "final_pilot_report.json"
OUTPUT = ROOT / "semantic_review"

SEED = 42

SAMPLE_PLAN = {
    "WITH_WIKI": 18,
    "WITHOUT_WIKI": 12,
}


# ============================================================
# 02. 표본 후보 구성
# ============================================================

def load_candidates():

    report = json.loads(
        INPUT.read_text(encoding="utf-8")
    )

    candidates = []

    for content in report["contents"]:

        result_path = Path(content["result_path"])

        input_data = json.loads(
            (result_path.parent / "input.json")
            .read_text(encoding="utf-8")
        )

        payload = input_data["input_payload"]

        group = (
            "WITH_WIKI"
            if content["wiki_chars"] > 0
            else "WITHOUT_WIKI"
        )

        for topic in content["topics"]:

            if topic["validation_status"] != "PASSED":
                continue

            evidence = [
                {
                    "source_id": e["source_id"],
                    "quote": e["evidence_quote"],
                    "explanation": e.get(
                        "evidence_explanation"
                    ),
                }
                for e in topic["evidence_records"]
                if e.get("quote_valid")
                and e.get("source_role") == "direct"
            ]

            candidates.append({
                "sample_id": (
                    f"{content['content_id']}:"
                    f"{topic['topic_index']}"
                ),
                "content_id": content["content_id"],
                "title": content["title"],
                "run_id": content["run_id"],
                "input_hash": content["input_hash"],
                "group": group,
                "topic_index": topic["topic_index"],
                "topic": topic["original_name"],
                "topic_type": topic["topic_type"],
                "context": topic["context_text"],
                "evidence_level": topic["evidence_level"],
                "confidence": topic["confidence"],
                "review_flags": topic["review_flags"],
                "evidence": evidence,
                "description": payload["description"],
                "wiki_paragraphs": payload["wiki_paragraphs"],
                "table_of_contents": payload["table_of_contents"],
                "other_topics": [
                    t["original_name"]
                    for t in content["topics"]
                    if t["topic_index"] != topic["topic_index"]
                    and t["validation_status"] == "PASSED"
                ],
            })

    return candidates


# ============================================================
# 03. 층화 표본 추출
# ============================================================

def sample_candidates(candidates):

    rng = random.Random(SEED)
    selected = []

    for group, count in SAMPLE_PLAN.items():

        pool = sorted(
            [
                c for c in candidates
                if c["group"] == group
            ],
            key=lambda c: c["sample_id"],
        )

        if len(pool) < count:
            raise ValueError(
                f"표본 부족: {group}"
            )

        selected.extend(
            rng.sample(pool, count)
        )

    rng.shuffle(selected)

    return selected


# ============================================================
# 04. 검토 자료 저장
# ============================================================

def save_samples(samples):

    OUTPUT.mkdir(parents=True, exist_ok=True)

    json_path = OUTPUT / "review_samples.json"
    csv_path = OUTPUT / "review_sheet.csv"

    # 기존 수동 평가 결과 덮어쓰기 방지
    if json_path.exists() or csv_path.exists():
        raise FileExistsError(
            "기존 검토 파일 존재. 덮어쓰지 않습니다."
        )

    json_path.write_text(
        json.dumps(
            {
                "seed": SEED,
                "sample_plan": SAMPLE_PLAN,
                "sample_count": len(samples),
                "samples": samples,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    fields = [
        "sample_id",
        "title",
        "group",
        "topic",
        "context",
        "evidence",
        "other_topics",
        "review_flags",
        "grounding_grade",
        "exploration_grade",
        "granularity",
        "duplicate_suspect",
        "decision",
        "review_note",
    ]

    with csv_path.open(
        "w",
        encoding="utf-8-sig",
        newline="",
    ) as f:

        writer = csv.DictWriter(
            f,
            fieldnames=fields,
        )

        writer.writeheader()

        for sample in samples:

            writer.writerow({
                "sample_id": sample["sample_id"],
                "title": sample["title"],
                "group": sample["group"],
                "topic": sample["topic"],
                "context": sample["context"],
                "evidence": "\n\n".join(
                    f"[{e['source_id']}]\n"
                    f"{e['quote']}"
                    for e in sample["evidence"]
                ),
                "other_topics": "\n".join(
                    sample["other_topics"]
                ),
                "review_flags": json.dumps(
                    sample["review_flags"],
                    ensure_ascii=False,
                ),
                "grounding_grade": "",
                "exploration_grade": "",
                "granularity": "",
                "duplicate_suspect": "",
                "decision": "",
                "review_note": "",
            })

    return json_path, csv_path


# ============================================================
# 05. 실행
# ============================================================

def main():

    candidates = load_candidates()
    samples = sample_candidates(candidates)

    json_path, csv_path = save_samples(samples)

    print("=== 의미 품질 검토 표본 ===")
    print("전체 후보:", len(candidates))
    print("검토 표본:", len(samples))
    print("난수 시드:", SEED)

    print("\n[표본 그룹]")
    print(dict(
        Counter(s["group"] for s in samples)
    ))

    print("\n[작품별 표본]")
    print(dict(
        Counter(s["title"] for s in samples)
    ))

    print("\n[플래그 보유 표본]")
    print(sum(
        bool(s["review_flags"])
        for s in samples
    ))

    print("\nJSON:", json_path)
    print("CSV:", csv_path)

    print("\nLLM 호출 없음 / DB 변경 없음")


if __name__ == "__main__":
    main()