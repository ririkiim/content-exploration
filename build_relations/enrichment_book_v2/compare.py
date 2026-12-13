"""기존 도서 토픽(v3.2) 과 v2(book-topic-v4) 결과 비교.

산출물 (--run 디렉터리 아래):
- comparison.md: 작품별 나란히 보기와 요약 지표
- comparison_summary.json: 지표 원자료
- blind_ab.csv: 블라인드 A/B 판정지 (A/B 배정은 content_id 해시로 결정)
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import statistics as st
from collections import Counter
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from .input_builder import load_dsn
from .validator import norm, proper_noun_tokens


def load_old(conn, ids):
    cur = conn.cursor()
    cur.execute("""
        SELECT content_id, topic_id, original_name, topic_type, context_text, evidence_level, confidence
        FROM enrichment.active_topics WHERE content_id = ANY(%s) ORDER BY content_id, topic_id
    """, (ids,))
    old = {}
    for r in cur.fetchall():
        old.setdefault(r["content_id"], []).append(r)
    cur.execute("""
        SELECT content_id, normalized_name FROM enrichment.active_topics
    """)
    name_works = {}
    for r in cur.fetchall():
        name_works.setdefault(norm(r["normalized_name"]), set()).add(r["content_id"])
    return old, name_works


def shared_works(name, cid, name_works):
    return len(name_works.get(norm(name), set()) - {cid})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", type=Path, required=True)
    ap.add_argument("--env-file", type=Path, default=Path(".env"))
    args = ap.parse_args()

    rows = []
    for d in sorted(p for p in args.run.iterdir() if (p / "validation.json").exists()):
        rows.append({
            "cid": int(d.name),
            "input": json.loads((d / "input.json").read_text()),
            "audit": json.loads((d / "input_audit.json").read_text()),
            "val": json.loads((d / "validation.json").read_text()),
        })
    ids = [r["cid"] for r in rows]

    with psycopg.connect(load_dsn(args.env_file), row_factory=dict_row) as conn:
        conn.read_only = True
        old, name_works = load_old(conn, ids)

    lines = ["# 도서 토픽 v3.2 대 v2 비교", ""]
    metrics = []
    ab_rows = []
    for r in rows:
        cid, inp, val = r["cid"], r["input"], r["val"]
        banned = proper_noun_tokens(inp)
        o = old.get(cid, [])
        new_ok = [t for t in val["topics"] if t["status"] != "HELD"]
        new_held = [t for t in val["topics"] if t["status"] == "HELD"]
        facets = Counter(t["topic"]["facet"] for t in new_ok)
        m = {
            "content_id": cid, "genre_group": inp["genre_group"],
            "old_n": len(o), "new_n": len(new_ok), "new_held": len(new_held),
            "new_support_only": val["n_support_only"],
            "new_core": facets.get("core_theme", 0), "new_motif": facets.get("motif", 0),
            "new_event": facets.get("event", 0), "new_setting": facets.get("setting", 0),
            "new_central": sum(t["topic"]["salience"] == "central" for t in new_ok),
            "old_proper": sum(any(b in norm(t["original_name"]) for b in banned) for t in o),
            "new_proper": sum(any(b in norm(t["topic"]["name"]) for b in banned) for t in val["topics"]),
            "old_shared_names": sum(shared_works(t["original_name"], cid, name_works) > 0 for t in o),
            "new_shared_names": sum(shared_works(t["topic"]["name"], cid, name_works) > 0 for t in new_ok),
            "old_name_len": st.mean(len(t["original_name"]) for t in o) if o else 0,
            "new_name_len": st.mean(len(t["topic"]["name"]) for t in new_ok) if new_ok else 0,
            "keywords_used": r["audit"]["keywords_used"], "toc_chars": r["audit"]["toc_chars"],
            "legacy_toc_chars": r["audit"]["legacy_toc_chars"],
            "extrinsic": len(val["extrinsic_info"]),
            "elapsed": val.get("elapsed_seconds"),
        }
        metrics.append(m)

        lines += [f"## {inp['title']} ({cid}) · {inp['genre_group']}",
                  f"- KDC {inp['classification']['kdc_code']} · 키워드 {m['keywords_used']} · 목차 {m['toc_chars']}자"
                  f" (기존 입력 {m['legacy_toc_chars']}자) · 소개글 {r['audit']['description_chars']}자", "",
                  "| 기존 v3.2 | 유형 |", "|---|---|"]
        lines += [f"| {t['original_name']} | {t['topic_type']} |" for t in o] or ["| (없음) | |"]
        lines += ["", "| v2 | facet | 중요도 | 근거 | 상태 |", "|---|---|---|---|---|"]
        for t in val["topics"]:
            tp = t["topic"]
            reason = ", ".join(t["reasons"])
            lines.append(f"| {tp.get('name')} | {tp.get('facet')} | {tp.get('salience')} | "
                         f"{tp.get('evidence_level')} | {t['status']}{(' (' + reason + ')') if reason else ''} |")
        ext = [x["info"].get("label") for x in val["extrinsic_info"] if isinstance(x["info"], dict)]
        hs = [s["setting"].get("label") for s in val["historical_settings"] if s["status"] == "PASSED"]
        if ext or hs:
            lines.append("")
            lines.append(f"- 외적 정보: {', '.join(map(str, ext)) or '-'} · 시대: {', '.join(map(str, hs)) or '-'}")
        lines.append("")

        flip = int(hashlib.md5(f"{cid}ab".encode()).hexdigest(), 16) % 2
        a = [t["original_name"] for t in o]
        b = [t["topic"]["name"] for t in new_ok]
        A, B = (b, a) if flip else (a, b)
        ab_rows.append({"content_id": cid, "title": inp["title"], "genre_group": inp["genre_group"],
                        "A": " | ".join(A), "B": " | ".join(B), "A_is": "v2" if flip else "v3.2",
                        "preference(A/B/same)": "", "core_fit_A(0-2)": "", "core_fit_B(0-2)": "", "note": ""})

    def total(k):
        return sum(m[k] for m in metrics)

    summary = {
        "n_books": len(metrics),
        "old_topics": total("old_n"), "new_topics_passed": total("new_n"),
        "new_held": total("new_held"), "new_support_only": total("new_support_only"),
        "new_facets": {k: total(k) for k in ("new_core", "new_motif", "new_event", "new_setting")},
        "old_proper_noun_names": total("old_proper"), "new_proper_noun_names": total("new_proper"),
        "old_names_shared_with_other_works": total("old_shared_names"),
        "new_names_shared_with_other_works(old_pool)": total("new_shared_names"),
        "avg_name_len_old": round(st.mean(m["old_name_len"] for m in metrics if m["old_n"]), 1),
        "avg_name_len_new": round(st.mean(m["new_name_len"] for m in metrics if m["new_n"]), 1),
        "avg_elapsed_sec": round(st.mean(m["elapsed"] for m in metrics if m["elapsed"]), 1),
        "by_group": {},
    }
    for g in sorted({m["genre_group"] for m in metrics}):
        ms = [m for m in metrics if m["genre_group"] == g]
        summary["by_group"][g] = {"books": len(ms), "old": sum(m["old_n"] for m in ms),
                                  "new": sum(m["new_n"] for m in ms),
                                  "held": sum(m["new_held"] for m in ms),
                                  "event": sum(m["new_event"] for m in ms)}

    head = ["# 도서 토픽 v3.2 대 v2 비교", "", "## 요약", "```json",
            json.dumps(summary, ensure_ascii=False, indent=1), "```", ""]
    (args.run / "comparison.md").write_text("\n".join(head + lines[2:]), encoding="utf-8")
    (args.run / "comparison_summary.json").write_text(
        json.dumps({"summary": summary, "per_book": metrics}, ensure_ascii=False, indent=1), encoding="utf-8")
    with open(args.run / "blind_ab.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(ab_rows[0]))
        w.writeheader()
        w.writerows(ab_rows)
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
