import argparse
import json
import os
import re
import unicodedata
import uuid
import time
from collections import Counter, defaultdict
from pathlib import Path
import psycopg
from psycopg.rows import dict_row
from dotenv import load_dotenv
STRUCTURED_ROOT = Path(__file__).resolve().parents[1]
PROJECT_ROOT = STRUCTURED_ROOT.parent
OUTPUT_DIR = STRUCTURED_ROOT / "data" / "migration" / "06_status_update"
load_dotenv(PROJECT_ROOT / ".env")
DATABASE_URL = os.getenv("DATABASE_URL")
RULE = "structured-relation-status-v2"
EXPANSION = "book-author-expansion-v1"
DB_NAME = "content_exploration_shared_20261128"
SCREEN = "screen_person_03"
BOOK = "nlk-author-merge-v1"
INCREMENTAL = "book-author-incremental-v1"
ORIGINAL = "original-work-v1"
# 개별 근거 검토를 완료한 전거 매칭 관계
APPROVED_AUTHORITY_IDS = {
    238283,  # 이미예 - 달러구트 꿈 백화점 합본호
    238288,  # 헤르만 헤세 - 청춘은 아름다워
    238289,  # 헤르만 헤세 - 유리알 유희
    238290,  # 헤르만 헤세 - 크눌프
    238306,  # J.K. 롤링 - 해리 포터와 마법사의 돌
    238307,  # J.K. 롤링 - 해리 포터와 불의 잔
}
SCREEN_ROLES = {"cast", "director", "screenwriter", "original_author"}
PERSON_ROLES = SCREEN_ROLES | {"author"}
WORK_ROLES = {"original_story", "represents_work"}
ROLES = PERSON_ROLES | WORK_ROLES | {"genre"}
FIELDS = ("fact_status", "evidence_status", "next_hop_eligible")
TARGET = ("verified", "checked", True)
WRITTEN_TARGET = ("verified", "checked", False)
def clean(x):
    return str(x if x is not None else "").strip()
def norm(x):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", clean(x)).casefold())
def obj(x):
    return x if isinstance(x, dict) else {}
def arr(x):
    return x if isinstance(x, list) else []
def integer(x):
    return int(clean(x)) if re.fullmatch(r"[0-9]+", clean(x)) else None
def status(r):
    return tuple(r[f] for f in FIELDS)
def verified(r):
    return status(r)[:2] == TARGET[:2]
def protected(r):
    return r["fact_status"] == "rejected" or r["evidence_status"] == "insufficient"
def valid_isni(x):
    x = re.sub(r"[\s-]+", "", clean(x)).upper()
    if not re.fullmatch(r"\d{15}[\dX]", x):
        return False
    total = 0
    for digit in x[:15]:
        total = (total + int(digit)) * 2
    check = (12 - total % 11) % 11
    return x[-1] == ("X" if check == 10 else str(check))
def valid_identifiers(loc):
    kac = {clean(x).upper() for x in arr(loc.get("kac_ids")) if clean(x)}
    isni = {re.sub(r"[\s-]+", "", clean(x)).upper()
            for x in arr(loc.get("isni")) if clean(x)}
    return (
        bool(kac or isni)
        and all(re.fullmatch(r"KAC[0-9A-Z]+", x) for x in kac)
        and all(valid_isni(x) for x in isni)
        and len(isni) <= 1
    )
def existing_author_support(x):
    if isinstance(x, dict):
        if (
            x.get("reuse_eligible") is True
            and x.get("identifier_conflict") is False
            and (integer(x.get("verified_strong_title_match_count")) or 0) > 0
        ):
            return True
        return any(existing_author_support(v) for v in x.values())
    return isinstance(x, list) and any(existing_author_support(v) for v in x)
