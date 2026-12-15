import csv
import sys
import json
from pathlib import Path
from collections import defaultdict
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

seeds = [
    r for r in rows
    if r["record_type"] == "seed"
]

groups = [
    r for r in rows
    if r["record_type"] == "group"
]

results = [
    r for r in rows
    if r["record_type"] == "result"
]

assert len(seeds) == 30
assert len(groups) == 30 * 3 * 6

assert manifest["validation_passed"]

experiments = [
    "A_COMBINED",
    "V1_CANDIDATE",
    "V11_KEYWORD",
    "V11_RRF",
    "V11B_KEYWORD",
    "V11B_RRF"
]

def avg(values):
    values = list(values)
    return round(mean(values), 4) if values else None

def pct(n, d):
    return round(n / d * 100, 2) if d else None

def save_json(name, data):
    (out / name).write_text(
        json.dumps(data, ensure_ascii=False, indent=2)
    )

def save_csv(name, data):
    if not data:
        return

    fields = list(dict.fromkeys(
        k for r in data for k in r
    ))

    with (out / name).open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()

        for r in data:
            writer.writerow({
                k: json.dumps(v, ensure_ascii=False)
                if isinstance(v, (list, dict)) else v
                for k, v in r.items()
            })

save_json("manifest.json", manifest)
save_csv("seeds.csv", seeds)
save_csv("candidate_counts.csv", groups)
save_csv("ranking_top20.csv", results)

metrics = []

for exp in experiments:

    for scope in ("ALL", "CROSS_MEDIA"):

        gg = [
            g for g in groups
            if g["experiment"] == exp
            and (
                scope == "ALL"
                or g["source_media"] != g["target_media"]
            )
        ]

        for k in (3, 5, 20):

            rr = [
                r for r in results
                if r["experiment"] == exp
                and r["rank"] <= k
                and (
                    scope == "ALL"
                    or r["source_media"] != r["content_type"]
                )
            ]

            keyword_supported = [
                r for r in rr
                if r["contribution_count"] > 0
            ]

            metrics.append({
                "experiment": exp,
                "scope": scope,
                "k": k,
                "groups": len(gg),

                "zero_candidate_groups": sum(
                    g["candidate_count"] == 0
                    for g in gg
                ),

                "avg_candidate_count": avg(
                    g["candidate_count"]
                    for g in gg
                ),

                "returned": len(rr),

                "slot_coverage_pct": pct(
                    len(rr), len(gg) * k
                ),

                "hub_only_pct": pct(
                    sum(r["hub_only"] for r in rr),
                    len(rr)
                ),

                "avg_source_concepts": avg(
                    r["src_count"]
                    for r in keyword_supported
                ),

                "avg_target_concepts": avg(
                    r["dst_count"]
                    for r in keyword_supported
                ),

                "cross_media_pct": pct(
                    sum(
                        r["source_media"] != r["content_type"]
                        for r in rr
                    ),
                    len(rr)
                ),

                "topic_supported_pct": pct(
                    sum(r["topic_rank"] is not None for r in rr),
                    len(rr)
                ),

                "both_lanes_pct": pct(
                    sum(
                        r["topic_rank"] is not None
                        and r["keyword_rank"] is not None
                        for r in rr
                    ),
                    len(rr)
                )
            })

save_csv("metrics.csv", metrics)


# 매체별 후보 확보율

media_metrics = []

for exp in experiments:
    for media in ("movie", "tv", "book"):

        gg = [
            g for g in groups
            if g["experiment"] == exp
            and g["target_media"] == media
        ]

        for k in (3, 4, 5, 10, 20):

            media_metrics.append({
                "experiment": exp,
                "target_media": media,
                "k": k,

                "groups": len(gg),

                "groups_with_k_candidates": sum(
                    g["candidate_count"] >= k
                    for g in gg
                ),

                "avg_candidates": avg(
                    g["candidate_count"]
                    for g in gg
                )
            })

save_csv("media_coverage.csv", media_metrics)


