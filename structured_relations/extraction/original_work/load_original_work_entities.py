"""Load original works and authors.

Default: read-only dry run.
--apply: execute the validated plan in one transaction.
"""

import argparse
import json

from collections import Counter, defaultdict

from psycopg.types.json import Jsonb

from preview_original_work_matching import (
    connect_db,
    fetch_kmdb_originals,
    fetch_books,
    build_records,
    match_records,
    normalize_title,
    normalize_author,
    normalize_original_type,
    strip_outer_brackets,
)


POLICY = "original-work-v1"

IDENTIFIER_TYPES = (
    "kmdb",
    "tmdb",
    "kac",
    "isni",
)

ALLOWED_ROLES = {
    "original_story",
    "original_author",
    "represents_work",
}


# =========================================================
# 1. 공통 유틸리티
# =========================================================

def clean(value):
    return str(value or "").strip()


def values(value):
    if isinstance(value, (list, tuple, set)):
        return list(value)

    return [value] if value else []


def identifier_value(kind, value):
    value = clean(value)

    if kind == "isni":
        value = value.replace(
            " ", ""
        ).replace("-", "").upper()

    elif kind == "kac":
        value = value.upper()

    return value


def protected_relation(row):
    return (
        row["fact_status"] == "rejected"
        or row["evidence_status"] == "insufficient"
    )


def can_promote(row):
    return (
        not protected_relation(row)
        and row["relation_basis"] == "source_fact"
        and row["fact_status"] in {
            "verified",
            "proposed",
        }
        and row["evidence_status"] in {
            "checked",
            "unchecked",
        }
    )


# =========================================================
# 2. 적재 계획
# =========================================================

