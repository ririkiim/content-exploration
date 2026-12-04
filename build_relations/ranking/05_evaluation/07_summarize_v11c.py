import csv
import sys
import json
from pathlib import Path
from collections import defaultdict, Counter

out = Path(sys.argv[1])
records = defaultdict(list)

for line in (out / "results.jsonl").read_text().splitlines():
    if line.strip():
        r = json.loads(line)
        records[r["record_type"]].append(r)

manifest = records["manifest"][0]
seeds = records["seed"]
groups = records["group"]
results = records["result"]

assert manifest["validation_passed"]
assert len(seeds) == 30
assert len(groups) == 360

def save_csv(name, rows):
    if not rows:
        return

    fields = list(dict.fromkeys(
        k for r in rows for k in r
    ))

    with (out / name).open(
        "w", newline="", encoding="utf-8-sig"
    ) as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()

        for r in rows:
            w.writerow({
                k: json.dumps(v, ensure_ascii=False)
                if isinstance(v, (dict, list)) else v
                for k, v in r.items()
            })

(out / "manifest.json").write_text(
    json.dumps(manifest, ensure_ascii=False, indent=2)
)

for kind, name in [
    ("seed", "seeds.csv"),
    ("population", "media_population.csv"),
    ("book_mapping", "book_mapping.csv"),
    ("group", "candidate_counts.csv"),
    ("result", "ranking_top6.csv")
]:
    save_csv(name, records[kind])

print("=== manifest ===")
print(json.dumps(manifest, ensure_ascii=False, indent=2))

print("\n=== 시드 분포 ===")
print(dict(Counter(s["media"] for s in seeds)))

print("\n=== 매체별 모집단 ===")
for r in records["population"]:
    print(r)

metrics = []

for exp in sorted({g["experiment"] for g in groups}):
    for scope in ("ALL", "CROSS_MEDIA", "SAME_MEDIA"):

        def keep(r, target):
            same = r["source_media"] == r[target]
            return (
                scope == "ALL"
                or (scope == "CROSS_MEDIA" and not same)
                or (scope == "SAME_MEDIA" and same)
            )

        gg = [
            g for g in groups
            if g["experiment"] == exp
            and keep(g, "target_media")
        ]

        for k in (3, 4, 5, 6):
            rr = [
                r for r in results
                if r["experiment"] == exp
                and keep(r, "content_type")
                and r["rank"] <= k
            ]

            m = {
                "experiment": exp,
                "scope": scope,
                "k": k,
                "groups": len(gg),
                "zero_groups": sum(
                    g["candidate_count"] == 0 for g in gg
                ),
                "groups_with_k": sum(
                    g["candidate_count"] >= k for g in gg
                ),
                "coverage_pct": round(
                    len(rr) / (len(gg) * k) * 100, 2
                ),
                "topic_only": sum(
                    r["topic_rank"] is not None
                    and r["keyword_rank"] is None
                    for r in rr
                ),
                "both_lanes": sum(
                    r["topic_rank"] is not None
                    and r["keyword_rank"] is not None
                    for r in rr
                )
            }

            metrics.append(m)

save_csv("metrics.csv", metrics)

print("\n=== TOP 4 / TOP 6 비교 ===")
for m in metrics:
    if m["k"] in (4, 6):
        print(json.dumps(m, ensure_ascii=False))

print("\n=== 주요 작품 TOP 4 ===")

for r in results:
    if r["seed_title"] not in {
        "기생충", "미생", "비밀의 숲",
        "오징어 게임", "1984", "동물농장", "마션"
    }:
        continue

    if r["rank"] > 4:
        continue

    print(
        r["seed_title"],
        r["experiment"],
        r["content_type"],
        r["rank"],
        r["title"],
        round(r["score"], 5)
    )
    print("  keyword:", r["reasons"])
    print("  topic:", r["topic_reasons"])

print("\n=== 저장 완료 ===")
for p in sorted(out.iterdir()):
    print(p.name, p.stat().st_size)
