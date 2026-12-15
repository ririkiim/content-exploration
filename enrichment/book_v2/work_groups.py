# Group editions, translations and volumes of the same book into works (core title + fuzzy author key).

from __future__ import annotations

import re
from collections import defaultdict

SQL = """
SELECT c.content_id, c.title, es.metadata->>'volume' AS vol, es.metadata->>'kdc_code' AS kdc,
       (SELECT x->>'name' FROM jsonb_array_elements(be.contributors) x WHERE x->>'role'='author' LIMIT 1) AS au,
       length(coalesce(be.description,'')) + length(coalesce(es.metadata->>'table_of_contents','')) AS info_chars,
       EXISTS (SELECT 1 FROM enrichment.active_topics t WHERE t.content_id = c.content_id) AS has_topic
FROM public.content c
JOIN public.book_edition be ON be.content_id = c.content_id AND be.is_representative
LEFT JOIN book_ingestion.edition_state es USING (book_edition_id)
WHERE c.content_type = 'book' AND c.merge_status = 'ACTIVE'
"""

MARKERS = ("미니북", "양장", "반양장", "완역본", "완역판", "초판본", "개정판", "개정증보판", "특별판", "한정판", "기념판",
           "한글판", "영문판", "영어원서", "원서", "큰글자도서", "큰글자책", "리커버", "보급판", "무선", "합본", "애장판",
           "소장판", "일러스트판", "에디션", "전자책", "오디오북", "세트", "출간", "주년")
LEAD_MARKER = re.compile(r"^\s*[\(\[]\s*(" + "|".join(MARKERS) + r")[^\)\]]*[\)\]]\s*")


def core_title(title: str | None) -> str:
    t = (title or "").strip()
    t = LEAD_MARKER.sub("", t)
    t = re.sub(r"^초판본\s*", "", t)
    t = re.split(r"\s*[:=]\s*|\s+-\s+|\s+/\s*", t)[0]
    while True:
        new = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]\s*$", "", t)            # 끝 괄호
        new = re.sub(r"\s*(" + "|".join(MARKERS) + r")\s*$", "", new)   # 끝 판형 표시
        new = re.sub(r"\s*(제\s*)?\d+\s*(권|부|편)?\s*$", "", new)        # 끝 권수
        new = re.sub(r"\s*(상|중|하|上|下)\s*$", "", new) if len(new) > 3 else new
        if new == t:
            break
        t = new
    return re.sub(r"[^가-힣a-z0-9]", "", t.lower())


def author_key(name: str | None) -> str:
    n = re.sub(r"\[[^\]]*\]|\([^\)]*\)", " ", name or "")
    n = re.sub(r"(?i)\b(writed|written|by|원작|지음|글|저)\b", " ", n)
    toks = [re.sub(r"[^가-힣a-z]", "", t.lower()) for t in re.split(r"[\s.,·]+", n)]
    toks = [t for t in toks if len(t) >= 2]
    return toks[-1] if toks else ""


def is_hangul(s: str) -> bool:
    return bool(s) and all("가" <= ch <= "힣" for ch in s)


def near(a: str, b: str) -> bool:
    if a == b:
        return True
    if len(a) != len(b) or len(a) < 3:
        return False
    return sum(x != y for x, y in zip(a, b)) == 1


class UF:
    def __init__(self):
        self.p = {}

    def find(self, x):
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[max(ra, rb)] = min(ra, rb)


def vol_num(v):
    d = re.sub(r"[^0-9]", "", v or "")
    return int(d) if d else 10**6


def build_groups(conn):
    rows = conn.execute(SQL).fetchall()
    rows = [dict(r) if not isinstance(r, dict) else r for r in rows]
    uf = UF()
    by_title = defaultdict(list)
    for r in rows:
        r["core"], r["ak"] = core_title(r["title"]), author_key(r["au"])
        uf.find(r["content_id"])
        if len(r["core"]) >= 3:
            by_title[r["core"]].append(r)
    for core, ms in by_title.items():
        if len(ms) < 2:
            continue
        clusters = []                                   # 한글 저자 키 묶음
        for m in ms:
            if not is_hangul(m["ak"]):
                continue
            for cl in clusters:
                if near(cl["key"], m["ak"]):
                    cl["ids"].append(m["content_id"])
                    break
            else:
                clusters.append({"key": m["ak"], "ids": [m["content_id"]]})
        for cl in clusters:
            for i in cl["ids"][1:]:
                uf.union(cl["ids"][0], i)
        latin = defaultdict(list)
        for m in ms:
            if m["ak"] and not is_hangul(m["ak"]):
                latin[m["ak"]].append(m["content_id"])
        for ids in latin.values():
            for i in ids[1:]:
                uf.union(ids[0], i)
        if len(clusters) == 1:                          # 한글 저자 묶음이 하나뿐이면 로마자·무저자 판본을 붙인다
            anchor = clusters[0]["ids"][0]
            for m in ms:
                if not is_hangul(m["ak"]):
                    uf.union(anchor, m["content_id"])
    for r in conn.execute("SELECT content_ids FROM book_ingestion.v_possible_same_work").fetchall():
        ids = r["content_ids"] if isinstance(r, dict) else r[0]
        for i in ids[1:]:
            uf.union(ids[0], i)
    groups = defaultdict(list)
    for r in rows:
        groups[uf.find(r["content_id"])].append(r)
    reps = {}
    for g, ms in groups.items():
        ms.sort(key=lambda m: (-(m["info_chars"] or 0) // 200, not m["has_topic"], vol_num(m["vol"]), m["content_id"]))
        for m in ms:
            reps[m["content_id"]] = (g, ms[0]["content_id"], len(ms))
    return rows, groups, reps