class LoadPlan:

    def __init__(self, conn):
        self.conn = conn

        self.stats = Counter()
        self.holds = []

        self.entities = {
            r["entity_id"]: dict(r)
            for r in conn.execute("""
                SELECT
                    entity_id,
                    entity_name,
                    entity_type,
                    canonical_entity_id
                FROM public.entity
            """)
        }

        self.original_roots = {
            eid: (
                row["canonical_entity_id"]
                if row["canonical_entity_id"] is not None
                else eid
            )
            for eid, row in self.entities.items()
        }

        self.roots = dict(
            self.original_roots
        )

        self.validate_canonical()

        self.fake_id = -1

        self.new_entities = {}
        self.aliases = []

        self.person_ids = defaultdict(
            lambda: defaultdict(set)
        )

        self.credit_people = defaultdict(set)
        self.kmdb_people = defaultdict(set)

        self.existing_work_index = defaultdict(set)

        self.relation_rows = []

        self.evidence_index = defaultdict(list)

        self.written_rows = []

        self.relation_requests = []
        self.written_requests = []

        self.final_relations = []
        self.final_written = []

        self.load_existing_data()

    # -----------------------------------------------------
    # canonical ID
    # -----------------------------------------------------

    def validate_canonical(self):
        for eid, root in self.roots.items():
            if root not in self.roots:
                raise RuntimeError(
                    f"Missing canonical root: "
                    f"{eid} -> {root}"
                )

            if self.roots[root] != root:
                raise RuntimeError(
                    f"Canonical chain detected: "
                    f"{eid} -> {root}"
                )

            if (
                self.entities[eid]["entity_type"]
                != self.entities[root]["entity_type"]
            ):
                raise RuntimeError(
                    f"Canonical type mismatch: "
                    f"{eid} -> {root}"
                )

    def root(self, eid):
        if eid not in self.roots:
            raise RuntimeError(
                f"Unknown entity ID: {eid}"
            )

        return self.roots[eid]

    def members(self, eid):
        representative = self.root(eid)

        return {
            x
            for x, root in self.roots.items()
            if root == representative
        }

    def hold(self, reason, **details):
        self.stats["holds"] += 1

        self.stats[
            f"hold_{reason}"
        ] += 1

        record = {
            "reason": reason,
            **details,
        }

        self.holds.append(record)

        print(
            "[HOLD]",
            json.dumps(
                record,
                ensure_ascii=False,
                default=str,
            ),
        )

    # -----------------------------------------------------
    # 식별자 관리
    # -----------------------------------------------------

    def add_identifier(self, eid, kind, value):
        if kind not in IDENTIFIER_TYPES:
            raise ValueError(
                f"Unknown identifier type: {kind}"
            )

        value = identifier_value(
            kind,
            value,
        )

        if value:
            self.person_ids[eid][kind].add(
                value
            )

            if kind == "kmdb":
                self.kmdb_people[value].add(
                    eid
                )

    def identifiers(self, eid, kind):
        return set().union(
            *(
                self.person_ids[x][kind]
                for x in self.members(eid)
            )
        )

    def identity_conflict(self, a, b):
        for kind in IDENTIFIER_TYPES:
            aa = self.identifiers(a, kind)
            bb = self.identifiers(b, kind)

            if kind in {
                "kmdb",
                "tmdb",
                "isni",
            }:
                if len(aa | bb) > 1:
                    return kind

            elif kind == "kac":
                if aa and bb and aa.isdisjoint(bb):
                    shared_isni = (
                        self.identifiers(a, "isni")
                        & self.identifiers(b, "isni")
                    )

                    if not shared_isni:
                        return kind

        return None

    def has_book_identity(self, eid):
        return bool(
            self.identifiers(eid, "kac")
            or self.identifiers(eid, "isni")
        )

    def has_screen_identity(self, eid):
        return bool(
            self.identifiers(eid, "kmdb")
            or self.identifiers(eid, "tmdb")
        )

    # -----------------------------------------------------
    # 기존 DB 정보 조회
    # -----------------------------------------------------

    def load_existing_data(self):
        for r in self.conn.execute("""
            SELECT
                entity_id,
                kmdb_person_id,
                tmdb_person_id
            FROM public.screen_person_identity_map
        """):
            eid = r["entity_id"]

            if eid not in self.entities:
                raise RuntimeError(
                    f"Invalid screen person map: {eid}"
                )

            if self.entities[eid]["entity_type"] != "PERSON":
                raise RuntimeError(
                    f"Invalid mapped entity type: {eid}"
                )

            self.add_identifier(
                eid,
                "kmdb",
                r["kmdb_person_id"],
            )

            self.add_identifier(
                eid,
                "tmdb",
                r["tmdb_person_id"],
            )

        self.relation_rows = [
            dict(r)
            for r in self.conn.execute("""
                SELECT
                    ce.content_entity_id,
                    ce.content_id,
                    ce.entity_id,
                    ce.link_role,
                    ce.fact_status,
                    ce.evidence_status,
                    ce.relation_basis,
                    ce.next_hop_eligible,
                    ce.policy_version

                FROM public.content_entity ce

                WHERE ce.link_role IN (
                    'author',
                    'original_author',
                    'original_story',
                    'represents_work'
                )
            """)
        ]

        relation_by_id = {
            r["content_entity_id"]: r
            for r in self.relation_rows
        }

        for r in self.relation_rows:
            eid = r["entity_id"]

            if r["link_role"] == "original_story":
                if self.entities[eid]["entity_type"] != "WORK":
                    raise RuntimeError(
                        f"Invalid WORK relation: {r}"
                    )

                title = normalize_title(
                    self.entities[eid]["entity_name"]
                )

                self.existing_work_index[
                    (r["content_id"], title)
                ].add(eid)

        for ev in self.conn.execute("""
            SELECT
                ev.evidence_id,
                ev.content_entity_id,
                ev.evidence_type,
                ev.source_name,
                ev.source_ref,
                ev.source_group,
                ev.evidence_location

            FROM public.content_entity_evidence ev

            JOIN public.content_entity ce
                ON ce.content_entity_id
                 = ev.content_entity_id

            WHERE ce.link_role IN (
                'author',
                'original_author',
                'original_story',
                'represents_work'
            )
        """):
            ev = dict(ev)

            rid = ev["content_entity_id"]
            self.evidence_index[rid].append(ev)

            relation = relation_by_id[rid]

            if protected_relation(relation):
                continue

            eid = relation["entity_id"]
            cid = relation["content_id"]

            loc = ev["evidence_location"] or {}

            if not isinstance(loc, dict):
                continue

            if ev["evidence_type"] != "metadata":
                continue

            if relation["link_role"] == "author":
                if (
                    relation["fact_status"] == "verified"
                    and relation["evidence_status"] == "checked"
                    and relation["relation_basis"] == "source_fact"
                    and ev["source_name"] in {
                        "nlk_lod",
                        "manual_review",
                    }
                ):
                    for value in values(
                        loc.get("kac_ids")
                    ):
                        self.add_identifier(
                            eid,
                            "kac",
                            value,
                        )

                    for value in values(
                        loc.get("isni")
                    ):
                        self.add_identifier(
                            eid,
                            "isni",
                            value,
                        )

            elif relation["link_role"] == "original_author":
                credit = loc.get("credit") or {}

                if (
                    isinstance(credit, dict)
                    and credit.get("source") == "kmdb"
                    and credit.get("credit_id") is not None
                ):
                    self.credit_people[
                        (
                            cid,
                            str(credit["credit_id"]),
                        )
                    ].add(eid)

                if (
                    ev["source_group"] == POLICY
                    and ev["source_name"] == "kmdb"
                    and loc.get("credit_id") is not None
                ):
                    self.credit_people[
                        (
                            cid,
                            str(loc["credit_id"]),
                        )
                    ].add(eid)

                    self.add_identifier(
                        eid,
                        "kmdb",
                        loc.get("person_id"),
                    )

            elif relation["link_role"] == "original_story":
                title = normalize_title(
                    loc.get("original_title")
                )

                if title:
                    self.existing_work_index[
                        (cid, title)
                    ].add(eid)

        self.written_rows = [
            dict(r)
            for r in self.conn.execute("""
                SELECT
                    from_entity_id,
                    to_entity_id,
                    relation_type,
                    fact_status,
                    evidence_status,
                    relation_basis,
                    next_hop_eligible,
                    policy_version,
                    source_ref

                FROM public.entity_relation

                WHERE relation_type = 'WRITTEN_BY'
            """)
        ]

    # -----------------------------------------------------
    # 신규 엔터티 계획
    # -----------------------------------------------------

    def new_entity(self, name, kind):
        name = clean(name)

        if not name:
            self.hold(
                "empty_entity_name",
                entity_type=kind,
            )
            return None

        if kind not in {"PERSON", "WORK"}:
            raise ValueError(
                f"Unsupported entity type: {kind}"
            )

        # 이름만으로 기존 엔터티를 재사용하지 않는다.
        # 동일 이름 충돌은 검토 대상으로 남긴다.
        collisions = [
            eid
            for eid, row in self.entities.items()
            if row["entity_type"] == kind
            and row["entity_name"] == name
        ]

        if collisions:
            self.hold(
                "entity_name_collision",
                entity_name=name,
                entity_type=kind,
                existing_ids=sorted(collisions),
            )
            return None

        eid = self.fake_id
        self.fake_id -= 1

        row = {
            "entity_id": eid,
            "entity_name": name,
            "entity_type": kind,
            "canonical_entity_id": None,
        }

        self.entities[eid] = row
        self.new_entities[eid] = row
        self.roots[eid] = eid

        self.stats[f"new_{kind}"] += 1

        return eid

    # -----------------------------------------------------
    # 인물 canonical 통합 계획
    # -----------------------------------------------------

    def merge_people(self, a, b):
        a = self.root(a)
        b = self.root(b)

        if a == b:
            return a

        if any(
            self.entities[x]["entity_type"] != "PERSON"
            for x in (a, b)
        ):
            raise RuntimeError(
                "Only PERSON entities can be merged"
            )

        conflict = self.identity_conflict(a, b)

        if conflict:
            self.hold(
                "person_identity_conflict",
                left=a,
                right=b,
                identifier_type=conflict,
            )
            return None

        def rank(eid):
            return (
                eid < 0,
                len(self.members(eid)) == 1,
                not self.has_book_identity(eid),
                not self.has_screen_identity(eid),
                eid,
            )

        keep, other = sorted(
            (a, b),
            key=rank,
        )

        changed = self.members(other)

        for eid in changed:
            self.roots[eid] = keep

        self.stats[
            "planned_person_merges"
        ] += 1

        print(
            f"[PERSON MERGE] {other} -> {keep}"
        )

        return keep

    # -----------------------------------------------------
    # 관계 요청 등록
    # -----------------------------------------------------

    def request_relation(
        self,
        cid,
        eid,
        role,
        verified,
        source,
        ref,
        loc,
    ):
        if role not in ALLOWED_ROLES:
            raise ValueError(
                f"Unsupported role: {role}"
            )

        if eid is None:
            return

        expected_type = (
            "PERSON"
            if role == "original_author"
            else "WORK"
        )

        if (
            self.entities[eid]["entity_type"]
            != expected_type
        ):
            raise RuntimeError(
                f"Relation type mismatch: "
                f"{role}, entity_id={eid}"
            )

        self.relation_requests.append({
            "content_id": cid,
            "entity_id": eid,
            "link_role": role,
            "verified": bool(verified),
            "source_name": source,
            "source_ref": ref,
            "location": dict(loc),
        })

    def request_written_by(
        self,
        wid,
        pid,
        ref,
    ):
        if wid is None or pid is None:
            return

        self.written_requests.append({
            "work_id": wid,
            "person_id": pid,
            "source_ref": ref,
        })

    def request_alias(
        self,
        eid,
        alias,
        source_ref,
    ):
        alias = clean(alias)

        normalized = normalize_title(alias)

        if not alias or not normalized:
            return

        self.aliases.append({
            "entity_id": eid,
            "alias": alias,
            "normalized_alias": normalized,
            "source_ref": source_ref,
        })

    # -----------------------------------------------------
    # 최종 관계 계획 확정
    # -----------------------------------------------------

    def finalize_relations(self):
        existing = defaultdict(list)

        for row in self.relation_rows:
            key = (
                row["content_id"],
                self.root(row["entity_id"]),
                row["link_role"],
            )

            existing[key].append(row)

        requests = defaultdict(list)

        for r in self.relation_requests:
            key = (
                r["content_id"],
                self.root(r["entity_id"]),
                r["link_role"],
            )

            requests[key].append(r)

        for key, rows in sorted(
            requests.items()
        ):
            cid, eid, role = key

            old = existing.get(key, [])

            if len(old) > 1:
                self.hold(
                    "duplicate_canonical_relation",
                    content_id=cid,
                    entity_id=eid,
                    link_role=role,
                    relation_ids=[
                        r["content_entity_id"]
                        for r in old
                    ],
                )
                continue

            current = old[0] if old else None

            if current and protected_relation(current):
                self.hold(
                    "protected_relation",
                    relation_id=current[
                        "content_entity_id"
                    ],
                    link_role=role,
                )
                continue

            if (
                current
                and current["relation_basis"]
                != "source_fact"
            ):
                self.hold(
                    "relation_basis_conflict",
                    relation_id=current[
                        "content_entity_id"
                    ],
                )
                continue

            verified = any(
                r["verified"]
                for r in rows
            )

            rid = (
                current["content_entity_id"]
                if current
                else None
            )

            existing_evidence = {
                (
                    ev["source_name"],
                    ev["source_ref"],
                )
                for ev in self.evidence_index.get(
                    rid,
                    [],
                )
                if ev["source_group"] == POLICY
                and ev["evidence_type"] == "metadata"
            }

            evidence = []
            seen = set(existing_evidence)

            for r in rows:
                evidence_key = (
                    r["source_name"],
                    r["source_ref"],
                )

                if evidence_key in seen:
                    self.stats[
                        "existing_evidence"
                    ] += 1
                    continue

                seen.add(evidence_key)
                evidence.append(r)

                self.stats[
                    "new_evidence"
                ] += 1

            promote = (
                current is not None
                and verified
                and can_promote(current)
                and (
                    current["fact_status"] != "verified"
                    or current["evidence_status"] != "checked"
                    or not current["next_hop_eligible"]
                )
            )

            if current:
                self.stats[
                    f"existing_{role}"
                ] += 1
            else:
                self.stats[
                    f"new_{role}"
                ] += 1

            if promote:
                self.stats[
                    f"promote_{role}"
                ] += 1

            self.final_relations.append({
                "content_id": cid,
                "entity_id": eid,
                "link_role": role,
                "relation_id": rid,
                "verified": verified,
                "promote": promote,
                "evidence": evidence,
            })

    # -----------------------------------------------------
    # WRITTEN_BY 최종 계획 확정
    # -----------------------------------------------------

    def finalize_written_by(self):
        existing = defaultdict(list)

        for r in self.written_rows:
            key = (
                self.root(r["from_entity_id"]),
                self.root(r["to_entity_id"]),
            )

            existing[key].append(r)

        # 실제로 허용된 content_entity 관계만 근거로 사용
        approved = set()

        for r in self.final_relations:
            if r["verified"]:
                approved.add((
                    r["content_id"],
                    r["entity_id"],
                    r["link_role"],
                ))

        credit_contents = defaultdict(set)

        for r in self.relation_requests:
            if r["link_role"] == "original_story":
                credit_contents[
                    r["source_ref"]
                ].add(r["content_id"])

        requests = defaultdict(set)

        for r in self.written_requests:
            wid = self.root(r["work_id"])
            pid = self.root(r["person_id"])
            ref = r["source_ref"]

            supported = any(
                (
                    cid,
                    wid,
                    "original_story",
                ) in approved
                and (
                    cid,
                    pid,
                    "original_author",
                ) in approved

                for cid in credit_contents[ref]
            )

            if not supported:
                self.hold(
                    "written_by_missing_support",
                    work_id=wid,
                    person_id=pid,
                    source_ref=ref,
                )
                continue

            requests[(wid, pid)].add(ref)

        for key, refs in sorted(
            requests.items()
        ):
            wid, pid = key
            old = existing.get(key, [])

            if len(old) > 1:
                self.hold(
                    "duplicate_written_by",
                    work_id=wid,
                    person_id=pid,
                )
                continue

            current = old[0] if old else None

            if current and protected_relation(current):
                self.hold(
                    "protected_written_by",
                    work_id=wid,
                    person_id=pid,
                )
                continue

            if (
                current
                and current["relation_basis"]
                != "source_fact"
            ):
                self.hold(
                    "written_by_basis_conflict",
                    work_id=wid,
                    person_id=pid,
                )
                continue

            # 기존 근거는 삭제하지 않고 합집합으로 보존
            if current and current["source_ref"]:
                try:
                    old_refs = json.loads(
                        current["source_ref"]
                    )

                    if not isinstance(old_refs, list):
                        raise ValueError(
                            "Expected JSON array"
                        )

                    refs.update(
                        str(x)
                        for x in old_refs
                    )

                except (ValueError, TypeError):
                    self.hold(
                        "invalid_written_by_source_ref",
                        work_id=wid,
                        person_id=pid,
                    )
                    continue

            if current:
                self.stats[
                    "existing_WRITTEN_BY"
                ] += 1

                if (
                    current["fact_status"] != "verified"
                    or current["evidence_status"] != "checked"
                ):
                    self.stats[
                        "promote_WRITTEN_BY"
                    ] += 1

            else:
                self.stats[
                    "new_WRITTEN_BY"
                ] += 1

            self.final_written.append({
                "work_id": wid,
                "person_id": pid,
                "current": current,
                "source_refs": sorted(refs),
            })

    # -----------------------------------------------------
    # 최종 계획 검증
    # -----------------------------------------------------

    def finalize(self):
        self.validate_canonical()

        # 기존 관계를 가진 인물 통합으로 canonical 중복이
        # 새롭게 발생하는 경우 전체 apply를 중단한다.
        before = defaultdict(set)
        after = defaultdict(set)

        for r in self.conn.execute("""
            SELECT
                content_entity_id,
                content_id,
                entity_id,
                link_role
            FROM public.content_entity
        """):
            eid = r["entity_id"]

            old_key = (
                r["content_id"],
                self.original_roots[eid],
                r["link_role"],
            )

            new_key = (
                r["content_id"],
                self.root(eid),
                r["link_role"],
            )

            before[old_key].add(
                r["content_entity_id"]
            )

            after[new_key].add(
                r["content_entity_id"]
            )

        old_duplicate_sets = {
            frozenset(ids)
            for ids in before.values()
            if len(ids) > 1
        }

        for key, ids in after.items():
            if (
                len(ids) > 1
                and frozenset(ids)
                not in old_duplicate_sets
            ):
                raise RuntimeError(
                    "Canonical merge creates duplicate "
                    f"content relations: {key}, "
                    f"relation_ids={sorted(ids)}"
                )

        # 엔터티 간 관계도 동일하게 검사한다.
        before_er = defaultdict(set)
        after_er = defaultdict(set)

        for r in self.conn.execute("""
            SELECT
                from_entity_id,
                to_entity_id,
                relation_type
            FROM public.entity_relation
        """):
            src = r["from_entity_id"]
            dst = r["to_entity_id"]
            role = r["relation_type"]

            raw_key = (src, dst, role)

            old_key = (
                self.original_roots[src],
                self.original_roots[dst],
                role,
            )

            new_key = (
                self.root(src),
                self.root(dst),
                role,
            )

            before_er[old_key].add(raw_key)
            after_er[new_key].add(raw_key)

            if (
                new_key[0] == new_key[1]
                and old_key[0] != old_key[1]
            ):
                raise RuntimeError(
                    "Canonical merge creates self relation: "
                    f"{raw_key}"
                )

        old_er_duplicates = {
            frozenset(ids)
            for ids in before_er.values()
            if len(ids) > 1
        }

        for key, ids in after_er.items():
            if (
                len(ids) > 1
                and frozenset(ids)
                not in old_er_duplicates
            ):
                raise RuntimeError(
                    "Canonical merge creates duplicate "
                    f"entity relations: {key}"
                )

        self.finalize_relations()
        self.finalize_written_by()

        self.stats["canonical_updates"] = sum(
            self.root(eid) != old_root
            for eid, old_root
            in self.original_roots.items()
        )

    # -----------------------------------------------------
    # 실제 적재
    # -----------------------------------------------------

    def apply(self):
        id_map = {}

        for eid, row in sorted(
            self.new_entities.items(),
            reverse=True,
        ):
            real_id = self.conn.execute("""
                INSERT INTO public.entity (
                    entity_name,
                    entity_type
                )
                VALUES (%s, %s)
                RETURNING entity_id
            """, (
                row["entity_name"],
                row["entity_type"],
            )).fetchone()["entity_id"]

            id_map[eid] = real_id

        def actual(eid):
            return id_map.get(eid, eid)

        def actual_root(eid):
            return actual(self.root(eid))

        # canonical ID 평탄화
        for eid in sorted(self.roots):
            root = self.root(eid)

            if eid >= 0:
                old_root = self.original_roots[eid]

                if old_root == root:
                    continue

            elif eid == root:
                continue

            self.conn.execute("""
                UPDATE public.entity
                SET canonical_entity_id = %s
                WHERE entity_id = %s
            """, (
                actual_root(eid),
                actual(eid),
            ))

        # 별칭 적재
        seen_aliases = set()

        for r in self.aliases:
            eid = actual_root(
                r["entity_id"]
            )

            key = (
                eid,
                r["normalized_alias"],
            )

            if key in seen_aliases:
                continue

            seen_aliases.add(key)

            self.conn.execute("""
                INSERT INTO public.entity_alias (
                    entity_id,
                    alias_text,
                    normalized_alias,
                    lang,
                    alias_kind,
                    source,
                    status,
                    source_ref
                )
                VALUES (
                    %s, %s, %s,
                    'und',
                    'label',
                    'kmdb',
                    'verified',
                    %s
                )
                ON CONFLICT (
                    entity_id,
                    normalized_alias,
                    lang
                )
                DO NOTHING
            """, (
                eid,
                r["alias"],
                r["normalized_alias"],
                r["source_ref"],
            ))

        # content_entity 및 evidence 적재
        for r in self.final_relations:
            rid = r["relation_id"]

            if rid is None:
                verified = r["verified"]

                rid = self.conn.execute("""
                    INSERT INTO public.content_entity (
                        content_id,
                        entity_id,
                        link_role,
                        fact_status,
                        evidence_status,
                        relation_basis,
                        next_hop_eligible,
                        policy_version
                    )
                    VALUES (
                        %s, %s, %s, %s, %s,
                        'source_fact',
                        %s, %s
                    )
                    RETURNING content_entity_id
                """, (
                    r["content_id"],
                    actual_root(r["entity_id"]),
                    r["link_role"],
                    (
                        "verified"
                        if verified
                        else "proposed"
                    ),
                    (
                        "checked"
                        if verified
                        else "unchecked"
                    ),
                    verified,
                    POLICY,
                )).fetchone()[
                    "content_entity_id"
                ]

            for ev in r["evidence"]:
                loc = dict(ev["location"])

                for field in (
                    "work_entity_id",
                    "resolved_person_id",
                ):
                    if loc.get(field) is not None:
                        loc[field] = actual_root(
                            loc[field]
                        )

                if "author_entity_ids" in loc:
                    loc["author_entity_ids"] = {
                        name: sorted({
                            actual_root(eid)
                            for eid in ids
                        })
                        for name, ids
                        in loc["author_entity_ids"].items()
                    }

                self.conn.execute("""
                    INSERT INTO
                        public.content_entity_evidence (
                            content_entity_id,
                            evidence_type,
                            source_name,
                            source_ref,
                            source_group,
                            evidence_text,
                            evidence_location
                        )
                    SELECT
                        %s,
                        'metadata',
                        %s, %s, %s, %s, %s

                    WHERE NOT EXISTS (
                        SELECT 1
                        FROM
                            public.content_entity_evidence
                        WHERE content_entity_id = %s
                          AND evidence_type = 'metadata'
                          AND source_name = %s
                          AND source_group = %s
                          AND source_ref = %s
                    )
                """, (
                    rid,
                    ev["source_name"],
                    ev["source_ref"],
                    POLICY,
                    r["link_role"],
                    Jsonb(loc),
                    rid,
                    ev["source_name"],
                    POLICY,
                    ev["source_ref"],
                ))

            if r["promote"]:
                self.conn.execute("""
                    UPDATE public.content_entity

                    SET
                        fact_status = 'verified',
                        evidence_status = 'checked',
                        next_hop_eligible = true,
                        updated_at = NOW()

                    WHERE content_entity_id = %s
                      AND relation_basis = 'source_fact'
                      AND fact_status IN (
                          'proposed', 'verified'
                      )
                      AND evidence_status IN (
                          'unchecked', 'checked'
                      )
                      AND (
                          fact_status <> 'verified'
                          OR evidence_status <> 'checked'
                          OR next_hop_eligible = false
                      )
                """, (rid,))

        # WRITTEN_BY 적재
        for r in self.final_written:
            wid = actual_root(r["work_id"])
            pid = actual_root(r["person_id"])

            source_ref = json.dumps(
                r["source_refs"],
                ensure_ascii=False,
            )

            current = r["current"]

            if current is None:
                self.conn.execute("""
                    INSERT INTO public.entity_relation (
                        from_entity_id,
                        to_entity_id,
                        relation_type,
                        fact_status,
                        evidence_status,
                        relation_basis,
                        next_hop_eligible,
                        policy_version,
                        source_ref
                    )
                    VALUES (
                        %s, %s,
                        'WRITTEN_BY',
                        'verified',
                        'checked',
                        'source_fact',
                        false,
                        %s, %s
                    )
                """, (
                    wid,
                    pid,
                    POLICY,
                    source_ref,
                ))

            else:
                self.conn.execute("""
                    UPDATE public.entity_relation

                    SET
                        fact_status = 'verified',
                        evidence_status = 'checked',
                        source_ref = %s

                    WHERE from_entity_id = %s
                      AND to_entity_id = %s
                      AND relation_type = 'WRITTEN_BY'
                      AND relation_basis = 'source_fact'
                      AND fact_status IN (
                          'verified', 'proposed'
                      )
                      AND evidence_status IN (
                          'checked', 'unchecked'
                      )
                      AND (
                          fact_status <> 'verified'
                          OR evidence_status <> 'checked'
                          OR source_ref IS DISTINCT FROM %s
                      )
                """, (
                    source_ref,
                    current["from_entity_id"],
                    current["to_entity_id"],
                    source_ref,
                ))

    def print_summary(self):
        print("\n" + "=" * 75)
        print("[LOAD PLAN SUMMARY]")
        print("=" * 75)

        for name, count in sorted(
            self.stats.items()
        ):
            print(
                f"{name:<40} {count:>10,}"
            )

        print(
            "\n[HOLD COUNT]",
            len(self.holds),
        )


