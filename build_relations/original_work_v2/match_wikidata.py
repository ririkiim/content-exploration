"""위키데이터 P144(based on) 신호로 원작 도서 매칭을 보강한다 (읽기 전용).

- 영화 QID → P144/P1877 원작 작품 QID → 라벨(ko/en/별칭)과 저자(P50) 라벨.
- 도서 매칭: 원작 라벨의 핵심 제목 = 도서 핵심 제목, 그리고 저자 키 일치(성 기준).
  저자가 위키데이터에 없으면 제목 일치만으로 W_REVIEW.
- 작품 그룹 v2 로 같은 작품의 판본을 하나로 모아 대표 1권만 쓴다.
- 기존 로컬 적재(original-work-v1, v2)와 비교해 CONFIRM / NEW / CONFLICT 로 나눈다.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from build_relations.enrichment_book_v2.input_builder import load_dsn  # noqa: E402
from build_relations.enrichment_book_v2.work_groups import author_key, build_groups, core_title  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--wikidata", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--env-file", type=Path, default=ROOT / ".env")
    args = ap.parse_args()

    ents = {}
    for line in (args.wikidata / "entities.jsonl").open(encoding="utf-8"):
        d = json.loads(line)
        ents[d["qid"]] = d
    movie_qids = json.loads((args.wikidata / "movie_qids.json").read_text(encoding="utf-8"))

    with psycopg.connect(load_dsn(args.env_file), row_factory=dict_row) as conn:
        conn.read_only = True
        rows, groups, reps = build_groups(conn)
        scope = {r["content_id"]: r["service_status"] for r in conn.execute(
            "SELECT content_id, service_status FROM public.book_service_scope_v1").fetchall()}
        titles = {r["content_id"]: r["title"] for r in conn.execute(
            "SELECT content_id, title FROM public.content WHERE content_type IN ('movie','book')").fetchall()}
        linked = defaultdict(set)
        for r in conn.execute("""
            SELECT o.content_id AS movie_id, b.content_id AS book_id
            FROM public.content_entity o
            JOIN public.content_entity b ON b.entity_id = o.entity_id AND b.link_role = 'represents_work'
            WHERE o.link_role = 'original_story'""").fetchall():
            linked[r["movie_id"]].add(reps[r["book_id"]][0])

    by_core = defaultdict(list)
    for r in rows:
        if len(r["core"]) >= 2:
            by_core[r["core"]].append(r)

    def labels(e):
        out = set(e.get("labels", {}).values())
        for v in e.get("aliases", {}).values():
            out |= set(v)
        out |= set(e.get("sitelinks", {}).values())
        return {core_title(x) for x in out if x}

    out, stats = [], Counter()
    for m in movie_qids:
        me = ents.get(m["qid"]) or {}
        works = me.get("P144", []) + me.get("P1877", [])
        if not works:
            continue
        stats["movies_with_p144"] += 1
        for wq in works:
            we = ents.get(wq) or {}
            wl = labels(we)
            authors = set()
            for pq in we.get("P50", []) + (me.get("P1877", []) if wq in me.get("P1877", []) else []):
                pe = ents.get(pq) or {}
                for x in list(pe.get("labels", {}).values()) + [a for v in pe.get("aliases", {}).values() for a in v]:
                    authors.add(author_key(x))
            authors.discard("")
            cand_groups = defaultdict(list)
            for core in wl:
                for b in by_core.get(core, []):
                    if scope.get(b["content_id"]) != "ON":
                        continue
                    a_ok = bool(authors) and b["ak"] in authors
                    cand_groups[reps[b["content_id"]][0]].append((b, a_ok))
            if not cand_groups:
                stats["work_not_in_catalogue"] += 1
                out.append({"movie_id": m["content_id"], "movie_title": titles.get(m["content_id"]), "work_qid": wq,
                            "work_label": we.get("labels", {}).get("ko") or we.get("labels", {}).get("en"),
                            "kowiki": we.get("sitelinks", {}).get("kowiki"), "decision": "W_NO_BOOK",
                            "book_id": None, "book_title": None, "compare": "-"})
                continue
            with_author = {g: v for g, v in cand_groups.items() if any(a for _, a in v)}
            pool = with_author or cand_groups
            grade = "W_AUTO" if with_author else "W_REVIEW"
            if len(pool) > 1:
                grade = "W_HOLD_AMBIGUOUS"
            g = next(iter(pool))
            rep = reps[pool[g][0][0]["content_id"]][1] if grade != "W_HOLD_AMBIGUOUS" else None
            if rep is not None and scope.get(rep) != "ON":
                rep = next(b["content_id"] for b, _ in pool[g])
            have = linked.get(m["content_id"], set())
            compare = ("CONFIRM" if g in have else "CONFLICT" if have else "NEW") if rep else "-"
            stats[(grade, compare)] += 1
            out.append({"movie_id": m["content_id"], "movie_title": titles.get(m["content_id"]), "work_qid": wq,
                        "work_label": we.get("labels", {}).get("ko") or we.get("labels", {}).get("en"),
                        "kowiki": we.get("sitelinks", {}).get("kowiki"), "decision": grade,
                        "book_id": rep, "book_title": titles.get(rep), "compare": compare})

    args.out.mkdir(parents=True, exist_ok=True)
    with open(args.out / "wikidata_decisions.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(out[0]))
        w.writeheader()
        w.writerows(out)
    print(json.dumps({str(k): v for k, v in stats.items()}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