def write_jsonl(path, rows):
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
class Plan:
    def __init__(self, conn):
        self.conn = conn
        self.run_id = uuid.uuid4()
        self.approved = {}
        self.written_approved = {}
        self.holds = []
        self.evidence = defaultdict(list)
        self.manual = defaultdict(set)
        self.screen_ids = defaultdict(lambda: defaultdict(set))
        self.kmdb_map = defaultdict(set)
        self.author_index = defaultdict(list)
        self.story_index = defaultdict(set)
        self.original_author_index = defaultdict(set)
        self.load()
    def query(self, sql, params=None):
        return self.conn.execute(sql, params)
    def root(self, eid):
        return self.entities[eid]["root_id"]
    def load(self):
        self.entities = {
            r["entity_id"]: r for r in self.query("""
                SELECT entity_id, entity_name, entity_type,
                       COALESCE(canonical_entity_id, entity_id) AS root_id
                FROM public.entity
            """)
        }
        for eid, e in self.entities.items():
            root = self.entities.get(e["root_id"])
            if (
                not root
                or root["root_id"] != root["entity_id"]
                or root["entity_type"] != e["entity_type"]
            ):
                raise RuntimeError(f"Invalid canonical structure: {eid}")
        self.rows = {
            r["content_entity_id"]: r for r in self.query("""
                SELECT ce.*, c.content_type, c.title AS content_title,
                       e.entity_type, e.entity_name
                FROM public.content_entity ce
                JOIN public.content c USING (content_id)
                JOIN public.entity e USING (entity_id)
                WHERE ce.link_role = ANY(%s)
            """, (sorted(ROLES),))
        }
        for r in self.query("""
            SELECT ev.*
            FROM public.content_entity_evidence ev
            JOIN public.content_entity ce USING (content_entity_id)
            WHERE ce.link_role = ANY(%s)
              AND ev.evidence_type = 'metadata'
        """, (sorted(ROLES),)):
            self.evidence[r["content_entity_id"]].append(r)
        for r in self.query("""
            SELECT content_entity_id, field_name
            FROM (
                SELECT DISTINCT ON (content_entity_id, field_name)
                    content_entity_id, field_name, decided_by
                FROM public.content_entity_status_log
                ORDER BY content_entity_id, field_name, log_id DESC
            ) s
            WHERE decided_by = 'manual'
        """):
            self.manual[r["content_entity_id"]].add(r["field_name"])
        for r in self.query("""
            SELECT entity_id, kmdb_person_id, tmdb_person_id
            FROM public.screen_person_identity_map
        """):
            root = self.root(r["entity_id"])
            if self.entities[root]["entity_type"] != "PERSON":
                raise RuntimeError(f"Invalid screen identity: {root}")
            for source in ("kmdb", "tmdb"):
                pid = clean(r[f"{source}_person_id"])
                if pid:
                    self.screen_ids[root][source].add(pid)
        self.credits = {
            r["credit_id"]: r for r in self.query("""
                SELECT credit_id, kmdb_id, person_id, person_name,
                       link_role, original_title, original_type,
                       original_parse_status
                FROM public.kmdb_credit
            """)
        }
        for r in self.query("""
            SELECT content_id, source_id
            FROM public.content_source_map
            WHERE source_name = 'kmdb_movie'
        """):
            self.kmdb_map[clean(r["source_id"])].add(r["content_id"])
        self.editions = {
            r["book_edition_id"]: r for r in self.query("""
                SELECT book_edition_id, content_id, isbn13
                FROM public.book_edition
            """)
        }
        self.written = {
            r["entity_relation_id"]: r for r in self.query("""
                SELECT *
                FROM public.entity_relation
                WHERE relation_type = 'WRITTEN_BY'
                  AND policy_version = %s
            """, (ORIGINAL,))
        }
        print(f"[INFO] Structured relations: {len(self.rows):,}")
        print(f"[INFO] WRITTEN_BY: {len(self.written):,}")
    def metadata(self, r, group=None):
        return (
            ev for ev in self.evidence[r["content_entity_id"]]
            if group is None or ev["source_group"] == group
        )
    def hold(self, r, reason, table="content_entity"):
        key = "content_entity_id" if table == "content_entity" else "entity_relation_id"
        self.holds.append({
            "table": table,
            "relation_id": r[key],
            "content_id": r.get("content_id"),
            "content_title": r.get("content_title"),
            "entity_id": r.get("entity_id"),
            "entity_name": r.get("entity_name"),
            "role": r.get("link_role", r.get("relation_type")),
            "policy_version": r["policy_version"],
            "status": status(r),
            "reason": reason,
        })
    def base_check(self, r):
        role = r["link_role"]
        expected_type = (
            "PERSON" if role in PERSON_ROLES else
            "WORK" if role in WORK_ROLES else "GENRE"
        )
        expected_contents = (
            {"book"} if role in {"author", "represents_work"}
            else {"movie", "tv"}
        )
        if protected(r):
            return "protected_status"
        if r["relation_basis"] != "source_fact":
            return "not_source_fact"
        if r["entity_type"] != expected_type:
            return "entity_type_mismatch"
        if r["content_type"] not in expected_contents:
            return "content_type_mismatch"
        if not self.evidence[r["content_entity_id"]]:
            return "missing_metadata"
        for field, value in zip(FIELDS, TARGET):
            if field in self.manual[r["content_entity_id"]] and r[field] != value:
                return f"manual_override:{field}"
        return None
    def kmdb_credit(self, r, credit_id, role, parsed=False):
        credit = self.credits.get(integer(credit_id))
        if not credit or credit["link_role"] != role:
            return None
        if self.kmdb_map[clean(credit["kmdb_id"])] != {r["content_id"]}:
            return None
        if parsed and (
            credit["original_parse_status"] != "parsed"
            or not clean(credit["original_title"])
        ):
            return None
        return credit
    def check_screen(self, r):
        if r["link_role"] == "original_author":
            return self.check_original_author(r) or self.check_parsed_screen_author(r)
        ids = self.screen_ids.get(self.root(r["entity_id"]), {})
        if not ids or any(len(v) > 1 for v in ids.values()):
            return False
        for ev in self.metadata(r, SCREEN):
            loc = obj(ev["evidence_location"])
            credit = obj(loc.get("credit"))
            source = ev["source_name"]
            if (
                source not in {"kmdb", "tmdb"}
                or loc.get("pipeline") != SCREEN
                or credit.get("source") != source
                or credit.get("role") != r["link_role"]
                or not clean(credit.get("credit_id"))
                or not clean(credit.get("source_content_id"))
            ):
                continue
            if source == "kmdb":
                raw = self.kmdb_credit(r, credit.get("credit_id"), r["link_role"])
                if not raw:
                    continue
                pid = clean(raw["person_id"])
                if not pid or ids.get("kmdb", set()) != {pid}:
                    continue
            elif len(ids.get("tmdb", set())) != 1:
                continue
            return True
        return False
    def check_genre(self, r):
        return verified(r) and any(
            ev["source_group"] == "genre"
            and ev["source_name"] in {"kmdb", "tmdb"}
            for ev in self.metadata(r)
        )
    def check_book(self, r):
        policy = r["policy_version"]
        if policy not in {BOOK, INCREMENTAL, EXPANSION}:
            return None
        for ev in self.metadata(r, policy):
            loc = obj(ev["evidence_location"])
            if policy == EXPANSION:
                if (status(r) == TARGET and ev["source_name"] == "nlk_lod"
                    and valid_identifiers(loc)
                    and integer(loc.get("content_id")) == r["content_id"]
                    and integer(loc.get("canonical_entity_id")) in self.entities
                    and self.root(integer(loc.get("canonical_entity_id"))) == self.root(r["entity_id"])
                    and loc.get("match_method") in {"isbn_direct", "authority_title"}
                    and any(self.editions.get(integer(i), {}).get("content_id") == r["content_id"]
                            for i in arr(loc.get("role_book_edition_ids")))):
                    return "book:previously_verified_expansion"
                continue
            edition = self.editions.get(integer(loc.get("book_edition_id")))
            if not valid_identifiers(loc):
                continue
            if not edition or edition["content_id"] != r["content_id"]:
                continue
            old_isbn, current_isbn = clean(loc.get("isbn13")), clean(edition["isbn13"])
            if old_isbn and current_isbn and old_isbn != current_isbn:
                continue
            method = loc.get("match_method")
            source = ev["source_name"]
            if policy == BOOK and source == "nlk_lod":
                if method == "isbn_direct" and loc.get("title_match") == "isbn":
                    return "book:isbn_direct"
                if method == "title_author_fallback" and loc.get("title_match") in {"exact", "variant"}:
                    return f"book:fallback:{loc['title_match']}"
            if policy == INCREMENTAL:
                if method == "manual_author_work_review" and source == "manual_review" and verified(r):
                    return "book:manual_review"
                if method == "existing_author_title_match" and source == "nlk_lod":
                    if existing_author_support(loc.get("raw_evidence")):
                        return "book:existing_author"
                if (
                    method == "authority_title_match"
                    and source == "nlk_lod"
                    and integer(obj(loc.get("_legacy_migration")).get("legacy_content_entity_id")) in APPROVED_AUTHORITY_IDS
                ):
                    return "book:authority_review_approved"
        return None
    def original_evidence(self, r):
        for ev in self.metadata(r, ORIGINAL):
            if ev["source_name"] != "kmdb":
                continue
            loc = obj(ev["evidence_location"])
            credit = self.kmdb_credit(
                r, loc.get("credit_id"), "original_author", parsed=True
            )
            if not credit:
                continue
            ref = f"kmdb_credit:{credit['credit_id']}"
            if (
                ev["source_ref"] != ref
                or integer(loc.get("content_id")) != r["content_id"]
                or clean(loc.get("kmdb_id")) != clean(credit["kmdb_id"])
                or norm(loc.get("original_title")) != norm(credit["original_title"])
                or norm(loc.get("author_name")) != norm(credit["person_name"])
            ):
                continue
            yield credit, loc, ref
    def check_parsed_screen_author(self, r):
        ids = self.screen_ids.get(self.root(r["entity_id"]), {})
        if not ids or any(len(v) > 1 for v in ids.values()):
            return False
        for ev in self.metadata(r, SCREEN):
            loc = obj(ev["evidence_location"])
            credit = obj(loc.get("credit"))
            if (ev["source_name"] != "kmdb" or loc.get("pipeline") != SCREEN
                or credit.get("source") != "kmdb" or credit.get("role") != "original_author"):
                continue
            raw = self.kmdb_credit(r, credit.get("credit_id"), "original_author", parsed=True)
            if (raw and clean(credit.get("source_content_id")) == clean(raw["kmdb_id"])
                and clean(raw["person_id"]) and ids.get("kmdb", set()) == {clean(raw["person_id"])}):
                return True
        return False
    def check_original_author(self, r):
        root = self.root(r["entity_id"])
        for credit, loc, _ in self.original_evidence(r):
            eid = integer(loc.get("resolved_person_id"))
            if eid not in self.entities or self.root(eid) != root:
                continue
            pid = clean(credit["person_id"])
            known = self.screen_ids.get(root, {}).get("kmdb", set())
            if pid and known and known != {pid}:
                continue
            return True
        return False
    def check_original_story(self, r):
        root = self.root(r["entity_id"])
        for _, loc, _ in self.original_evidence(r):
            wid = integer(loc.get("work_entity_id"))
            if wid is None:
                if verified(r):
                    return True
            elif wid in self.entities and self.root(wid) == root:
                return True
        return False
    def independent(self):
        for rid, r in self.rows.items():
            role, policy = r["link_role"], r["policy_version"]
            if role == "represents_work":
                continue
            blocked = self.base_check(r)
            if blocked:
                self.hold(r, blocked)
                continue
            reason = None
            if policy == SCREEN and role in SCREEN_ROLES:
                if self.check_screen(r):
                    reason = "screen:structured_credit"
            elif role == "genre":
                if self.check_genre(r):
                    reason = "genre:verified_metadata"
            elif role == "author":
                reason = self.check_book(r)
            elif policy == ORIGINAL and role == "original_author":
                if self.check_original_author(r):
                    reason = "original:author_credit"
            elif policy == ORIGINAL and role == "original_story":
                if self.check_original_story(r):
                    reason = "original:work_credit"
            if reason:
                self.approved[rid] = reason
            else:
                authority = any(
                    obj(ev["evidence_location"]).get("match_method") == "authority_title_match"
                    for ev in self.metadata(r)
                )
                self.hold(
                    r,
                    "authority_review_required" if authority
                    else "approval_condition_not_met"
                )
    def build_indexes(self):
        for rid, r in self.rows.items():
            if rid not in self.approved:
                continue
            if protected(r) or r["relation_basis"] != "source_fact":
                continue
            cid, root = r["content_id"], self.root(r["entity_id"])
            role = r["link_role"]
            if role == "author" and r["content_type"] == "book":
                self.author_index[(cid, root)].append(r)
            elif role == "original_story":
                for _, loc, ref in self.original_evidence(r):
                    wid = integer(loc.get("work_entity_id"))
                    if (
                        (wid is None and verified(r))
                        or (wid in self.entities and self.root(wid) == root)
                    ):
                        self.story_index[(cid, root)].add(ref)
            elif role == "original_author":
                for _, loc, ref in self.original_evidence(r):
                    eid = integer(loc.get("resolved_person_id"))
                    if eid in self.entities and self.root(eid) == root:
                        self.original_author_index[(cid, root)].add(ref)
    def check_represents_work(self, r):
        wid, book_id = self.root(r["entity_id"]), r["content_id"]
        for ev in self.metadata(r, ORIGINAL):
            if ev["source_name"] != "kmdb_nlk":
                continue
            loc = obj(ev["evidence_location"])
            movie_id = integer(loc.get("kmdb_content_id"))
            if integer(loc.get("book_content_id")) != book_id or movie_id is None:
                continue
            if ev["source_ref"] != f"original_work:{movie_id}:{book_id}":
                continue
            names = arr(loc.get("shared_authors"))
            author_ids = obj(loc.get("author_entity_ids"))
            if not names or set(names) != set(author_ids):
                continue
            valid = True
            for name in names:
                ids = [integer(x) for x in arr(author_ids.get(name))]
                if not ids or any(eid not in self.entities for eid in ids):
                    valid = False
                    break
                roots = {self.root(eid) for eid in ids}
                if len(roots) != 1:
                    valid = False
                    break
                authors = self.author_index[(book_id, next(iter(roots)))]
                if not authors:
                    valid = False
                    break
            if not valid:
                continue
            credit_ids = {integer(x) for x in arr(loc.get("credit_ids"))}
            if not credit_ids or None in credit_ids:
                continue
            if not credit_ids.issubset(self.credits):
                continue
            refs = {f"kmdb_credit:{cid}" for cid in credit_ids}
            if not refs.issubset(self.story_index[(movie_id, wid)]):
                continue
            raw_names = {norm(self.credits[cid]["person_name"]) for cid in credit_ids}
            if not {norm(x) for x in names}.issubset(raw_names):
                continue
            if not all(any(ref in self.original_author_index[(movie_id, self.root(integer(eid)))]
                           for ref in refs)
                       for name in names for eid in arr(author_ids[name])):
                # Preserve previously verified links; require canonical author support for new promotion.
                if not verified(r):
                    continue
            return True
        return False
    def dependent(self):
        for rid, r in self.rows.items():
            if r["link_role"] != "represents_work":
                continue
            blocked = self.base_check(r)
            if blocked:
                self.hold(r, blocked)
            elif r["policy_version"] != ORIGINAL:
                self.hold(r, "unknown_original_policy")
            elif self.check_represents_work(r):
                self.approved[rid] = "original:verified_book_work"
            else:
                self.hold(r, "book_work_support_not_met")
        stories, authors = defaultdict(set), defaultdict(set)
        for key, refs in self.story_index.items():
            for ref in refs:
                stories[ref].add(key)
        for key, refs in self.original_author_index.items():
            for ref in refs:
                authors[ref].add(key)
        for rid, r in self.written.items():
            reason = None
            wid, pid = self.root(r["from_entity_id"]), self.root(r["to_entity_id"])
            if protected(r):
                reason = "protected_status"
            elif r["relation_basis"] != "source_fact":
                reason = "not_source_fact"
            elif (
                self.entities[wid]["entity_type"] != "WORK"
                or self.entities[pid]["entity_type"] != "PERSON"
            ):
                reason = "written_by_type_mismatch"
            else:
                try:
                    refs = json.loads(r["source_ref"] or "[]")
                except (TypeError, ValueError):
                    refs = []
                if not isinstance(refs, list) or not refs or not all(isinstance(x, str) for x in refs):
                    reason = "invalid_written_by_refs"
                elif not all(
                    {cid for cid, eid in stories[ref] if eid == wid}
                    & {cid for cid, eid in authors[ref] if eid == pid}
                    for ref in refs
                ):
                    reason = "written_by_support_not_met"
            if reason:
                self.hold(r, reason, "entity_relation")
            else:
                self.written_approved[rid] = "original:shared_credit_written_by"
    def build(self):
        self.independent()
        self.build_indexes()
        self.dependent()
        self.changes = {
            rid: reason for rid, reason in self.approved.items()
            if status(self.rows[rid]) != TARGET
        }
        self.written_changes = {
            rid: reason for rid, reason in self.written_approved.items()
            if status(self.written[rid]) != WRITTEN_TARGET
        }
    def report(self, mode, result="planned"):
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        records = []
        groups = defaultdict(Counter)
        for rid, r in self.rows.items():
            key = (r["content_type"], r["link_role"], r["policy_version"] or "NULL")
            groups[key]["total"] += 1
            if rid in self.changes:
                groups[key]["update"] += 1
                records.append({
                    "table": "content_entity",
                    "relation_id": rid,
                    "content_id": r["content_id"],
                    "entity_id": r["entity_id"],
                    "canonical_entity_id": self.root(r["entity_id"]),
                    "role": r["link_role"],
                    "policy_version": r["policy_version"],
                    "before": status(r),
                    "after": TARGET,
                    "reason": self.changes[rid],
                })
            elif rid in self.approved:
                groups[key]["unchanged"] += 1
            else:
                groups[key]["hold"] += 1
        for rid, reason in self.written_changes.items():
            r = self.written[rid]
            records.append({
                "table": "entity_relation",
                "relation_id": rid,
                "from_entity_id": r["from_entity_id"],
                "to_entity_id": r["to_entity_id"],
                "canonical_from_id": self.root(r["from_entity_id"]),
                "canonical_to_id": self.root(r["to_entity_id"]),
                "role": "WRITTEN_BY",
                "before": status(r),
                "after": WRITTEN_TARGET,
                "reason": reason,
            })
        group_summary = [
            {
                "content_type": key[0],
                "role": key[1],
                "policy_version": key[2],
                **{k: counts[k] for k in ("total", "update", "unchanged", "hold")},
            }
            for key, counts in sorted(groups.items())
        ]
        summary = {
            "database": DB_NAME,
            "planned_status_logs": sum(sum(a != b for a,b in zip(status(self.rows[rid]), TARGET)) for rid in self.changes),
            "run_id": str(self.run_id),
            "mode": mode,
            "result": result,
            "content_entity_total": len(self.rows),
            "content_entity_updates": len(self.changes),
            "entity_relation_total": len(self.written),
            "entity_relation_updates": len(self.written_changes),
            "held_relations": len(self.holds),
            "hold_reasons": dict(Counter(x["reason"] for x in self.holds)),
            "groups": group_summary,
        }
        write_jsonl(OUTPUT_DIR / "update_plan.jsonl", records)
        write_jsonl(OUTPUT_DIR / "holds.jsonl", self.holds)
        (OUTPUT_DIR / "summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2),
            encoding="utf-8"
        )
        print("\n[STATUS UPDATE PLAN]")
        for g in group_summary:
            print(
                f"{g['content_type']} / {g['role']} / {g['policy_version']}"
                f" | total={g['total']:,}"
                f" | update={g['update']:,}"
                f" | unchanged={g['unchanged']:,}"
                f" | hold={g['hold']:,}"
            )
        print("\n[HOLD REASONS]")
        for reason, count in sorted(summary["hold_reasons"].items()):
            print(f"{reason}: {count:,}")
        print("\n[TOTAL]")
        print(f"content_entity updates: {len(self.changes):,}")
        print(f"entity_relation updates: {len(self.written_changes):,}")
        print(f"held relations: {len(self.holds):,}")
        print(f"[REPORT] {OUTPUT_DIR}")
    def validate_function(self):
        guard = self.query("SELECT pg_get_functiondef('public.guard_content_entity_status()'::regprocedure) AS definition").fetchone()["definition"]
        if "app.status_fn" not in guard:
            raise RuntimeError("Unexpected status guard")
        definition = self.query("""
            SELECT pg_get_functiondef(
                'public.set_content_entity_status(bigint,text,text,text,text,jsonb,uuid)'::regprocedure
            ) AS definition
        """).fetchone()["definition"]
        if (
            re.search(r"\bpublic\.content_concept\b", definition)
            or "public.content_concept_status_log" in definition
            or "public.content_entity_status_log" not in definition
            or not re.search(r"UPDATE\s+public\.content_entity\b", definition, re.I)
        ):
            raise RuntimeError("Status function must be corrected before execution.")
    def apply(self):
        started = time.perf_counter()
        if not self.changes and not self.written_changes:
            self.validate_after()
            return
        expected_logs = 0
        self.query("""
            CREATE TEMP TABLE status_plan (
                rid bigint PRIMARY KEY,
                old_fact text NOT NULL,
                old_evidence text NOT NULL,
                old_eligible boolean NOT NULL,
                details jsonb NOT NULL
            ) ON COMMIT DROP
        """)
        with self.conn.cursor() as cur:
            with cur.copy("COPY pg_temp.status_plan FROM STDIN") as copy:
                for rid, reason in self.changes.items():
                    r = self.rows[rid]
                    before = status(r)
                    if protected(r) or r['relation_basis'] != 'source_fact':
                        raise RuntimeError(f'Protected relation: {rid}')
                    for field, old, new in zip(FIELDS, before, TARGET):
                        if old != new and field in self.manual[rid]:
                            raise RuntimeError(f'Manual override: {rid}/{field}')
                    expected_logs += sum(a != b for a, b in zip(before, TARGET))
                    copy.write_row((rid, *before, json.dumps({
                        'reason': reason, 'policy_version': r['policy_version'],
                        'link_role': r['link_role']
                    }, ensure_ascii=False)))
        self.query('ANALYZE pg_temp.status_plan')
        print(f'[APPLY] Planned rows: {len(self.changes):,}; fields: {expected_logs:,}', flush=True)
        self.query("""
            CREATE TEMP TABLE status_fields ON COMMIT DROP AS
            SELECT p.rid, v.field_name, v.old_value, v.new_value, p.details
            FROM pg_temp.status_plan p
            CROSS JOIN LATERAL (VALUES
                ('fact_status', p.old_fact, 'verified'),
                ('evidence_status', p.old_evidence, 'checked'),
                ('next_hop_eligible', p.old_eligible::text, 'true')
            ) v(field_name, old_value, new_value)
            WHERE v.old_value IS DISTINCT FROM v.new_value
        """)
        self.query('ANALYZE pg_temp.status_fields')
        n = self.query('SELECT count(*) AS n FROM pg_temp.status_fields').fetchone()['n']
        if n != expected_logs:
            raise RuntimeError('Planned log count mismatch')
        # Same latest-log ordering as the existing status function and Plan.load.
        blocked = self.query("""
            WITH latest AS (
                SELECT DISTINCT ON (l.content_entity_id, l.field_name)
                    l.content_entity_id, l.field_name, l.decided_by
                FROM public.content_entity_status_log l
                JOIN pg_temp.status_fields f
                  ON f.rid = l.content_entity_id AND f.field_name = l.field_name
                ORDER BY l.content_entity_id, l.field_name, l.log_id DESC
            )
            SELECT * FROM latest WHERE decided_by = 'manual' LIMIT 1
        """).fetchone()
        if blocked:
            raise RuntimeError(f'Manual override detected: {blocked}')
        # Keep the trigger enabled. Authorize only this transaction's bulk update.
        previous = self.query("SELECT current_setting('app.status_fn', true) AS v").fetchone()['v']
        self.query("SELECT set_config('app.status_fn', 'on', true)")
        for dependent in (False, True):
            expected = sum((self.rows[rid]['link_role'] == 'represents_work') == dependent
                           for rid in self.changes)
            cur = self.query("""
                UPDATE public.content_entity ce
                SET fact_status = 'verified', evidence_status = 'checked',
                    next_hop_eligible = true, updated_at = now()
                FROM pg_temp.status_plan p
                WHERE ce.content_entity_id = p.rid
                  AND (ce.link_role = 'represents_work') = %s
                  AND ce.fact_status = p.old_fact
                  AND ce.evidence_status = p.old_evidence
                  AND ce.next_hop_eligible = p.old_eligible
                  AND ce.relation_basis = 'source_fact'
                  AND ce.fact_status IN ('proposed', 'verified')
                  AND ce.evidence_status IN ('unchecked', 'checked')
            """, (dependent,))
            if cur.rowcount != expected:
                raise RuntimeError(f'Update count mismatch: {cur.rowcount}/{expected}')
            print(f'[APPLY] Updated rows: {cur.rowcount:,} (dependent={dependent})', flush=True)
        self.query("SELECT set_config('app.status_fn', %s, true)", (previous or '',))
        cur = self.query("""
            INSERT INTO public.content_entity_status_log
                (content_entity_id, field_name, old_value, new_value,
                 rule_id, run_id, decided_by, details)
            SELECT rid, field_name, old_value, new_value, %s, %s, 'rule', details
            FROM pg_temp.status_fields
        """, (RULE, self.run_id))
        if cur.rowcount != expected_logs:
            raise RuntimeError('Inserted log count mismatch')
        print(f'[APPLY] Inserted status logs: {cur.rowcount:,}', flush=True)
        if self.written_changes:
            cur = self.query("""
                UPDATE public.entity_relation
                SET fact_status = 'verified', evidence_status = 'checked',
                    next_hop_eligible = false
                WHERE entity_relation_id = ANY(%s)
                  AND relation_type = 'WRITTEN_BY' AND policy_version = %s
                  AND relation_basis = 'source_fact'
                  AND fact_status IN ('proposed', 'verified')
                  AND evidence_status IN ('unchecked', 'checked')
            """, (sorted(self.written_changes), ORIGINAL))
            if cur.rowcount != len(self.written_changes):
                raise RuntimeError('WRITTEN_BY update count mismatch')
        self.validate_after()
        # Compare actual log contents, including duplicates, not just counts.
        mismatch = self.query("""
            WITH actual AS (
                SELECT content_entity_id AS rid, field_name, old_value, new_value, details
                FROM public.content_entity_status_log
                WHERE run_id = %s AND rule_id = %s AND decided_by = 'rule'
            ), diff AS (
                (SELECT * FROM pg_temp.status_fields EXCEPT ALL SELECT * FROM actual)
                UNION ALL
                (SELECT * FROM actual EXCEPT ALL SELECT * FROM pg_temp.status_fields)
            ) SELECT count(*) AS n FROM diff
        """, (self.run_id, RULE)).fetchone()['n']
        if mismatch:
            raise RuntimeError(f'Log content mismatch: {mismatch}')
        print(f'[APPLY] Bulk update and validation: {time.perf_counter()-started:.2f}s', flush=True)

    def validate_after(self):
        current = {
            r["content_entity_id"]: status(r)
            for r in self.query("""
                SELECT content_entity_id, fact_status,
                       evidence_status, next_hop_eligible
                FROM public.content_entity
                WHERE link_role = ANY(%s)
            """, (sorted(ROLES),))
        }
        expected = {
            rid: TARGET if rid in self.approved else status(r)
            for rid, r in self.rows.items()
        }
        if current != expected:
            raise RuntimeError("content_entity post-validation failed")
        current_written = {
            r["entity_relation_id"]: status(r)
            for r in self.query("""
                SELECT entity_relation_id, fact_status,
                       evidence_status, next_hop_eligible
                FROM public.entity_relation
                WHERE relation_type = 'WRITTEN_BY'
                  AND policy_version = %s
            """, (ORIGINAL,))
        }
        expected_written = {
            rid: WRITTEN_TARGET if rid in self.written_approved else status(r)
            for rid, r in self.written.items()
        }
        if current_written != expected_written:
            raise RuntimeError("entity_relation post-validation failed")
        expected_logs = sum(
            sum(a != b for a, b in zip(status(self.rows[rid]), TARGET))
            for rid in self.changes
        )
        actual_logs = self.query("""
            SELECT COUNT(*) AS n
            FROM public.content_entity_status_log
            WHERE run_id = %s AND rule_id = %s
        """, (self.run_id, RULE)).fetchone()["n"]
        if actual_logs != expected_logs:
            raise RuntimeError(
                f"Status log mismatch: expected={expected_logs}, actual={actual_logs}"
            )
        print("[VALIDATION] All statuses and status logs confirmed.")