# =========================================================
# 3. KMDb 원작 그룹 구성
# =========================================================

def group_original_works(works, plan):
    index = {
        id(w): i
        for i, w in enumerate(works)
    }

    groups = {
        i: {i}
        for i in range(len(works))
    }

    owner = list(
        range(len(works))
    )

    for m in match_records(works):
        if not m["auto_merge_eligible"]:
            continue

        a, b = (
            owner[index[id(m[k])]]
            for k in ("left", "right")
        )

        if a == b:
            continue

        combined = groups[a] | groups[b]

        authors = {
            frozenset(works[i]["authors"])
            for i in combined
        }

        types = set()
        ids = defaultdict(set)

        for i in combined:
            w = works[i]

            types.update(
                normalize_original_type(t)
                for t in w["original_types"]
                if normalize_original_type(t)
            )

            for name, vals in w[
                "person_ids"
            ].items():
                ids[name].update(vals)

        if (
            len(authors) != 1
            or len(types) > 1
            or any(
                len(v) > 1
                for v in ids.values()
            )
        ):
            plan.hold(
                "work_group_conflict",
                left_group=a,
                right_group=b,
            )
            continue

        groups[a] = combined
        del groups[b]

        for i in combined:
            owner[i] = a

    return groups, owner, index


# =========================================================
# 4. 도서와 원작 그룹 연결
# =========================================================

