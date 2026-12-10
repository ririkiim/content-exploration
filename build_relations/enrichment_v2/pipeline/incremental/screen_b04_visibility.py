import argparse
from pathlib import Path
from collections import Counter, defaultdict
from datetime import datetime, timezone
from dotenv import load_dotenv
import hashlib
import json
import os
import shutil
import tempfile
import psycopg

load_dotenv(dotenv_path=Path.cwd() / ".env")

parser = argparse.ArgumentParser()
parser.add_argument("--snapshot", required=True)
args = parser.parse_args()
SNAPSHOT = args.snapshot
VERSION = "service-risk-screening-v2"

base = Path(
    "data/enrichment/enrichment_v2/embeddings/topics"
) / SNAPSHOT / os.environ.get("B04_CANDIDATE_DIR", "service_topic_candidates_v1")

old = base / "risk_screening_v1"
out = base / "risk_screening_v2"

assert old.is_dir()
assert not out.exists(), "기존 v2 결과 보존"

manual = {
    (142766,144663): "VOLUME",
    (91138,91139): "SET",
    (88536,147317): "EDITION",
    (93322,146731): "EDITION",
    (93634,93687): "TRANSLATION",
    (88536,89739): "EDITION",
    (93687,94369): "EDITION",
    (94882,147698): "VOLUME",
    (90333,144505): "VOLUME",
    (128911,147781): "EDITION",
    (145564,147698): "VOLUME",
    (93322,93532): "EDITION",
    (93687,94278): "TRANSLATION"
}

manual = {
    tuple(sorted(k)): v for k,v in manual.items()
}

def read(p):
    return json.loads(p.read_text())

def rows(p):
    with p.open() as f:
        for line in f:
            yield json.loads(line)

def write_rows(p, data):
    with p.open("w") as f:
        for r in data:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

def sha(p):
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()

def wk(r):
    return tuple(sorted([
        int(r["content_a"]), int(r["content_b"])
    ]))

def tk(r):
    return int(r["topic_a"]), int(r["topic_b"])

print("=== 1. 기존 결과 무결성 확인 ===")

parent = read(old / "summary.json")

for name, digest in parent["output_sha256"].items():
    assert sha(old / name) == digest

ce_dir = base / "cross_encoder_v1"
ce_path = ce_dir / "scored_candidates.jsonl"
assert sha(ce_path) == read(ce_dir / "summary.json")["output_sha256"]

metadata = {
    int(r["content_id"]): r
    for r in rows(old / "metadata_snapshot.jsonl")
}

books = {
    cid for cid,r in metadata.items()
    if r["content_type"].lower() == "book"
}

scores = {
    tk(r): r["cross_encoder_score"]
    for r in rows(ce_path)
}

assert len(scores) == parent["candidate_count"]
assert len(manual) == 13

print("PASS")

print("\n=== 2. 도서 노출 정책 조회 ===")

groups = {}

with psycopg.connect(os.environ["ENRICHMENT_DB_DSN"]) as conn:
    with conn.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute("""
            SELECT content_id, representative_content_id,
                   group_type, group_key, is_visible
            FROM public.book_service_group_v2
            WHERE content_id = ANY(%s)
        """, (sorted(books),))
        for cid,rep,typ,key,visible in cur.fetchall():
            assert cid not in groups
            groups[cid] = dict(
                content_id=cid,
                representative_content_id=rep,
                group_type=typ,
                group_key=key,
                is_visible=visible
            )

hidden = {
    cid for cid,g in groups.items()
    if g["is_visible"] is False
}

print("숨김 도서:", len(hidden))
print("그룹 미확인:", len(books - groups.keys()))

print("\n=== 3. 기존 위험 판정에 최소 정책 추가 ===")

work = {}
work_counts = Counter()
manual_found = set()

for r in rows(old / "work_pair_risks.jsonl"):
    k = wk(r)
    assert k not in work
    before = r["decision"]
    reasons_before = list(r["hold_reasons"])
    reasons = []

    if hidden.intersection(k):
        reasons.append("CONTENT_NOT_VISIBLE")

    if k in manual:
        assert set(k) <= books
        reasons.append("KNOWN_PROJECT_OR_VERSION_RISK")
        manual_found.add(k)

    for reason in reasons:
        if reason not in r["hold_reasons"]:
            r["hold_reasons"].append(reason)

    if reasons:
        r["decision"] = "HOLD"

    r["rule_version"] = VERSION
    r["semantic_exploration_eligible"] = r["decision"] != "HOLD"

    if not reasons:
        assert r["decision"] == before
        assert r["hold_reasons"] == reasons_before
        work_counts["UNAFFECTED_IDENTICAL"] += 1

    assert not (
        before == "HOLD" and r["decision"] != "HOLD"
    )

    work_counts["NEW_HOLD"] += int(
        before != "HOLD" and r["decision"] == "HOLD"
    )

    work[k] = r

assert len(work) == parent["unique_work_pair_count"]
assert manual_found == set(manual) & set(work)

print(dict(work_counts))

print("\n=== 4. 토픽 쌍 판정 및 검증 ===")

stats = Counter()
media_stats = defaultdict(Counter)
regression = {(16760,17235),(16967,17415),(24853,24927)}
regression_pass = set()
seen = set()

