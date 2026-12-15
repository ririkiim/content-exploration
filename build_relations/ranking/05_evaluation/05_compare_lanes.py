import csv
import sys
import json
from pathlib import Path
from collections import Counter, defaultdict
from statistics import mean

out = Path(sys.argv[1])

rows = [
    json.loads(line)
    for line in (out / "results.jsonl").read_text().splitlines()
    if line.strip()
]

manifest = next(
    r for r in rows
    if r["record_type"] == "manifest"
)

seeds = {
    r["seed_id"]: r
    for r in rows
    if r["record_type"] == "seed"
}

groups = [
    r for r in rows
    if r["record_type"] == "group"
]

results = [
    r for r in rows
    if r["record_type"] == "result"
]

print("=== 층화 시드 실제 구성 ===")

for media in ("movie", "tv", "book"):

    ss = [
        s for s in seeds.values()
        if s["media"] == media
    ]

    assert len(ss) == 10

    print(
        media,
        "전체:", len(ss),
        "토픽 있음:", sum(s["topic_count"] > 0 for s in ss),
        "토픽 없음:", sum(s["topic_count"] == 0 for s in ss),
        "매체 간 토픽 경로:", sum(
            s["has_cross_topic_path"] for s in ss
        ),
        "키워드 4개 이하:", sum(
            s["keyword_count"] <= 4 for s in ss
        )
    )

print("\n=== 토픽 경로 수 ===")

print(manifest["topic_paths"])

if manifest["topic_paths"] == 0:
    print(
        "WARNING: 토픽 결합 효과 평가 불가. "
        "B04 관계 및 후보 정책 확인 필요."
    )


print("\n=== V1.1b 약한 관계 후보 제외 ===")

before = manifest["v11_keyword_candidates"]
after = manifest["v11b_keyword_candidates"]

print("V11:", before)
print("V11B:", after)
print("제외:", before - after)

if before:
    print(
        "제외율:",
        round((before - after) / before * 100, 2),
        "%"
    )


# 토픽 보유/미보유 그룹을 분리해서 평가

experiments = [
    "A_COMBINED",
    "V1_CANDIDATE",
    "V11_KEYWORD",
    "V11_RRF",
    "V11B_KEYWORD",
    "V11B_RRF"
]

metrics = []

for cohort in ("ALL", "WITH_TOPIC", "WITHOUT_TOPIC"):

    selected = {
        sid for sid, s in seeds.items()
        if (
            cohort == "ALL"
            or (
                cohort == "WITH_TOPIC"
                and s["topic_count"] > 0
            )
            or (
                cohort == "WITHOUT_TOPIC"
                and s["topic_count"] == 0
            )
        )
    }

    for exp in experiments:

        gg = [
            g for g in groups
            if g["experiment"] == exp
            and g["seed_id"] in selected
            and g["source_media"] != g["target_media"]
        ]

        rr = [
            r for r in results
            if r["experiment"] == exp
            and r["seed_id"] in selected
            and r["rank"] <= 5
            and r["source_media"] != r["content_type"]
        ]

        lanes = Counter()

        for r in rr:

            k = r["keyword_rank"] is not None
            t = r["topic_rank"] is not None

            if k and t:
                lanes["BOTH"] += 1
            elif t:
                lanes["TOPIC_ONLY"] += 1
            elif k:
                lanes["KEYWORD_ONLY"] += 1

        weak_values = [
            r["weak_single_keyword_path"]
            for r in rr
            if r["weak_single_keyword_path"] is not None
        ]

        metric = {
            "cohort": cohort,
            "experiment": exp,
            "groups": len(gg),
            "zero_groups": sum(
                g["candidate_count"] == 0 for g in gg
            ),
            "top5_returned": len(rr),
            "top5_coverage_pct": (
                round(len(rr) / (len(gg) * 5) * 100, 2)
                if gg else None
            ),
            "weak_single_keyword_count": (
                sum(weak_values)
                if weak_values else None
            ),
            "keyword_only": lanes["KEYWORD_ONLY"],
            "topic_only": lanes["TOPIC_ONLY"],
            "both": lanes["BOTH"]
        }

        metrics.append(metric)