def attach_books(
    works,
    books,
    owner,
    index,
    plan,
):
    matches = defaultdict(list)

    for m in match_records(works, books):
        if m["auto_merge_eligible"]:
            matches[
                m["right"]["content_id"]
            ].append(m)

    attached = defaultdict(list)

    for cid, ms in matches.items():
        gs = {
            owner[index[id(m["left"])]]
            for m in ms
        }

        if len(gs) != 1:
            plan.hold(
                "ambiguous_book_work",
                content_id=cid,
                candidate_groups=sorted(gs),
            )
            continue

        attached[
            next(iter(gs))
        ].extend(ms)

    return attached


# =========================================================
# 5. 원작자 식별
# =========================================================

def resolve_person(
    plan,
    w,
    r,
    matches,
    work_people,
):
    cid = w["content_id"]
    credit_id = r["credit_id"]

    raw_name = clean(
        r["author_name"]
    )

    name = normalize_author(
        raw_name
    )

    pid = clean(
        r["person_id"]
    )

    if not name:
        plan.hold(
            "missing_original_author",
            content_id=cid,
            credit_id=credit_id,
        )
        return None

    candidates = set(
        plan.credit_people[
            (cid, str(credit_id))
        ]
    )

    if pid:
        candidates.update(
            plan.kmdb_people[pid]
        )

    candidates = {
        plan.root(x)
        for x in candidates
    }

    if len(candidates) > 1:
        plan.hold(
            "conflicting_credit_identity",
            content_id=cid,
            credit_id=credit_id,
            candidates=sorted(candidates),
        )
        return None

    p = next(
        iter(candidates),
        None,
    )

    if p is not None and pid:
        known = plan.identifiers(
            p,
            "kmdb",
        )

        if known and known != {pid}:
            plan.hold(
                "kmdb_identifier_conflict",
                credit_id=credit_id,
                entity_id=p,
                source_person_id=pid,
                existing_ids=sorted(known),
            )
            return None

    book_ids = set()
    verified_book_ids = set()

    for m in matches:
        if (
            m["left"] is not w
            or name not in m["shared_authors"]
        ):
            continue

        b = m["right"]

        for eid in b[
            "author_entity_ids"
        ].get(name, set()):
            root = plan.root(eid)

            book_ids.add(root)

            statuses = b[
                "author_entity_statuses"
            ].get(
                (name, eid),
                set(),
            )

            if (
                ("verified", "checked") in statuses
                and plan.has_book_identity(root)
            ):
                verified_book_ids.add(root)

    if len(book_ids) > 1:
        plan.hold(
            "conflicting_book_authors",
            credit_id=credit_id,
            candidates=sorted(book_ids),
        )

        # 도서 저자 연결은 보류하되,
        # 독립적으로 확인된 KMDb 인물은 유지한다.
        verified_book_ids.clear()

    b = (
        next(iter(verified_book_ids))
        if len(verified_book_ids) == 1
        else None
    )

    if p is not None and b is not None:
        if plan.root(p) != plan.root(b):
            merged = plan.merge_people(
                p,
                b,
            )

            if merged is not None:
                p = merged

    elif p is None and b is not None:
        if pid:
            known = plan.identifiers(
                b,
                "kmdb",
            )

            if known and known != {pid}:
                plan.hold(
                    "book_kmdb_identity_conflict",
                    credit_id=credit_id,
                    entity_id=b,
                )
                b = None

        p = b

    # 동일한 원작 내부의 이름 기반 재사용
    if p is None:
        local = {
            plan.root(x)
            for x in work_people[name]
        }

        if pid:
            local = {
                x
                for x in local
                if (
                    not plan.identifiers(x, "kmdb")
                    or plan.identifiers(x, "kmdb")
                    == {pid}
                )
            }

        if len(local) == 1:
            p = next(iter(local))

        elif len(local) > 1:
            plan.hold(
                "ambiguous_local_author",
                credit_id=credit_id,
                candidates=sorted(local),
            )
            return None

    # 기존 인물과 이름만 같다는 이유로 재사용하지 않는다.
    if p is None:
        p = plan.new_entity(
            raw_name,
            "PERSON",
        )

    if p is None:
        return None

    p = plan.root(p)

    if pid:
        plan.add_identifier(
            p,
            "kmdb",
            pid,
        )

    work_people[name].add(p)

    plan.credit_people[
        (cid, str(credit_id))
    ].add(p)

    return p