class TestRollback(Exception):
    pass

def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--test-apply", action="store_true")
    args = parser.parse_args()
    write_mode = args.apply or args.test_apply
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is missing in .env")
    run_mode = "test-apply" if args.test_apply else "apply" if args.apply else "dry-run"
    plan = None
    if os.getenv("INTEGRATED_DATABASE_NAME") != DB_NAME:
        raise RuntimeError("Unexpected INTEGRATED_DATABASE_NAME")
    try:
        with psycopg.connect(
            DATABASE_URL, dbname=DB_NAME, row_factory=dict_row, autocommit=True
        ) as conn:
            with conn.transaction():
                if write_mode:
                    conn.execute("SET LOCAL lock_timeout = '15s'")
                    conn.execute("""
                        LOCK TABLE public.content_entity,
                                   public.content_entity_status_log,
                                   public.entity_relation
                        IN SHARE ROW EXCLUSIVE MODE
                    """)
                    conn.execute("""
                        LOCK TABLE public.entity,
                                   public.content,
                                   public.content_entity_evidence,
                                   public.screen_person_identity_map,
                                   public.kmdb_credit,
                                   public.content_source_map,
                                   public.book_edition
                        IN SHARE MODE
                    """)
                else:
                    conn.execute("""
                        SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY
                    """)
                if conn.execute("SELECT current_database() AS db").fetchone()["db"] != DB_NAME:
                    raise RuntimeError("Wrong database")
                plan = Plan(conn)
                plan.validate_function()
                plan.build()
                plan.report(run_mode)
                if write_mode:
                    plan.apply()
                    if args.test_apply:
                        raise TestRollback()
        summary_path = OUTPUT_DIR / "summary.json"
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        summary["result"] = "committed" if args.apply else "dry_run_completed"
        summary_path.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2),
            encoding="utf-8"
        )
        print(f"\n[DONE] {summary['result']}")
    except TestRollback:
        summary_path = OUTPUT_DIR / "summary.json"
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        summary["result"] = "test_rolled_back"
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print("[DONE] test_rolled_back")
    except Exception as exc:
        print(f"\n[ERROR] {exc}")
        raise
if __name__ == "__main__":
    main()
