# Build the book v2 increment corpus: P13 topics with finished v2 book topics swapped in (PASSED core_theme/motif/event),
# inherited by work-group members; new topic ids from 900,000,000, kept stable via --prev-idmap. Files only.

from __future__ import annotations

import csv
import hashlib
import json
import argparse
from collections import Counter, defaultdict
from pathlib import Path

from topic_priority import build_features as bf

RUNS_ORDER = ["selective_v4", "expansion_v4", "rerun_v41"]   # 뒤가 우선
ID_BASE = 900_000_000
KEEP_FACETS = {"core_theme", "motif", "event"}


def sha(p: Path):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def src_type(s: str):
    if s.startswith("wikipedia"):
        return "wikipedia"
    if s.startswith("edition:"):
        return "description"      # 같은 작품 다른 판본의 소개글
    return s


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--runs-root", type=Path, required=True, help="book v2 runs folder (selective_v4, expansion_v4, rerun_v41)")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--prev-idmap", type=Path, help="topic_id_map.csv of the previous increment (keeps topic ids)")
    args = p.parse_args()
    SRC, OUT = args.runs_root, args.out
    OUT.mkdir(parents=True, exist_ok=True)
    snap, merged = {}, {}
    for run in RUNS_ORDER:
        dirs = [d for d in (SRC / run).iterdir() if d.is_dir()]
        done = [d for d in dirs if (d / "validation.json").exists()]
        snap[run] = {"dirs": len(dirs), "finished": len(done), "not_finished": len(dirs) - len(done)}
        for d in done:
            merged[int(d.name)] = (run, d)
    p13 = json.loads(bf.DEFAULTS["topics"].read_text())
    p13_book = {int(t["content_id"]) for t in p13 if t["content_type"] == "book"}

    db = bf.RODB()
    wg = {int(c): int(r) for c, r in db.q(
        "work_group_v2", "SELECT content_id, representative_content_id FROM book_ingestion.work_group_v2 "
        "WHERE content_id = ANY(%s) OR representative_content_id = ANY(%s)",
        (sorted(p13_book | set(merged)), sorted(merged)))}
    db.close()

    files = []
    status = Counter()
    excluded = Counter()
    v2_topics = defaultdict(list)          # content_id → 토픽 원본 목록
    audit = {}
    for cid in sorted(merged):
        run, d = merged[cid]
        v = json.loads((d / "validation.json").read_text())
        a = json.loads((d / "input_audit.json").read_text()) if (d / "input_audit.json").exists() else {}
        if a.get("wiki_chars") is None and (d / "request.json").exists():
            u = json.loads((d / "request.json").read_text())["messages"][-1]["content"]
            j = json.loads(u[u.index("{"):])
            a["wiki_chars"] = sum(len(p.get("text", "") if isinstance(p, dict) else str(p))
                                  for p in (j.get("wiki_paragraphs") or []))
        audit[cid] = a
        files.append({"run": run, "content_id": cid, "validation_sha256": sha(d / "validation.json")})
        for t in v["topics"]:
            status[t["status"]] += 1
            tp = t["topic"]
            if t["status"] != "PASSED":
                excluded[t["status"]] += 1
                continue
            if tp.get("facet") not in KEEP_FACETS:
                excluded[f"facet_{tp.get('facet')}"] += 1
                continue
            v2_topics[cid].append({"run": run, "index": t["index"], "valid_n": t.get("valid_direct_evidence", 0), **tp})

    # 상속
    rest = p13_book - set(merged)
    inherit = {c: wg[c] for c in rest if wg.get(c) in merged and wg[c] != c}
    outside_members = sorted(c for c, r in wg.items() if r in merged and c != r and c not in p13_book)

    def topic_dict(tid, cid, tp, a):
        evs = []
        for i, e in enumerate(tp.get("direct_evidence") or []):
            evs.append({"evidence_id": i + 1, "source_type": src_type(e["source"]), "role": "direct",
                        "quote": e["quote"], "exact_quote": True, "quote_valid": i < tp["valid_n"]})
        return {
            "topic_id": tid, "content_id": cid, "content_type": "book", "release_id": -cid, "run_id": -1,
            "release_version": "book-topic-v2", "original_name": tp["name"], "normalized_name": tp["name"],
            "context_text": tp["context"], "topic_type": tp["kind"], "evidence_level": tp["evidence_level"],
            "confidence": tp["confidence"], "semantic_review_status": "NOT_REVIEWED",
            "anchor_concepts": [{"original_name": x, "normalized_name": x, "mapping_status": "V2",
                                 "relation_status": "V2"} for x in tp.get("anchor_concepts") or []],
            "source_keywords": [{"keyword_index": k} for k in tp.get("keyword_support") or []],
            "facet": tp.get("facet"), "salience": tp.get("salience"),
            "concept_support": tp.get("concept_support") or [],
            "file_evidence": evs,
            "file_release_input": {"description_chars": a.get("description_chars"), "wiki_chars": a.get("wiki_chars"),
                                   "toc_chars": a.get("toc_chars"), "n_keywords": a.get("keywords_used")},
            "v2_source": {"run": tp["run"], "index": tp["index"]},
        }

    new, idmap = [], []
    seq = 0
    # 이전 증분의 id 를 그대로 쓴다 (키: 작품, 원본 작품, run, index). 새 토픽만 새 번호.
    prev = {}
    if args.prev_idmap:
        with args.prev_idmap.open() as f:
            for r in csv.DictReader(f):
                prev[(int(r["content_id"]), int(r["source_content_id"]), r["source_run"], int(r["source_index"]))] = int(r["new_topic_id"])
        seq = max(prev.values()) - ID_BASE + 1 if prev else 0

    def next_id(key):
        nonlocal seq
        if key in prev:
            return prev[key]
        tid = ID_BASE + seq; seq += 1
        return tid
    for cid in sorted(v2_topics):
        for tp in sorted(v2_topics[cid], key=lambda x: x["index"]):
            tid = next_id((cid, cid, tp["run"], tp["index"]))
            new.append(topic_dict(tid, cid, tp, audit[cid]))
            idmap.append((tid, cid, cid, tp["run"], tp["index"], False))
    for cid in sorted(inherit):
        rep = inherit[cid]
        for tp in sorted(v2_topics.get(rep, []), key=lambda x: x["index"]):
            tid = next_id((cid, rep, tp["run"], tp["index"]))
            new.append(topic_dict(tid, cid, tp, audit[rep]))
            idmap.append((tid, cid, rep, tp["run"], tp["index"], True))

    has_v2 = {t["content_id"] for t in new}
    candidates = (p13_book & set(merged)) | set(inherit)
    # v2 에 포함 토픽이 하나도 없는 책은 대체하지 않고 v1 을 유지한다 (작품이 코퍼스에서 사라지지 않게)
    replaced_no_v2 = sorted(c for c in candidates if c not in has_v2)
    replaced = candidates & has_v2
    kept = [t for t in p13 if not (t["content_type"] == "book" and int(t["content_id"]) in replaced)]
    removed_v1 = [int(t["topic_id"]) for t in p13 if t["content_type"] == "book" and int(t["content_id"]) in replaced]
    corpus = sorted(kept + new, key=lambda t: int(t["topic_id"]))
    (OUT / "topics_book_v2.json").write_text(json.dumps(corpus, ensure_ascii=False))
    (OUT / "new_topics.json").write_text(json.dumps(new, ensure_ascii=False))
    with open(OUT / "topic_id_map.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["new_topic_id", "content_id", "source_content_id", "source_run", "source_index", "inherited"])
        w.writerows(idmap)
    (OUT / "removed_v1_topic_ids.json").write_text(json.dumps(sorted(removed_v1)))
    (OUT / "source_snapshot.json").write_text(json.dumps({"runs": snap, "files": files}, ensure_ascii=False, indent=0))
    expansion_new = sorted(c for c in merged if c not in p13_book)
    rep = {
        "source_snapshot": snap, "works_with_v2_output": len(merged),
        "topic_status_all": dict(status), "excluded": dict(excluded),
        "v2_topics_included_direct": sum(1 for x in idmap if not x[5]),
        "v2_topics_inherited": sum(1 for x in idmap if x[5]),
        "p13_books": len(p13_book), "p13_books_replaced_direct": len(p13_book & set(merged)),
        "p13_books_replaced_by_inheritance": len(inherit), "p13_books_keep_v1": len(p13_book - replaced),
        "books_with_zero_v2_topics_kept_v1": len(replaced_no_v2), "zero_v2_ids": replaced_no_v2,
        "p13_books_replaced_total": len(replaced),
        "new_books_not_in_p13 (expansion)": len(expansion_new),
        "new_books_with_topics": sum(1 for c in expansion_new if v2_topics.get(c)),
        "group_members_outside_p13_not_added": len(outside_members),
        "v1_topics_deactivated": len(removed_v1),
        "corpus_topics": len(corpus), "corpus_works": len({int(t["content_id"]) for t in corpus}),
        "corpus_by_type": dict(Counter(t["content_type"] for t in corpus)),
        "id_space": f"{ID_BASE}..{ID_BASE + seq - 1}", "p13_max_topic_id": max(int(t["topic_id"]) for t in p13),
        "topics_sha256": sha(OUT / "topics_book_v2.json"),
    }
    (OUT / "input_report.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1))
    print(json.dumps(rep, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