with (out / "cohort_lane_metrics.csv").open(
    "w", newline="", encoding="utf-8-sig"
) as f:

    writer = csv.DictWriter(
        f,
        fieldnames=list(metrics[0])
    )

    writer.writeheader()
    writer.writerows(metrics)


print("\n=== TOPIC 보유 작품의 매체 간 TOP5 ===")

for m in metrics:

    if m["cohort"] == "WITH_TOPIC":
        print(json.dumps(m, ensure_ascii=False))


print("\n=== TOPIC 미보유 작품의 매체 간 TOP5 ===")

for m in metrics:

    if m["cohort"] == "WITHOUT_TOPIC":
        print(json.dumps(m, ensure_ascii=False))


# 직접적인 정책 비교

sets = defaultdict(set)

for r in results:

    if r["rank"] <= 5:
        sets[
            r["experiment"],
            r["seed_id"],
            r["content_type"]
        ].add(r["content_id"])

pairs = [
    ("V11_KEYWORD", "V11_RRF"),
    ("V11_KEYWORD", "V11B_KEYWORD"),
    ("V11B_KEYWORD", "V11B_RRF"),
    ("V11_RRF", "V11B_RRF")
]

print("\n=== TOP5 Jaccard 비교 ===")

for a, b in pairs:

    values = []

    for sid, s in seeds.items():

        for media in ("movie", "tv", "book"):

            if media == s["media"]:
                continue

            aa = sets[a, sid, media]
            bb = sets[b, sid, media]

            if aa | bb:
                values.append(
                    len(aa & bb) / len(aa | bb)
                )

    print(
        a, "vs", b,
        round(mean(values), 4)
        if values else None
    )


# 사람이 판단하기 쉬운 작품의 추천 결과

names = {
    "기생충",
    "남한산성",
    "고지전",
    "택시운전사",
    "버닝",
    "비밀의 숲",
    "오징어 게임",
    "미생",
    "나의 아저씨",
    "채식주의자",
    "82년생 김지영",
    "동물농장",
    "1984"
}

print("\n=== 주요 작품별 TOP3 추천 비교 ===")

selected = [
    s for s in seeds.values()
    if s["title"] in names
]

if not selected:
    selected = list(seeds.values())[:3]

for s in selected:

    print(
        "\nSEED:",
        s["title"],
        s["media"],
        "keywords=", s["keyword_count"],
        "topics=", s["topic_count"]
    )

    for exp in (
        "V1_CANDIDATE",
        "V11_KEYWORD",
        "V11B_KEYWORD",
        "V11B_RRF"
    ):

        print("\n", exp)

        rr = [
            r for r in results
            if r["seed_id"] == s["seed_id"]
            and r["experiment"] == exp
            and r["rank"] <= 3
            and r["source_media"] != r["content_type"]
        ]

        for r in rr:

            print(
                r["content_type"],
                r["rank"],
                r["title"],
                "keyword_rank=", r["keyword_rank"],
                "topic_rank=", r["topic_rank"]
            )

            print("  keyword:", r["reasons"])
            print("  topic:", r["topic_reasons"])


# 토픽만으로 새롭게 발견한 후보

print("\n=== 토픽 단독 신규 추천 예시 ===")

examples = [
    r for r in results
    if r["experiment"] == "V11B_RRF"
    and r["rank"] <= 5
    and r["keyword_rank"] is None
    and r["topic_rank"] is not None
    and r["source_media"] != r["content_type"]
]

print("TOP5 토픽 단독 후보:", len(examples))

for r in examples[:15]:

    print(
        "\n", r["seed_title"],
        "→", r["title"],
        r["content_type"]
    )

    print(r["topic_reasons"])

