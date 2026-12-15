"""영화·드라마 ↔ 원작 도서 매칭 v2 (규칙 기반, 읽기 전용).

배경: original_story 131건 중 represents_work 로 도서와 이어진 것은 7건뿐이다.
나머지는 서비스에서 원작 제목만 보이고 도서 설명으로 이어지지 않는다.

입력 신호
- S1 KMDb 원작자: content_entity.link_role='original_author' (영화 → 인물, 한국어 이름)
- S2 KMDb 원작 제목: book_ingestion.book_original_source_v2.original_title
- S3 TMDB 원작 크레딧: credits.crew.job in (Novel, Book, Original Story, Short Story, Comic Book, Graphic Novel)
- S4 도서 쪽 원작 분류: book_service_scope_v1.has_original (YES24 '영화와 드라마 원작')
- 도서 저자: 대표판본 contributors (한국어 표기)

판정 등급
- A_AUTO: 원작자 이름 일치 + 제목 일치(정확 또는 포함, 3자 이상)
- B_REVIEW: 원작자 이름 일치 + KMDb 원작 제목 = 도서 제목 (제목이 다른 단편집 수록작 등, 검토 필요)
- C_REVIEW: 제목 정확 일치 + (TMDB 원작 크레딧 또는 KMDb 원작자 존재) + 도서 원작 분류
같은 영화가 서로 다른 작품 그룹 2개 이상에 걸리면 HOLD_AMBIGUOUS.
여러 권·판본은 작품 그룹 대표 1권으로 모은다 (도서 v2 와 같은 그룹 규칙).

DB 에는 쓰지 않는다. 결과는 --out 아래 CSV/JSON 으로만 저장한다.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from build_relations.enrichment_book_v2.input_builder import load_dsn  # noqa: E402

RULE_VERSION = "original-work-match-v2.2"
TMDB_JOBS = ("Novel", "Book", "Original Story", "Short Story", "Comic Book", "Graphic Novel", "Story")


def nkey(text: str | None) -> str:
    return re.sub(r"[^가-힣a-z0-9]", "", (text or "").lower())


def core_title(title: str | None) -> str:
    t = re.split(r"[=:(\[]", title or "")[0]
    t = re.sub(r"\s*\d+\s*(권|부|편)?\s*$", "", t.strip())       # 끝의 권수 제거
    t = re.sub(r"\s*(상|하|上|下|중|전편|후편)\s*$", "", t)
    return nkey(t)


def title_relation(bt: str, mt: str) -> str | None:
    if not bt or not mt:
        return None
    if bt == mt:
        return "exact"
    short, long_ = sorted((bt, mt), key=len)
    if len(short) >= 3 and short in long_:
        return "contains"
    return None


SQL_MOVIE_AUTHORS = """
SELECT ce.content_id, c.content_type, c.title, c.original_title, c.release_year, e.entity_name
FROM public.content_entity ce
JOIN public.entity e USING (entity_id)
JOIN public.content c USING (content_id)
WHERE ce.link_role = 'original_author' AND c.merge_status = 'ACTIVE'
"""

SQL_KMDB_ORIGINAL = """
SELECT s.film_id AS content_id, s.original_title, s.original_type, s.source_status
FROM book_ingestion.book_original_source_v2 s
WHERE s.film_id IS NOT NULL AND s.book_matching_eligible
"""

SQL_TMDB_CREDITS = """
SELECT sm.content_id, c.content_type, c.title, c.original_title, c.release_year,
       cr->>'job' AS job, cr->>'name' AS name
FROM public.content_source_map sm
JOIN public.content c ON c.content_id = sm.content_id AND c.merge_status = 'ACTIVE'
JOIN public.raw_tmdb_movie r ON r.tmdb_id::text = sm.source_id::text
CROSS JOIN LATERAL jsonb_array_elements(r.raw_payload->'credits'->'crew') cr
WHERE sm.source_name = 'tmdb_movie' AND cr->>'job' = ANY(%s)
"""

SQL_EXISTING = """
SELECT ce.content_id, ce.entity_id, ce.link_role
FROM public.content_entity ce
WHERE ce.link_role IN ('original_story', 'represents_work')
"""

SQL_BOOKS = """
WITH a AS (
    SELECT c.content_id, c.title, c.original_title, c.normalized_title,
           be.contributors, es.metadata->>'volume' AS vol,
           length(coalesce(be.description,'')) + length(coalesce(es.metadata->>'table_of_contents','')) AS info_chars,
           s.has_original, s.service_status, s.classification,
           (SELECT min(x->>'name') FROM jsonb_array_elements(be.contributors) x WHERE x->>'role' = 'author') AS au
    FROM public.content c
    JOIN public.book_edition be ON be.content_id = c.content_id AND be.is_representative
    LEFT JOIN book_ingestion.edition_state es USING (book_edition_id)
    LEFT JOIN public.book_service_scope_v1 s ON s.content_id = c.content_id
    WHERE c.content_type = 'book' AND c.merge_status = 'ACTIVE'
),
k1 AS (SELECT content_id, 'T:' || md5(normalized_title || '|' || au) AS gk FROM a
       WHERE au IS NOT NULL AND (normalized_title, au) IN
             (SELECT normalized_title, au FROM a WHERE au IS NOT NULL GROUP BY 1, 2 HAVING count(*) > 1)),