# 동일 시드 / 매체 / K의 추천 결과 겹침

sets = defaultdict(set)

for r in results:
    for k in (3, 5, 20):
        if r["rank"] <= k:
            sets[
                r["experiment"],
                r["seed_id"],
                r["content_type"],
                k
            ].add(r["content_id"])

overlaps = []

for g in groups:

    if g["experiment"] != "V1_CANDIDATE":
        continue

    sid = g["seed_id"]
    media = g["target_media"]

    for exp in (
        "V11_KEYWORD",
        "V11_RRF",
        "V11B_KEYWORD",
        "V11B_RRF"
    ):
        for k in (3, 5, 20):

            a = sets["V1_CANDIDATE", sid, media, k]
            b = sets[exp, sid, media, k]

            overlaps.append({
                "seed_id": sid,
                "seed_title": g["seed_title"],
                "target_media": media,
                "experiment": exp,
                "k": k,
                "overlap_count": len(a & b),
                "jaccard": (
                    round(len(a & b) / len(a | b), 4)
                    if a | b else None
                )
            })

save_csv("overlap.csv", overlaps)


# 관찰 대상 개념이 실제 상위 근거로 등장하는지 확인

watchlist = [
    "가족",
    "문신",
    "통속",
    "비련의여인",
    "비극적사랑",
    "gay romance",
    "질문",
    "중국",
    "프랑스",
    "빈부격차",
    "복수",
    "revenge"
]

watch_hits = []

for r in results:

    if r["rank"] > 5:
        continue

    reasons = " | ".join(r.get("reasons") or [])

    for label in watchlist:

        if label.casefold() in reasons.casefold():

            watch_hits.append({
                "experiment": r["experiment"],
                "seed_title": r["seed_title"],
                "target_media": r["content_type"],
                "title": r["title"],
                "rank": r["rank"],
                "observed_label": label,
                "evidence": reasons
            })

save_csv("watchlist_hits.csv", watch_hits)


print("=== 평가 시드 ===")

for s in seeds:
    print(
        s["seed_id"],
        s["media"],
        s["title"],
        "keywords=", s["keyword_count"],
        "topics=", s["topic_count"]
    )

print("\n=== 실험 manifest ===")
print(json.dumps(manifest, ensure_ascii=False, indent=2))

print("\n=== TOP 5 매체 간 추천 비교 ===")

for m in metrics:
    if m["scope"] == "CROSS_MEDIA" and m["k"] == 5:
        print(json.dumps(m, ensure_ascii=False))

print("\n=== 매체별 TOP 3 후보 확보 ===")

for m in media_metrics:
    if m["k"] == 3:
        print(json.dumps(m, ensure_ascii=False))

print("\n=== V1 대비 TOP 5 겹침 ===")

for exp in (
        "V11_KEYWORD",
        "V11_RRF",
        "V11B_KEYWORD",
        "V11B_RRF"
    ):

    values = [
        r["jaccard"] for r in overlaps
        if r["experiment"] == exp
        and r["k"] == 5
        and r["jaccard"] is not None
    ]

    print(exp, "mean Jaccard:", avg(values))


print("\n=== 상위 추천 예시 ===")

sample_seeds = [
    s for s in seeds
    if "기생충" in s["title"]
]

if not sample_seeds:
    sample_seeds = seeds[:2]

for s in sample_seeds:

    print("\nSEED:", s["title"])

    for exp in experiments[1:]:

        print("\n", exp)

        for r in results:

            if (
                r["seed_id"] == s["seed_id"]
                and r["experiment"] == exp
                and r["rank"] <= 3
                and r["source_media"] != r["content_type"]
            ):

                print(
                    r["content_type"],
                    r["rank"],
                    r["title"],
                    "score=", round(r["score"], 5)
                )

                print("  keyword:", r["reasons"])
                print("  topic:", r["topic_reasons"])

print("\n=== 저장 완료 ===")

for p in sorted(out.iterdir()):
    print(p.name, p.stat().st_size)