# =========================================================
# 6. 원작 관계 계획 생성
# =========================================================

def build_load_plan(conn):
    plan = LoadPlan(conn)

    rows = fetch_kmdb_originals(conn)

    books = build_records(
        fetch_books(conn),
        "book",
    )

    works = build_records(
        rows,
        "kmdb",
    )

    plan.stats["kmdb_credit_rows"] = len(rows)
    plan.stats["book_records"] = len(books)
    plan.stats["work_records"] = len(works)

    credits = {}

    for r in rows:
        key = (
            r["content_id"],
            r["credit_id"],
        )

        if key in credits and credits[key] != r:
            raise RuntimeError(
                f"Conflicting credit records: {key}"
            )

        credits[key] = r

    groups, owner, index = group_original_works(
        works,
        plan,
    )

    attached = attach_books(
        works,
        books,
        owner,
        index,
        plan,
    )

    plan.stats["work_groups"] = len(groups)

    for g, indices in sorted(
        groups.items()
    ):
        ws = [
            works[i]
            for i in sorted(indices)
        ]

        old = set()

        for w in ws:
            old.update(
                plan.existing_work_index[
                    (
                        w["content_id"],
                        w["title_key"],
                    )
                ]
            )

        old = {
            plan.root(eid)
            for eid in old
        }

        if len(old) > 1:
            plan.hold(
                "multiple_existing_works",
                work_ids=sorted(old),
                content_ids=sorted({
                    w["content_id"]
                    for w in ws
                }),
            )
            continue

        title = strip_outer_brackets(
            sorted(
                ws[0]["raw_titles"],
                key=lambda x: (
                    len(x),
                    x,
                ),
            )[0].strip()
        )

        if old:
            wid = next(iter(old))

            plan.stats[
                "reused_WORK"
            ] += 1

        else:
            wid = plan.new_entity(
                title,
                "WORK",
            )

        if wid is None:
            continue

        print(
            f"[WORK] {wid}: {title}"
        )

        ms = attached.get(g, [])

        work_people = defaultdict(set)

        # 인물 식별 실패 여부와 관계없이
        # 원작 작품의 직접 근거는 보존한다.
        for w in ws:
            cid = w["content_id"]

            for credit_id in sorted(
                w["credit_ids"]
            ):
                r = credits[
                    (cid, credit_id)
                ]

                ref = (
                    f"kmdb_credit:{credit_id}"
                )

                loc = dict(r)

                loc["work_entity_id"] = wid

                loc["matched_book_ids"] = sorted({
                    m["right"]["content_id"]
                    for m in ms
                    if m["left"] is w
                })

                p = resolve_person(
                    plan,
                    w,
                    r,
                    ms,
                    work_people,
                )

                if p is not None:
                    loc[
                        "resolved_person_id"
                    ] = p

                plan.request_relation(
                    cid=cid,
                    eid=wid,
                    role="original_story",
                    verified=True,
                    source="kmdb",
                    ref=ref,
                    loc=loc,
                )

                if p is None:
                    continue

                # 원작자 검증을 도서 연결 여부와 분리한다.
                plan.request_relation(
                    cid=cid,
                    eid=p,
                    role="original_author",
                    verified=True,
                    source="kmdb",
                    ref=ref,
                    loc=loc,
                )

                plan.request_written_by(
                    wid,
                    p,
                    ref,
                )

            for alias in sorted(
                w["raw_titles"]
            ):
                if alias == title:
                    continue

                plan.request_alias(
                    wid,
                    alias,
                    f"kmdb_content:{cid}",
                )

        # 도서와 원작 작품 연결
        for m in ms:
            b = m["right"]
            w = m["left"]

            verified = True

            # 모든 공통 저자에 대해
            # 단일 대표 인물 및 검증된 저자 관계를 요구한다.
            for author in m["shared_authors"]:
                ids = b[
                    "author_entity_ids"
                ].get(
                    author,
                    set(),
                )

                canonical_ids = {
                    plan.root(eid)
                    for eid in ids
                }

                if len(canonical_ids) != 1:
                    verified = False
                    break

                if not any(
                    (
                        "verified",
                        "checked",
                    ) in b[
                        "author_entity_statuses"
                    ].get(
                        (author, eid),
                        set(),
                    )
                    for eid in ids
                ):
                    verified = False
                    break

            loc = {
                "book_content_id": b["content_id"],
                "kmdb_content_id": w["content_id"],
                "credit_ids": sorted(
                    w["credit_ids"]
                ),
                "shared_authors": sorted(
                    m["shared_authors"]
                ),
                "author_entity_ids": {
                    a: sorted(
                        b["author_entity_ids"][a]
                    )
                    for a in m["shared_authors"]
                },
                "author_statuses": {
                    a: sorted(
                        b["author_statuses"][a]
                    )
                    for a in m["shared_authors"]
                },
                "match_type": m["match_type"],
                "author_set_equal": m[
                    "author_set_equal"
                ],
                "type_compatible": m[
                    "type_compatible"
                ],
            }

            ref = (
                f"original_work:"
                f"{w['content_id']}:"
                f"{b['content_id']}"
            )

            plan.request_relation(
                cid=b["content_id"],
                eid=wid,
                role="represents_work",
                verified=verified,
                source="kmdb_nlk",
                ref=ref,
                loc=loc,
            )

    plan.finalize()

    return plan