def updated_topics():
    for r in rows(old / "topic_pair_risks.jsonl"):
        k = tk(r)
        assert k not in seen
        seen.add(k)

        pair = wk(r)
        w = work[pair]
        before = r["work_pair_decision"]
        eligible_before = r["semantic_exploration_eligible"]
        score = scores[k]

        r["work_pair_decision"] = w["decision"]
        r["work_pair_hold_reasons"] = w["hold_reasons"]
        r["semantic_exploration_eligible"] = (
            eligible_before
            and w["semantic_exploration_eligible"]
        )
        r["rule_version"] = VERSION

        eligible = r["semantic_exploration_eligible"]

        if not hidden.intersection(pair) and pair not in manual:
            assert before == r["work_pair_decision"]
            assert eligible_before == eligible
            stats["UNAFFECTED_IDENTICAL"] += 1

        if hidden.intersection(pair) or pair in manual:
            assert not eligible

        if k in regression:
            assert not eligible
            regression_pass.add(k)

        assert not r["relation_accepted"]
        assert not r["service_activated"]

        media = "-".join(sorted(
            metadata[c]["content_type"].lower() for c in pair
        ))

        for counter in (stats, media_stats[media]):
            counter["ALL"] += 1
            counter["HOLD"] += int(not eligible)
            counter["CE_PASS"] += int(score > -3)
            counter["CE_PASS_ELIGIBLE"] += int(score > -3 and eligible)
            counter["NEW_HOLD"] += int(eligible_before and not eligible)
            counter["NEW_HOLD_CE_PASS"] += int(
                eligible_before and not eligible and score > -3
            )

        yield r

with tempfile.TemporaryDirectory(dir=base, prefix=".risk_v2_") as tmp:
    stage = Path(tmp) / "result"
    stage.mkdir()

    shutil.copy2(
        old / "metadata_snapshot.jsonl",
        stage / "metadata_snapshot.jsonl"
    )

    write_rows(stage / "work_pair_risks.jsonl", work.values())
    write_rows(stage / "topic_pair_risks.jsonl", updated_topics())
    write_rows(stage / "book_group_snapshot.jsonl", groups.values())

    assert seen == set(scores)
    assert regression_pass == regression & seen

    policy = {
        "policy_version": "b04_book_same_work_manual_v1",
        "snapshot_id": SNAPSHOT,
        "judgment_basis": "LLM title-only duplicate-risk review",
        "confirmed_same_work": False,
        "borderline_excluded": [93307,94209],
        "pairs": [
            {
                "content_a": a,
                "content_b": b,
                "title_a": metadata.get(a, {}).get("title"),
                "title_b": metadata.get(b, {}).get("title"),
                "kind": kind
            }
            for (a,b),kind in sorted(manual.items())
        ]
    }

    (stage / "b04_book_same_work_manual_v1.json").write_text(
        json.dumps(policy,ensure_ascii=False,indent=2)
    )

    summary = dict(parent)
    summary.update({
        "rule_version": VERSION,
        "parent_rule_version": parent["rule_version"],
        "parent_summary_sha256": sha(old / "summary.json"),
        "runner_code_sha256": sha(Path(__file__)),
        "source_score_sha256": sha(ce_path),
        "visibility_snapshot_at": datetime.now(timezone.utc).isoformat(),
        "content_count": len(metadata),
        "content_count_note": "Current snapshot candidate content count",
        "hidden_book_count": len(hidden),
        "manual_work_pair_count": len(manual),
        "work_pair_decisions": dict(Counter(r["decision"] for r in work.values())),
        "topic_pair_decisions": {},
        "held_topic_pair_count": stats["HOLD"],
        "risk_eligible_topic_pair_count": stats["ALL"] - stats["HOLD"],
        "ce_pass_eligible_count": stats["CE_PASS_ELIGIBLE"],
        "validation": dict(stats),
        "media_validation": dict(media_stats),
        "regression_pass_count": len(regression_pass),
        "db_changed": False,
        "llm_api_called": False,
        "model_inference_performed": False
    })

    summary["topic_pair_decisions"] = dict(Counter(
        r["work_pair_decision"]
        for r in rows(stage / "topic_pair_risks.jsonl")
    ))

    summary["hold_reason_counts"] = dict(Counter(
        reason for r in work.values()
        for reason in r["hold_reasons"]
    ))

    summary["output_sha256"] = {
        p.name: sha(p) for p in stage.iterdir()
        if p.is_file()
    }

    (stage / "summary.json").write_text(
        json.dumps(summary,ensure_ascii=False,indent=2)
    )

    stage.rename(out)

print(dict(stats))

print("\n=== 5. 매체별 결과 ===")
for media,c in sorted(media_stats.items()):
    print(media, dict(c))

print("회귀 테스트:", len(regression_pass), "/", len(regression & seen), "PASS")
print("비대상 관계 판정 일치율: 100%")
print("기존 HOLD 해제: 0")
print("숨김 도서 적격 관계: 0")
print("수동 예외 적격 관계: 0")
print("저장:", out)
print("기존 v1 보존")
print("DB 변경 없음")
print("모델 실행 없음")
