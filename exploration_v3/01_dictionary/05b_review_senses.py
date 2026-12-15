
#!/usr/bin/env python3
"""STEP 05-B2: 다의어 후보의 실제 뜻과 작품 근거 정리."""

import csv
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "01_dictionary/output"

AUDIT = OUT / "05b_sense_audit.csv"
RESULT = OUT / "05b_sense_review.csv"


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def find_pilot_dir():
    # 이전 실험의 원래 경로 우선
    preferred = (
        ROOT / "staging/entity/07_2/pilot_v2_4/07_2c"
    )
    if (preferred / "07_2c_sense_catalog.csv").exists():
        return preferred

    # 프로젝트 안의 다른 위치에 저장했을 경우
    found = list(ROOT.rglob("07_2c_sense_catalog.csv"))
    if len(found) != 1:
        raise FileNotFoundError(
            f"07-2C catalog 파일 검색 결과: {len(found)}개\n"
            f"발견 경로: {found}\n"
            "정확한 파일을 확인한 뒤 경로를 지정하세요."
        )
    return found[0].parent


def main():
    audit = read_csv(AUDIT)

    targets = {
        r["term"]: r
        for r in audit
        if r["decision"] in {
            "SPLIT_CANDIDATE",
            "MULTI_SENSE_CONTEXT_REVIEW",
        }
    }

    pilot = find_pilot_dir()
    catalog = read_csv(
        pilot / "07_2c_sense_catalog.csv"
    )
    contexts = read_csv(
        pilot / "07_2c_content_senses.csv"
    )

    # (단어, 의미 ID)별 실제 작품과 근거 모으기
    by_sense = defaultdict(list)

    for r in contexts:
        if r["status"].strip().upper() != "RESOLVED":
            continue

        term = r["term"].strip()
        sid = r["sense_id"].strip()

        if term in targets and sid:
            by_sense[(term, sid)].append(r)

    output = []

    for r in catalog:
        term = r["term"].strip()
        if term not in targets:
            continue

        sid = r["sense_id"].strip()
        evidence = by_sense[(term, sid)]

        content_ids = sorted({
            x["content_id"] for x in evidence
        })

        # 검토할 실제 작품 예시 최대 3개
        examples = []
        for x in evidence:
            cid = x["content_id"]
            if cid in [e["content_id"] for e in examples]:
                continue
            examples.append(x)
            if len(examples) >= 3:
                break

        output.append({
            "term": term,
            "term_id": targets[term]["term_id"],
            "sense_id": sid,
            "sense_label": r["sense_label"],
            "sense_meaning": r["sense_meaning"],
            "observed_content_count": len(content_ids),
            "sample_content_ids": " | ".join(
                content_ids[:5]
            ),
            "sample_evidence": " || ".join(
                f"{x['content_id']}: "
                f"{x.get('evidence_quote', '')[:180]}"
                for x in examples
            ),
            "sample_reason": " || ".join(
                f"{x['content_id']}: "
                f"{x.get('reason', '')[:180]}"
                for x in examples
            ),
            "review_group": targets[term]["decision"],
            "review_decision": "",
            "review_note": "",
        })

    output.sort(
        key=lambda x: (x["term"], x["sense_id"])
    )

    fields = [
        "term", "term_id", "sense_id",
        "sense_label", "sense_meaning",
        "observed_content_count",
        "sample_content_ids",
        "sample_evidence",
        "sample_reason",
        "review_group",
        "review_decision",
        "review_note",
    ]

    with RESULT.open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(output)

    print("\n=== STEP 05-B2 의미 후보 ===")
    print("검토할 단어:", len(targets))
    print("검토할 의미 후보:", len(output))

    for term in sorted(targets):
        senses = [
            x for x in output if x["term"] == term
        ]
        print(f"\n[{term}]")
        for x in senses:
            print(
                f"  {x['sense_id']}: "
                f"{x['sense_label']} "
                f"({x['observed_content_count']}개 작품)"
            )
            print(f"    뜻: {x['sense_meaning']}")

    print("\n검토표:", RESULT)


if __name__ == "__main__":
    main()
