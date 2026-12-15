"""원작 매칭 v2 결과를 로컬 DB(.env DATABASE_URL)에 적재한다.

- 기본은 dry-run. --apply 일 때만 한 트랜잭션으로 쓴다.
- 운영 DB 에는 쓰지 않는다. DSN 의 포트가 5433(로컬)이 아니면 거부한다.
- 기존 형식(original-work-v1)을 따른다:
    영화 --original_story--> WORK 엔티티 <--represents_work-- 도서
- 모든 신규 행은 policy_version='original-work-v2' 로 표시하고,
  만든 엔티티와 행 id 를 applied.json 에 남긴다. 되돌릴 때는 rollback_local.sql 을 쓴다.

적재 대상: decisions.csv 중 book_id 가 있고(보류 제외), 도서가 서비스 ON 이며, 영화(movie)인 것.
드라마(tv)는 서비스의 원작 경로 검증이 movie↔book 만 허용하므로 제외한다.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from build_relations.enrichment_book_v2.input_builder import load_dsn  # noqa: E402
from build_relations.original_work_v2.build_candidates import core_title  # noqa: E402

POLICY = "original-work-v2"
SOURCE = "original_work_match_v2"
RULE = "original-work-match-v2.2"
STATUS = dict(fact_status="verified", evidence_status="checked", relation_basis="source_fact",
              next_hop_eligible=True, policy_version=POLICY)


def work_name(title: str) -> str:
    return re.split(r"\s*[=:]\s*|\s+\(", title or "")[0].strip() or title


def main():
    global POLICY, SOURCE
    ap = argparse.ArgumentParser()
    ap.add_argument("--decisions", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--env-file", type=Path, default=ROOT / ".env")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--policy", default="original-work-v2")
    ap.add_argument("--source", default="original_work_match_v2")
    ap.add_argument("--rule", default=RULE)
    ap.add_argument("--replace-conflicts", action="store_true",
                    help="decision 행의 compare=CONFLICT 인 영화는 기존 original-work-v2 연결을 지우고 새로 잇는다")
    args = ap.parse_args()
    POLICY, SOURCE = args.policy, args.source

    dsn = load_dsn(args.env_file)
    if ":5433/" not in dsn and "port=5433" not in dsn:
        sys.exit("로컬 DB(5433)가 아니라서 중단합니다.")

    rows = [r for r in csv.DictReader(open(args.decisions, encoding="utf-8-sig"))
            if r["book_id"] and r["book_service_status"] == "ON" and r["movie_type"] == "movie"]

    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        q = lambda sql, p=None: conn.execute(sql, p).fetchall()
        if q("SELECT 1 FROM public.content_entity WHERE policy_version=%s LIMIT 1", (POLICY,)):
            sys.exit("이미 original-work-v2 행이 있습니다. rollback 후 다시 실행하세요.")
        # 기존 원작 구조
        os_rows = q("""SELECT ce.content_id, ce.entity_id, e.entity_name FROM public.content_entity ce
                       JOIN public.entity e USING (entity_id) WHERE ce.link_role='original_story'""")
        rw_rows = q("SELECT content_id, entity_id FROM public.content_entity WHERE link_role='represents_work'")
        work_has_book = {r["entity_id"]: r["content_id"] for r in rw_rows}
        book_work = {r["content_id"]: r["entity_id"] for r in rw_rows}
        movie_works = {}
        for r in os_rows:
            movie_works.setdefault(r["content_id"], []).append(r)
        titles = {r["content_id"]: r["title"] for r in q(
            "SELECT content_id, title FROM public.content WHERE content_id = ANY(%s)",
            ([int(r["book_id"]) for r in rows],))}

        plan, new_work_for_book = [], {}
        for r in rows:
            mid, bid = int(r["movie_id"]), int(r["book_id"])
            bcore = core_title(titles[bid])
            work, how = None, None
            already = [w for w in movie_works.get(mid, []) if w["entity_id"] in work_has_book
                       and core_title(w["entity_name"].strip("[]'\" ").split("/")[0].replace("[", "").replace("]", "")) == bcore]
            if already:                                           # 같은 원작이 이미 다른 판본과 연결됨
                plan.append({"movie_id": mid, "book_id": bid, "work": already[0]["entity_id"], "how": "skip_already_linked",
                             "grade": r["decision"], "movie_title": r["movie_title"], "book_title": titles[bid]})
                continue
            if bid in book_work:                                  # 이 도서가 이미 대표하는 WORK
                work, how = book_work[bid], "reuse_book_work"
            else:
                for w in movie_works.get(mid, []):                # 영화의 기존 원작 노드 중 같은 제목
                    wc = core_title(re.sub(r"[\[\]]", "", w["entity_name"]).split("/")[0])
                    if w["entity_id"] not in work_has_book and wc and (wc == bcore or (min(len(wc), len(bcore)) >= 2 and (wc in bcore or bcore in wc))):
                        work, how = w["entity_id"], "attach_book_to_title_only_node"
                        break
            if work is None and bid in new_work_for_book:
                work, how = new_work_for_book[bid], "reuse_new_work"
            plan.append({"movie_id": mid, "book_id": bid, "work": work, "how": how or "new_work",
                         "grade": r["decision"], "movie_title": r["movie_title"], "book_title": titles[bid]})
            if work is None:
                new_work_for_book[bid] = f"NEW:{bid}"
                plan[-1]["work"] = f"NEW:{bid}"
            elif how == "attach_book_to_title_only_node":
                work_has_book[work] = bid
                book_work[bid] = work

        from collections import Counter
        print("대상", len(plan), Counter(p["how"] for p in plan), Counter(p["grade"] for p in plan))
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "load_plan.json").write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
        if not args.apply:
            print("dry-run: 쓰지 않았습니다.")
            return

        created = {"entities": [], "content_entity": [], "evidence": [], "removed_v2_links": []}
        with conn.transaction():
            if args.replace_conflicts:
                for r in rows:
                    if r.get("compare") != "CONFLICT":
                        continue
                    q("""DELETE FROM public.content_entity_evidence ev USING public.content_entity o
                         WHERE ev.content_entity_id=o.content_entity_id AND o.content_id=%s AND o.link_role='original_story'
                           AND o.policy_version='original-work-v2' RETURNING ev.evidence_id""", (int(r["movie_id"]),))
                    gone = q("""DELETE FROM public.content_entity o WHERE o.content_id=%s AND o.link_role='original_story'
                                  AND o.policy_version='original-work-v2' RETURNING o.content_entity_id, o.entity_id""",
                             (int(r["movie_id"]),))
                    for g in gone:
                        created["removed_v2_links"].append({"movie_id": int(r["movie_id"]), "work": g["entity_id"]})
                        if not q("SELECT 1 FROM public.content_entity WHERE entity_id=%s AND link_role='original_story'", (g["entity_id"],)):
                            q("""DELETE FROM public.content_entity_evidence ev USING public.content_entity ce
                                 WHERE ev.content_entity_id=ce.content_entity_id AND ce.entity_id=%s
                                   AND ce.policy_version='original-work-v2' RETURNING ev.evidence_id""", (g["entity_id"],))
                            q("""DELETE FROM public.content_entity WHERE entity_id=%s AND policy_version='original-work-v2'
                                 RETURNING content_entity_id""", (g["entity_id"],))
                # 지운 연결은 기존 구조 계산에서 빠져야 하므로 plan 의 재사용 대상도 다시 확인한다
                for p in plan:
                    if isinstance(p["work"], int) and not q("SELECT 1 FROM public.entity WHERE entity_id=%s", (p["work"],)):
                        p["work"] = f"NEW:{p['book_id']}"
            real = {}
            for p in plan:
                if p["how"] == "skip_already_linked":
                    continue
                w = p["work"]
                if isinstance(w, str):
                    if w not in real:
                        real[w] = q("INSERT INTO public.entity (entity_name, entity_type) VALUES (%s,'WORK') RETURNING entity_id",
                                    (work_name(p["book_title"]),))[0]["entity_id"]
                        created["entities"].append(real[w])
                    w = real[w]
                for cid, role in ((p["movie_id"], "original_story"), (p["book_id"], "represents_work")):
                    got = q("""INSERT INTO public.content_entity (content_id, entity_id, link_role, fact_status, evidence_status,
                                   relation_basis, next_hop_eligible, policy_version, score_version)
                               VALUES (%s,%s,%s,%(fs)s,%(es)s,%(rb)s,%(nh)s,%(pv)s,%(sv)s)
                               ON CONFLICT (content_id, entity_id, link_role) DO NOTHING RETURNING content_entity_id"""
                            .replace("%s,%s,%s,", "%(c)s,%(e)s,%(r)s,"),
                            dict(c=cid, e=w, r=role, fs=STATUS["fact_status"], es=STATUS["evidence_status"],
                                 rb=STATUS["relation_basis"], nh=STATUS["next_hop_eligible"], pv=POLICY, sv=p["grade"]))
                    if not got:
                        continue
                    ceid = got[0]["content_entity_id"]
                    created["content_entity"].append(ceid)
                    ev = q("""INSERT INTO public.content_entity_evidence (content_entity_id, evidence_type, source_name,
                                  source_group, source_ref, evidence_text, evidence_location)
                              VALUES (%s,'metadata',%s,%s,%s,%s,%s) RETURNING evidence_id""",
                           (ceid, SOURCE, POLICY, f"movie:{p['movie_id']}|book:{p['book_id']}", role,
                            Jsonb({"grade": p["grade"], "how": p["how"], "movie_title": p["movie_title"],
                                   "book_title": p["book_title"], "rule_version": args.rule})))
                    created["evidence"].append(ev[0]["evidence_id"])
        (args.out / "applied.json").write_text(json.dumps(created, indent=1), encoding="utf-8")
        print("적재 완료", {k: len(v) for k, v in created.items()})


if __name__ == "__main__":
    main()
