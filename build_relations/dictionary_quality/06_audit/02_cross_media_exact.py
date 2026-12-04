import csv
import sys
import json

from pathlib import Path
from collections import defaultdict
from itertools import combinations

out = Path(sys.argv[1])
media_types = ("movie", "tv", "book")
phases = ("BEFORE", "AFTER")

# 작품 -> 개념
memberships = {
    phase: {
        media: defaultdict(set)
        for media in media_types
    }
    for phase in phases
}

# 개념 -> 작품
inverted = {
    phase: {
        media: defaultdict(set)
        for media in media_types
    }
    for phase in phases
}

with (out / "membership.csv").open() as f:
    for r in csv.DictReader(f):
        phase = r["phase"]
        media = r["media"]
        cid = int(r["content_id"])
        concept = r["concept_id"]

        if media not in media_types:
            raise ValueError(f"Unknown media: {media}")

        memberships[phase][media][cid].add(concept)
        inverted[phase][media][concept].add(cid)

def neighbors(phase, source_media, target_media, cid):
    result = set()

    for concept in memberships[phase][source_media].get(cid, ()):
        result.update(
            inverted[phase][target_media].get(concept, ())
        )

    return result

counts = {
    phase: sum(
        len(concepts)
        for media in media_types
        for concepts in memberships[phase][media].values()
    )
    for phase in phases
}

print("=== 작품-개념 연결 수 ===")
print(counts)

summary = []

with (
    (out / "cross_media_pair_delta.csv").open("w") as f,
    (out / "content_delta.csv").open("w") as g
):
    writer = csv.writer(f)
    writer.writerow([
        "media_pair", "source_content_id",
        "target_content_id", "change"
    ])

    cw = csv.writer(g)
    cw.writerow([
        "media_pair", "source_content_id",
        "before", "after", "added", "lost"
    ])

    for ma, mb in combinations(media_types, 2):
        pair = f"{ma}-{mb}"

        ids = (
            set(memberships["BEFORE"][ma])
            | set(memberships["AFTER"][ma])
        )

        before_total = 0
        after_total = 0
        added_total = 0
        lost_total = 0
        preserved_total = 0

        print(f"\n=== {pair} 계산 ===", flush=True)

        for cid in sorted(ids):
            before = neighbors("BEFORE", ma, mb, cid)
            after = neighbors("AFTER", ma, mb, cid)

            added = after - before
            lost = before - after

            before_total += len(before)
            after_total += len(after)
            added_total += len(added)
            lost_total += len(lost)
            preserved_total += len(before & after)

            if added or lost:
                cw.writerow([
                    pair, cid,
                    len(before), len(after),
                    len(added), len(lost)
                ])

            writer.writerows(
                (pair, cid, target, "ADDED")
                for target in sorted(added)
            )

            writer.writerows(
                (pair, cid, target, "LOST")
                for target in sorted(lost)
            )

        assert before_total == preserved_total + lost_total
        assert after_total == preserved_total + added_total

        row = {
            "media_pair": pair,
            "before_unique_pairs": before_total,
            "after_unique_pairs": after_total,
            "added": added_total,
            "lost": lost_total,
            "preserved": preserved_total,
            "net_gain": added_total - lost_total,
            "growth_pct": round(
                100 * (after_total - before_total) / before_total,
                2
            ) if before_total else None
        }

        summary.append(row)
        print(json.dumps(row, ensure_ascii=False, indent=2))

result = {
    "release_id": "6e297fa368bc213d",
    "membership_counts": counts,
    "media_pairs": summary,
    "total_before": sum(
        r["before_unique_pairs"] for r in summary
    ),
    "total_after": sum(
        r["after_unique_pairs"] for r in summary
    ),
    "total_added": sum(r["added"] for r in summary),
    "total_lost": sum(r["lost"] for r in summary),
    "database_modified": False
}

(out / "cross_media_summary.json").write_text(
    json.dumps(result, ensure_ascii=False, indent=2)
)

print("\n=== 최종 결과 ===")
print(json.dumps(result, ensure_ascii=False, indent=2))