# =========================================================
# 7. 실행
# =========================================================

def run(conn, apply):
    plan = build_load_plan(conn)

    plan.print_summary()

    if apply:
        plan.apply()

        print(
            "[APPLY] Validated plan executed."
        )

    else:
        print(
            "[DRY-RUN] No database changes."
        )


def main():
    parser = argparse.ArgumentParser()

    mode = parser.add_mutually_exclusive_group()

    mode.add_argument(
        "--dry-run",
        action="store_true",
    )

    mode.add_argument(
        "--apply",
        action="store_true",
    )

    args = parser.parse_args()

    with connect_db() as conn:
        if args.apply:
            conn.execute(
                "SET default_transaction_read_only = off"
            )

        with conn.transaction():
            if args.apply:
                conn.execute("""
                    LOCK TABLE
                        public.entity,
                        public.content_entity,
                        public.content_entity_evidence,
                        public.entity_alias,
                        public.entity_relation,
                        public.screen_person_identity_map
                    IN SHARE ROW EXCLUSIVE MODE
                """)

            else:
                conn.execute(
                    "SET TRANSACTION "
                    "ISOLATION LEVEL REPEATABLE READ, "
                    "READ ONLY"
                )

            run(
                conn,
                args.apply,
            )

    print(
        "[DONE]",
        "committed"
        if args.apply
        else "read-only preview",
    )


if __name__ == "__main__":
    main()