k2 AS (SELECT unnest(content_ids) AS content_id, 'W:' || left(weak_key, 32) AS gk FROM book_ingestion.v_possible_same_work),
keys AS (SELECT content_id, min(gk) AS gk FROM (SELECT * FROM k1 UNION ALL SELECT * FROM k2) u GROUP BY 1)
SELECT a.*, k.gk AS group_key FROM a LEFT JOIN keys k USING (content_id)
"""


def vol_num(v):
    d = re.sub(r"[^0-9]", "", v or "")
    return int(d) if d else 10**6


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env-file", type=Path, default=ROOT / ".env")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    with psycopg.connect(load_dsn(args.env_file), row_factory=dict_row) as conn:
        conn.read_only = True
        movie_authors = conn.execute(SQL_MOVIE_AUTHORS).fetchall()
        kmdb = conn.execute(SQL_KMDB_ORIGINAL).fetchall()
        tmdb = conn.execute(SQL_TMDB_CREDITS, (list(TMDB_JOBS),)).fetchall()
        existing = conn.execute(SQL_EXISTING).fetchall()
        original_story_movies = {r["content_id"] for r in existing if r["link_role"] == "original_story"}
        books = conn.execute(SQL_BOOKS).fetchall()
        movies = {r["content_id"]: r for r in conn.execute(
            "SELECT content_id, content_type, title, original_title, release_year FROM public.content "
            "WHERE content_type IN ('movie','tv') AND merge_status='ACTIVE'").fetchall()}

    # ---------------- 도서 색인
    group_of, groups = {}, defaultdict(list)
    by_author, by_title = defaultdict(set), defaultdict(set)
    for b in books:
        gk = b["group_key"] or f"S:{b['content_id']}"
        group_of[b["content_id"]] = gk
        groups[gk].append(b)
        b["core"] = core_title(b["title"])
        b["core_orig"] = core_title(b["original_title"])
        for x in b["contributors"] or []:
            if isinstance(x, dict) and len(nkey(x.get("name"))) >= 2:
                by_author[nkey(x["name"])].add(b["content_id"])
        if b["core"]:
            by_title[b["core"]].add(b["content_id"])
    book = {b["content_id"]: b for b in books}
    group_rep = {}
    for gk, ms in groups.items():
        ms.sort(key=lambda m: (vol_num(m["vol"]), -(m["info_chars"] or 0), m["content_id"]))
        group_rep[gk] = ms[0]["content_id"]

    # ---------------- 영화 신호
    sig = defaultdict(lambda: {"authors": set(), "kmdb_titles": set(), "tmdb_credits": []})
    for r in movie_authors:
        sig[r["content_id"]]["authors"].add(nkey(r["entity_name"]))
    for r in kmdb:
        if r["content_id"] in movies:
            sig[r["content_id"]]["kmdb_titles"].add(core_title(r["original_title"]))
    for r in tmdb:
        sig[r["content_id"]]["tmdb_credits"].append(f"{r['job']}:{r['name']}")
    existing_rw = {(r["content_id"]) for r in existing if r["link_role"] == "represents_work"}

    # ---------------- 후보 생성
    cands = []
    for mid, s in sig.items():
        m = movies.get(mid)
        if not m:
            continue
        mt = core_title(m["title"])
        mot = core_title(m["original_title"])
        pool = defaultdict(lambda: {"author": False, "title": None, "kmdb_title": False})
        for a in s["authors"]:
            for bid in by_author.get(a, ()):
                pool[bid]["author"] = True
        for bid in by_title.get(mt, ()):
            pool[bid]
        for kt in s["kmdb_titles"]:
            for bid in by_title.get(kt, ()):
                pool[bid]["kmdb_title"] = True
        for bid, p in pool.items():
            b = book[bid]
            rel = title_relation(b["core"], mt) or (title_relation(b["core_orig"], mot) if mot else None)
            p["title"] = rel
            if p["author"] and rel:
                grade = "A_AUTO"
            elif p["author"] and p["kmdb_title"]:
                grade = "B_REVIEW"
            elif rel == "exact" and b["has_original"] and (s["tmdb_credits"] or s["authors"]):
                grade = "C_REVIEW"
            else:
                # v2.0 의 D_REVIEW(원작자 일치 + 원작 분류, 제목 다름)는 표본 10건 중 대부분이
                # 같은 작가의 다른 책이어서 v2.1 에서 제외했다.
                continue
            gk = group_of[bid]
            cands.append({
                "movie_id": mid, "movie_type": m["content_type"], "movie_title": m["title"],
                "movie_year": m["release_year"], "book_id": bid, "book_title": b["title"],
                "book_group": gk, "group_rep_book_id": group_rep[gk], "grade": grade,
                "author_match": p["author"], "title_match": rel, "kmdb_title_match": p["kmdb_title"],
                "book_has_original_flag": bool(b["has_original"]), "book_service_status": b["service_status"],
                "tmdb_credits": "; ".join(s["tmdb_credits"][:3]),
            })

    # ---------------- 영화별 판정: 등급이 가장 높은 후보의 작품 그룹이 유일해야 함
    order = {"A_AUTO": 0, "B_REVIEW": 1, "C_REVIEW": 2}
    per_movie = defaultdict(list)
    for c in cands:
        per_movie[c["movie_id"]].append(c)
    decisions = []
    for mid, cs in per_movie.items():
        best = min(order[c["grade"]] for c in cs)
        top = [c for c in cs if order[c["grade"]] == best]
        top_groups = {c["book_group"] for c in top}
        status = top[0]["grade"] if len(top_groups) == 1 else "HOLD_AMBIGUOUS"
        rep = top[0]["group_rep_book_id"] if len(top_groups) == 1 else None
        if status == "HOLD_AMBIGUOUS" and len({book[c["book_id"]]["core"] for c in top}) == 1:
            # 그룹 키로 묶이지 않았지만 핵심 제목이 모두 같으면 같은 작품의 판본·권으로 본다.
            # 대표: 원작 분류 → 가장 앞 권 → 정보량. 사람이 확인하도록 별도 등급으로 남긴다.
            pick = sorted(top, key=lambda c: (not book[c["book_id"]]["has_original"],
                                              vol_num(book[c["book_id"]]["vol"]),
                                              -(book[c["book_id"]]["info_chars"] or 0), c["book_id"]))[0]
            status, rep = "E_REVIEW_EDITIONS", pick["book_id"]
        decisions.append({
            "movie_id": mid, "movie_type": top[0]["movie_type"], "movie_title": top[0]["movie_title"],
            "movie_year": top[0]["movie_year"], "decision": status, "book_id": rep,
            "book_title": book[rep]["title"] if rep else None,
            "book_service_status": book[rep]["service_status"] if rep else None,
            "n_candidate_groups": len(top_groups), "n_candidate_books": len({c['book_id'] for c in top}),
            "already_represents_work": mid in existing_rw,
            "has_original_story_node": mid in original_story_movies,
            "candidate_books": " | ".join(sorted({f"{c['book_id']}:{c['book_title']}" for c in top}))[:500],
            "rule_version": RULE_VERSION,
        })

    for name, rows in (("candidates.csv", cands), ("decisions.csv", decisions)):
        if rows:
            with open(args.out / name, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.DictWriter(f, fieldnames=list(rows[0]))
                w.writeheader()
                w.writerows(rows)

    summary = {
        "rule_version": RULE_VERSION,
        "movies_with_signals": len(sig),
        "movies_with_candidates": len(per_movie),
        "decisions": Counter(d["decision"] for d in decisions),
        "decisions_on_service_books": Counter(d["decision"] for d in decisions if d["book_service_status"] == "ON"),
        "fixes_title_only_nodes": sum(1 for d in decisions if d["book_id"] and d["has_original_story_node"]),
        "distinct_books_linked": len({d["book_id"] for d in decisions if d["book_id"]}),
        "by_movie_type": Counter((d["movie_type"], d["decision"]) .__str__() for d in decisions),
        "signals": {"kmdb_original_author_movies": len({r['content_id'] for r in movie_authors}),
                    "kmdb_original_title_movies": len({r['content_id'] for r in kmdb}),
                    "tmdb_credit_movies": len({r['content_id'] for r in tmdb}),
                    "books_flagged_original": sum(1 for b in books if b["has_original"])},
    }
    (args.out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1, default=list), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=1, default=list))


if __name__ == "__main__":
    main()
