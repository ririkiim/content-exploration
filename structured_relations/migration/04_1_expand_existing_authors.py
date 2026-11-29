"""Verify additional book-author relationships without writing to PostgreSQL.

A relation's evidence array contains one item per matched NLK bibliography and
authority (and per ISBN in direct matches). Each item preserves its local role
occurrences, exact ISBN/edition matches, creator directions, and query inputs
and origins. For title matches the ISBN/edition match arrays are empty. The
top-level book_uri, authority_uri, matched_title and title_match summarize the
first item. run_id ties output files to the summary, which is published last.
"""

import argparse
import csv
import json
import os
import re
import sys
import time
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path
from uuid import uuid4

import psycopg
import requests
from dotenv import load_dotenv
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from structured_relations.extraction.person.book.title_normalization import (
    MATCH_SCORES,
    compare_titles,
    title_variants,
)

POLICY = "book-author-expansion-v1"
OLD_VERSION = "paper-creator-20261121"
QUERY_VERSION = "book-author-authority-search-v1"
DATA = ROOT / "structured_relations/data/author_authority"
OUTPUT = ROOT / "structured_relations/data/migration/author_expansion"
INTEGRATED_DB = "content_exploration_shared_20261128"
BASE = "http://lod.nl.go.kr/resource/"
NLON = "http://lod.nl.go.kr/ontology/"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
KAC = re.compile(r"KAC[0-9A-Z]+")
ROLES = {
    ("author", "EXPLICIT"), ("author", "EXPLICIT_COMPOSITE"),
    ("original_author", "EXPLICIT"), ("comic_creator", "EXPLICIT_COMPOSITE"),
}
STRONG = {"exact_title", "normalized_title"}
PREFIX = """PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
PREFIX nlon: <http://lod.nl.go.kr/ontology/>
PREFIX bibo: <http://purl.org/ontology/bibo/>
PREFIX dcterms: <http://purl.org/dc/terms/>
PREFIX foaf: <http://xmlns.com/foaf/0.1/>
PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
PREFIX owl: <http://www.w3.org/2002/07/owl#>
"""
NAMES = ("http://xmlns.com/foaf/0.1/name",
         "http://www.w3.org/2004/02/skos/core#prefLabel",
         "http://www.w3.org/2004/02/skos/core#altLabel",
         "http://www.w3.org/2000/01/rdf-schema#label")


def name_keys(value):
    name = " ".join(unicodedata.normalize("NFKC", value or "").casefold().split())
    forms = [name]
    if name.count(",") == 1:
        family, given = name.split(",")
        forms.append(f"{given} {family}")
    return {key for form in forms if (key := re.sub(r"[\s.,·ㆍ・･]", "", form))}


def strings(value):
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str) and item.strip()]
    return []


def valid_isni(value):
    value = re.sub(r"[\s-]", "", value).upper()
    if not re.fullmatch(r"[0-9]{15}[0-9X]", value):
        return None
    total = 0
    for digit in value[:15]:
        total = (total + int(digit)) * 2
    check = (12 - total % 11) % 11
    return value if value[-1] == ("X" if check == 10 else str(check)) else None


def isbn_forms(value):
    """Validate local ISBN-13 and return its usable catalogue query forms."""
    value = re.sub(r"[\s-]", "", value or "")
    if not re.fullmatch(r"97[89][0-9]{10}", value):
        return ()
    if sum(int(c) * (1 + 2 * (i % 2)) for i, c in enumerate(value)) % 10:
        return ()
    if not value.startswith("978"):
        return (value,)
    body = value[3:-1]
    check = -sum(int(c) * (10 - i) for i, c in enumerate(body)) % 11
    return value, body + ("X" if check == 10 else str(check))


def isbn_from_lod(value):
    """Validate a bibliographic ISBN and return ISBN-13, also for ISBN-10."""
    value = re.sub(r"[\s-]", "", value.split("(", 1)[0]).upper()
    if re.fullmatch(r"[0-9]{9}[0-9X]", value):
        body = "978" + value[:9]
        check = -sum(int(c) * (1 + 2 * (i % 2)) for i, c in enumerate(body)) % 10
        forms = isbn_forms(body + str(check))
        return forms[0] if value in forms else None
    forms = isbn_forms(value)
    return forms[0] if forms else None


def kac_code(value):
    value = value.strip().removeprefix(BASE).upper()
    return value if KAC.fullmatch(value) else None


def uri_kac(value):
    return kac_code(value) if value.startswith(BASE) else None


def local_uri(value):
    return bool(re.fullmatch(re.escape(BASE) + r"[A-Za-z0-9_-]+", value))


def read_jsonl(path):
    if path.exists():
        with path.open(encoding="utf-8-sig") as stream:
            for line in stream:
                if line.strip():
                    yield json.loads(line)


def read_manual(path):
    if not path.exists():
        return []
    for encoding in ("utf-8-sig", "cp949"):
        try:
            with path.open(encoding=encoding, newline="") as stream:
                return list(csv.DictReader(stream))
        except UnicodeDecodeError:
            if encoding == "cp949":
                raise


def identity(kacs, isnis):
    return {
        "kac_ids": sorted({code for value in strings(kacs) if (code := kac_code(value))}),
        "isni": sorted({code for value in strings(isnis) if (code := valid_isni(value))}),
        "invalid_isni": sorted({value for value in strings(isnis) if not valid_isni(value)}),
        "invalid_kac": sorted({value for value in strings(kacs) if not kac_code(value)}),
    }


def load_database():
    load_dotenv(ROOT / ".env")
    url, database = os.getenv("DATABASE_URL"), os.getenv("INTEGRATED_DATABASE_NAME")
    if not url or database != INTEGRATED_DB:
        raise RuntimeError("DATABASE_URL or the expected INTEGRATED_DATABASE_NAME is missing.")
    conninfo = make_conninfo(url, dbname=database)
    try:
        conn = psycopg.connect(conninfo, row_factory=dict_row, connect_timeout=8)
    except (psycopg.OperationalError, psycopg.ProgrammingError):
        raise RuntimeError("Could not connect to the integrated PostgreSQL database. Check Docker and DATABASE_URL.") from None
    with conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        actual = conn.execute(
            "SELECT current_database() AS db, current_setting('transaction_read_only') AS read_only"
        ).fetchone()
        if actual != {"db": database, "read_only": "on"}:
            raise RuntimeError("Expected an explicitly read-only connection to the integrated database.")
        invalid = conn.execute("""
            SELECT e.entity_id, e.canonical_entity_id, e.entity_type,
                   r.entity_type AS representative_type, r.canonical_entity_id AS next_id
            FROM public.entity e
            LEFT JOIN public.entity r ON r.entity_id = COALESCE(e.canonical_entity_id, e.entity_id)
            WHERE (e.entity_type = 'PERSON' OR r.entity_type = 'PERSON')
              AND (r.entity_id IS NULL OR r.entity_type IS DISTINCT FROM e.entity_type
                   OR r.canonical_entity_id IS NOT NULL)
            LIMIT 10
        """).fetchall()
        if invalid:
            raise RuntimeError(f"Invalid PERSON canonical mappings: {invalid}")
        relations = conn.execute("""
            SELECT ce.content_entity_id, ce.content_id, ce.entity_id,
                   ce.fact_status, ce.evidence_status, e.entity_type,
                   COALESCE(e.canonical_entity_id, e.entity_id) AS canonical_entity_id,
                   r.entity_name
            FROM public.content_entity ce
            JOIN public.content c USING (content_id)
            JOIN public.entity e USING (entity_id)
            JOIN public.entity r ON r.entity_id = COALESCE(e.canonical_entity_id, e.entity_id)
            WHERE c.content_type = 'book' AND ce.link_role = 'author'
            ORDER BY ce.content_entity_id
        """).fetchall()
        if any(row["entity_type"] != "PERSON" for row in relations):
            raise RuntimeError("Non-PERSON entity on an existing book-author relation.")
        eligible = [r for r in relations if r["fact_status"] != "rejected"
                    and r["evidence_status"] != "insufficient"]
        roots = sorted({r["canonical_entity_id"] for r in eligible})
        members = conn.execute("""
            SELECT entity_id, entity_name,
                   COALESCE(canonical_entity_id, entity_id) AS canonical_entity_id
            FROM public.entity
            WHERE entity_type = 'PERSON'
              AND COALESCE(canonical_entity_id, entity_id) = ANY(%s::bigint[])
            ORDER BY entity_id
        """, (roots,)).fetchall()
        aliases = conn.execute("""
            SELECT a.entity_id, a.alias_text, a.status, a.source, a.source_ref,
                   COALESCE(e.canonical_entity_id, e.entity_id) AS canonical_entity_id
            FROM public.entity_alias a JOIN public.entity e USING (entity_id)
            WHERE e.entity_type = 'PERSON'
              AND COALESCE(e.canonical_entity_id, e.entity_id) = ANY(%s::bigint[])
            ORDER BY a.alias_id
        """, (roots,)).fetchall()
        evidence = conn.execute("""
            SELECT evidence_id, content_entity_id, source_name, source_ref,
                   evidence_location, quote_valid
            FROM public.content_entity_evidence
            WHERE content_entity_id = ANY(%s::bigint[])
            ORDER BY evidence_id
        """, ([r["content_entity_id"] for r in eligible],)).fetchall()
        editions = conn.execute("""
            SELECT be.content_id, be.book_edition_id, be.isbn13, c.title
            FROM serving_v1.book_edition be JOIN serving_v1.content c USING (content_id)
            WHERE c.content_type = 'book'
            ORDER BY be.content_id, be.book_edition_id
        """).fetchall()
        occurrences = conn.execute("""
            SELECT content_id, book_edition_id, author_name, author_role, role_basis,
                   author_candidate_id, identity_status, identity_risk, source, rule_version
            FROM book_ingestion.v_book_author_catalogue_v1
            ORDER BY content_id, book_edition_id, author_name, author_role, role_basis
        """).fetchall()
        conn.rollback()
    return actual["db"], relations, eligible, members, aliases, evidence, editions, occurrences


def authority_fields(rows):
    names, isnis = set(), set()
    for row in rows:
        predicate, value = row["predicate"], row["value"]
        if predicate in NAMES:
            names.add(value)
        if predicate == NLON + "isni":
            isnis.add(value)
        if predicate == "http://www.w3.org/2002/07/owl#sameAs":
            match = re.search(r"isni\.org/isni/([0-9Xx\s-]+)$", value)
            if match:
                isnis.add(match[1])
    return names, isnis


def historical_records():
    """Read identifier claims, with current-book bridge fields where available."""
    for filename, key_fields in (
        ("04_author_merged.jsonl", ("kac_ids", "isni")),
        ("05_4_auto_candidates.jsonl", ("selected_kac_ids", "selected_isni")),
    ):
        for index, row in enumerate(read_jsonl(DATA / filename), 1):
            yield filename, index, row.get("isbn13"), row.get("author_name"), (
                identity(*(row.get(field) for field in key_fields))
            ), True
    for row in read_manual(DATA / "05_4_manual_authors.csv"):
        approved = (
            (row.get("review_status") or "").strip().casefold() in {"approved", "verified"}
            and (row.get("same_person_confirmed") or "").strip().casefold() in {"yes", "true"}
        )
        yield "05_4_manual_authors.csv", row["manual_author_id"], None, row["review_author_name"], (
            identity(row.get("verified_kac"), row.get("verified_isni"))
        ), approved


def build_profiles(eligible, members, aliases, evidence, editions, cache):
    relations = {r["content_entity_id"]: r for r in eligible}
    profiles = {
        r["canonical_entity_id"]: {
            "canonical_entity_id": r["canonical_entity_id"],
            "entity_name": r["entity_name"], "members": [], "aliases": [],
            "kac_ids": set(), "isni": set(), "conflicts": set(),
            "identifier_evidence": [], "proposed_evidence": [],
            "corroborating_evidence": [], "existing_relation_ids": [],
        } for r in eligible
    }
    names = defaultdict(set)
    for row in members:
        eid = row["canonical_entity_id"]
        profiles[eid]["members"].append(row)
        names[eid].add(row["entity_name"])
    for row in aliases:
        eid = row["canonical_entity_id"]
        profiles[eid]["aliases"].append(row)
        if row["status"] == "verified":
            names[eid].add(row["alias_text"])
    owners = defaultdict(set)
    anchors = defaultdict(set)
    editions_by_id = {r["book_edition_id"]: r for r in editions}
    for row in eligible:
        profiles[row["canonical_entity_id"]]["existing_relation_ids"].append(row["content_entity_id"])
    for row in evidence:
        relation = relations[row["content_entity_id"]]
        eid = relation["canonical_entity_id"]
        p = profiles[eid]
        loc = row["evidence_location"]
        if not isinstance(loc, dict) or row["source_name"] not in {"nlk_lod", "manual_review"}:
            continue
        ids = identity(loc.get("kac_ids"), loc.get("isni"))
        item = {
            **ids, "source": row["source_name"], "source_ref": row["source_ref"],
            "evidence_id": row["evidence_id"], "content_entity_id": row["content_entity_id"],
            "content_id": relation["content_id"], "entity_id": relation["entity_id"],
            "fact_status": relation["fact_status"], "evidence_status": relation["evidence_status"],
            "book_edition_id": loc.get("book_edition_id"), "isbn13": loc.get("isbn13"),
        }
        if (relation["fact_status"], relation["evidence_status"]) != ("verified", "checked") or row["quote_valid"] is False:
            p["proposed_evidence"].append(item)
            continue
        p["identifier_evidence"].append(item)
        p["kac_ids"].update(ids["kac_ids"])
        p["isni"].update(ids["isni"])
        if ids["invalid_isni"] or ids["invalid_kac"]:
            p["conflicts"].add("invalid_db_identifier")
        source_name = loc.get("source_author_name")
        if isinstance(source_name, str) and source_name.strip():
            names[eid].add(source_name)
        edition = editions_by_id.get(loc.get("book_edition_id"))
        forms = isbn_forms(edition["isbn13"]) if edition else ()
        if (loc.get("match_method") == "isbn_direct" and forms and edition["content_id"] == relation["content_id"]
                and forms[0] in isbn_forms(loc.get("isbn13"))):
            for name in (names[eid] if not source_name else {source_name}):
                for key in name_keys(name):
                    anchors[forms[0], key].add((eid, relation["content_id"]))
    for eid, profile in profiles.items():
        for key in ("kac_ids", "isni"):
            for code in profile[key]:
                owners[key, code].add(eid)
    for filename, reference, isbn, name, ids, approved in historical_records():
        forms = isbn_forms(isbn)
        related = set()
        if forms:
            related = {item for key in name_keys(name) for item in anchors[forms[0], key]}
        id_owners = {eid for key in ("kac_ids", "isni") for code in ids[key]
                     for eid in owners[key, code]}
        if len(related) == 1:
            eid, _ = next(iter(related))
        elif not related and len(id_owners) == 1:
            eid = next(iter(id_owners))
        else:
            continue
        p = profiles[eid]
        claim = {"source": filename, "reference": reference, "isbn13": isbn, **ids,
                 "bridge": "verified_local_edition_and_author" if related else "verified_db_identifier"}
        if not approved:
            p["corroborating_evidence"].append({**claim, "accepted": False})
            continue
        apply_claim(p, claim, id_owners - {eid})
    for eid, p in profiles.items():
        for code in sorted(p["kac_ids"]):
            rows, refs = cache.authority_rows(BASE + code)
            labels, isnis = authority_fields(rows)
            if isnis:
                apply_claim(p, {"source": "authority_cache", "references": refs,
                                **identity(code, sorted(isnis))}, set())
            if labels:
                names[eid].update(labels)
        for item in p["proposed_evidence"]:
            # Proposed identifiers can flag a contradiction, never establish one.
            if any(item[key] and p[key] and set(item[key]).isdisjoint(p[key])
                   for key in ("kac_ids", "isni")):
                p["conflicts"].add("proposed_evidence_disagrees")
        if len(p["kac_ids"]) > 1 or len(p["isni"]) > 1:
            p["conflicts"].add("multiple_trusted_identifiers")
    final_owners = defaultdict(set)
    for eid, p in profiles.items():
        for key in ("kac_ids", "isni"):
            for value in p[key]:
                final_owners[key, value].add(eid)
    for (key, _), eids in final_owners.items():
        if len(eids) > 1:
            for eid in eids:
                profiles[eid]["conflicts"].add(f"shared_{key}_across_representatives")
    for eid, p in profiles.items():
        p["trusted_names"] = sorted(names[eid])
        for key in ("kac_ids", "isni", "conflicts"):
            p[key] = sorted(p[key])
    return profiles


def apply_claim(profile, claim, other_owners):
    conflict = bool(other_owners or claim["invalid_isni"] or claim["invalid_kac"])
    for key in ("kac_ids", "isni"):
        if claim[key] and profile[key] and set(claim[key]) != profile[key]:
            conflict = True
    profile["corroborating_evidence"].append({**claim, "accepted": not conflict})
    if conflict:
        profile["conflicts"].add("corroborating_identifiers_disagree")
    else:
        for key in ("kac_ids", "isni"):
            profile[key].update(claim[key])


def build_candidates(profiles, relations, editions, occurrences, selected):
    edition_map, name_index, candidates = defaultdict(list), defaultdict(set), {}
    existing = {(r["content_id"], r["canonical_entity_id"]) for r in relations}
    excluded = Counter()
    for r in editions:
        forms = isbn_forms(r["isbn13"])
        edition_map[r["content_id"]].append({
            "book_edition_id": r["book_edition_id"], "isbn13": forms[0] if forms else None,
            "isbn_forms": forms, "title": r["title"],
        })
    for eid, profile in profiles.items():
        for name in profile["trusted_names"]:
            for key in name_keys(name):
                name_index[key].add(eid)
    for occurrence in occurrences:
        if (occurrence["author_role"], occurrence["role_basis"]) not in ROLES:
            excluded["non_explicit_or_unsupported_role_occurrences"] += 1
            continue
        cid = occurrence["content_id"]
        if not edition_map[cid]:
            excluded["without_active_edition_occurrences"] += 1
            continue
        eids = {eid for key in name_keys(occurrence["author_name"]) for eid in name_index[key]}
        for eid in sorted(eids & selected):
            if (cid, eid) in existing:
                excluded["existing_author_occurrence_matches"] += 1
                continue
            candidate = candidates.setdefault((cid, eid), {
                "content_id": cid, "canonical_entity_id": eid,
                "entity_name": profiles[eid]["entity_name"], "link_role": "author",
                "title": edition_map[cid][0]["title"], "editions": edition_map[cid],
                "occurrences": [],
            })
            candidate["occurrences"].append({**occurrence, "name_match_representatives": sorted(eids)})
    return [candidates[key] for key in sorted(candidates)], excluded


PAPER_FILTER = """
    ?book a nlon:Book ; a nlon:OfflineMaterial .
    FILTER NOT EXISTS { ?book a nlon:OnlineMaterial . }
"""
NAME_PREDICATES = "foaf:name skos:prefLabel skos:altLabel rdfs:label"


def query_spec(kind, keys):
    """Return the SPARQL and optional binding used to partition a batch."""
    if kind == "isbn":
        values = " ".join(json.dumps(key, ensure_ascii=False) for key in keys)
        return f"""SELECT DISTINCT ?isbn ?book WHERE {{
            VALUES ?isbn {{ {values} }} ?book bibo:isbn ?isbn .
        }}""", "isbn"
    if kind in {"book_detail", "inverse_creator", "authority"}:
        values = " ".join(f"<{key}>" for key in keys)
        if kind == "book_detail":
            return f"""SELECT DISTINCT ?book ?predicate ?value WHERE {{
                VALUES ?book {{ {values} }}
                VALUES ?predicate {{
                    dcterms:title dcterms:alternative rdfs:label dcterms:creator bibo:isbn rdf:type
                }}
                ?book ?predicate ?value .
            }}""", "book"
        if kind == "inverse_creator":
            return f"""SELECT DISTINCT ?book ?author WHERE {{
                VALUES ?book {{ {values} }} ?author nlon:create ?book .
            }}""", "book"
        return f"""SELECT DISTINCT ?author ?predicate ?value WHERE {{
            VALUES ?author {{ {values} }}
            VALUES ?predicate {{ {NAME_PREDICATES} nlon:isni owl:sameAs }}
            ?author ?predicate ?value .
        }}""", "author"
    if kind == "author_title":
        values = " ".join(f"(<{author}> {json.dumps(title, ensure_ascii=False)})" for author, title in keys)
        return f"""SELECT DISTINCT ?author ?book ?matched_title WHERE {{
            VALUES (?author ?matched_title) {{ {values} }}
            {{ ?author nlon:create ?book . }} UNION {{ ?book dcterms:creator ?author . }}
            VALUES ?predicate {{ dcterms:title dcterms:alternative }}
            ?book ?predicate ?matched_title . {PAPER_FILTER}
        }}""", ("author", "matched_title")
    if kind != "title_search":
        raise ValueError(f"Unsupported query kind: {kind}")
    values = " ".join(json.dumps(key, ensure_ascii=False) for key in keys)
    return f"""SELECT DISTINCT ?book ?matched_title WHERE {{
        VALUES ?matched_title {{ {values} }}
        VALUES ?predicate {{ dcterms:title dcterms:alternative }}
        ?book ?predicate ?matched_title . {PAPER_FILTER}
    }}""", "matched_title"


def binding_key(row, binding):
    return tuple(row[field] for field in binding) if isinstance(binding, tuple) else row[binding]


def cache_key(kind, key):
    return json.dumps([kind, key], ensure_ascii=False, sort_keys=True)


class LodCache:
    """Keep trusted query coverage separate from usable historical observations."""

    def __init__(self, path, fetch=False, delay=1.5, max_requests=0, retry_structural=False):
        self.path = path
        self.fetch = fetch
        self.delay = delay
        self.max_requests = max_requests
        self.retry_structural = retry_structural
        self.request_counts = Counter()
        self.request_seconds = Counter()
        self.structural_deferred = set()
        self.requests = 0
        self.errors = 0
        self.last_request = None
        self.session = requests.Session() if fetch else None
        self.endpoint = os.getenv("NL_LOD_ENDPOINT") if fetch else None
        if fetch and not self.endpoint:
            raise RuntimeError("NL_LOD_ENDPOINT is missing for --fetch.")
        self.entries = {}
        self.isbn_bibliographies = defaultdict(set)
        self.cache_line = 0
        self.hints = defaultdict(list)
        self.used = {}
        self.missing = {}
        self.failures = {}
        self.prior_failures = {}
        self.attempted = set()
        self.candidate_failures = set()
        self.candidate_missing = {}
        self.budget_deferred = set()
        self.isni_owners = defaultdict(set)
        self.load_existing()
        if path.exists():
            with path.open("rb+" if fetch else "rb") as stream:
                while raw := stream.readline():
                    if not raw.endswith(b"\n"):
                        # An interrupted append is not a committed response.
                        if fetch:
                            stream.truncate(stream.tell() - len(raw))
                        break
                    self.cache_line += 1
                    row = json.loads(raw)
                    if row.get("version") != POLICY:
                        continue
                    kind, key = json.loads(row["cache_key"])
                    if row.get("status") == "ok":
                        self.put(kind, key, row["rows"], path.name, self.cache_line, "expansion_cache")
                        self.prior_failures.pop(cache_key(kind, key), None)
                    elif row.get("status") == "error":
                        self.prior_failures[cache_key(kind, key)] = row["error"]

        if not retry_structural:
            self.failures.update({k: v for k, v in self.prior_failures.items()
                                  if v == "possible_response_truncation" and k not in self.entries})

    def put(self, kind, key, rows, source, line, origin="historical"):
        if len(rows) < 100:
            token = cache_key(kind, key)
            if kind == "book_detail":
                previous = self.entries.get(token)
                for isbn in self.detail_isbns(previous[0] if previous else []):
                    self.isbn_bibliographies[isbn].discard(key)
                for isbn in self.detail_isbns(rows):
                    self.isbn_bibliographies[isbn].add(key)
            self.entries[token] = (
                rows, {"source": source, "line": line, "origin": origin,
                       "kind": kind, "key": key},
            )

    @staticmethod
    def detail_isbns(rows):
        return {isbn for row in rows if row["predicate"] == "http://purl.org/ontology/bibo/isbn"
                and (isbn := isbn_from_lod(row["value"]))}

    def load_existing(self):
        for filename, kind, field in (
            ("isbn_lookup_raw.jsonl", "isbn", "isbn"),
            ("book_creator_raw.jsonl", "book_creator", "book"),
            ("book_inverse_raw.jsonl", "inverse_creator", "book"),
            ("03_book_detail_raw.jsonl", "book_detail", "book"),
            ("03_book_inverse_raw.jsonl", "inverse_creator", "book"),
            ("03_title_lookup_raw.jsonl", "title_search", "title"),
            ("author_alias_raw.jsonl", "authority", "author"),
        ):
            for line, row in enumerate(read_jsonl(DATA / filename), 1):
                key = row[field]
                if row.get("status") != "ok":
                    continue
                if row.get("version") == OLD_VERSION:
                    self.put(kind, key, row["rows"], filename, line)
                    continue
                if kind == "authority" and "labels" in row:
                    self.hints[cache_key(kind, key)].extend(
                        {"predicate": r["predicate"], "value": r["label"]}
                        for r in row["labels"]
                    )
                if kind == "isbn" and not row.get("version"):
                    self.hints[cache_key(kind, key)].extend(
                        {"book": r["book"], "isbn": key} for r in row["rows"] if r.get("book")
                    )
        filename = "05_3_query_cache.jsonl"
        for line, row in enumerate(read_jsonl(DATA / filename), 1):
            if row.get("version") == QUERY_VERSION and row.get("status") == "ok":
                kind, key = json.loads(row["cache_key"])
                self.put(kind, key, row["rows"], filename, line)

    def get(self, kind, key):
        token = cache_key(kind, key)
        entry = self.entries.get(token)
        if entry is None:
            self.missing[token] = (kind, key)
            self.candidate_missing[token] = (kind, key)
            if token in self.failures:
                self.candidate_failures.add(self.failures[token])
            return [], None
        rows, ref = entry
        self.used[token] = ref["origin"]
        self.missing.pop(token, None)
        self.candidate_missing.pop(token, None)
        return rows, ref

    def authority_rows(self, uri):
        token = cache_key("authority", uri)
        if token in self.entries:
            rows, ref = self.get("authority", uri)
            return rows, [ref]
        hints = self.hints.get(token, [])
        return hints, [{"source": "author_alias_raw.jsonl", "key": uri, "coverage": "labels_only"}] if hints else []

    def fetch_missing(self, kind, keys, batch_size=3):
        if not self.fetch:
            return
        pending = {}
        for key in keys:
            token = cache_key(kind, key)
            if token in self.entries or token in self.attempted:
                continue
            if not self.retry_structural and self.prior_failures.get(token) == "possible_response_truncation":
                self.structural_deferred.add(token)
                self.failures[token] = "possible_response_truncation"
                continue
            pending[token] = key
        batch_size = {"isbn": 12, "title_search": 6, "author_title": 6}.get(kind, batch_size)
        keys = [pending[token] for token in sorted(pending)]
        for start in range(0, len(keys), batch_size):
            if self.requests >= self.max_requests:
                self.budget_deferred.update(cache_key(kind, key) for key in keys[start:])
                break
            self.run_query(kind, keys[start:start + batch_size])

    def request(self, query):
        reason = "request_budget_exhausted"
        for _ in range(2):
            if self.requests >= self.max_requests:
                break
            if self.last_request is not None:
                time.sleep(max(0, self.delay - (time.monotonic() - self.last_request)))
            self.requests += 1
            try:
                response = self.session.get(
                    self.endpoint, params={"query": PREFIX + query, "format": "application/sparql-results+json"},
                    headers={"Accept": "application/sparql-results+json"}, timeout=(10, 60),
                )
                response.raise_for_status()
                rows = [{key: item["value"] for key, item in row.items()}
                        for row in response.json()["results"]["bindings"]]
                if len(rows) < 100:
                    return rows, None
                self.errors += 1
                return None, "possible_response_truncation"
            except (requests.RequestException, ValueError, KeyError, TypeError):
                reason = "http_or_sparql_response_error"
            finally:
                self.last_request = time.monotonic()
            self.errors += 1
        return None, reason

    def run_query(self, kind, keys):
        if self.requests >= self.max_requests:
            self.budget_deferred.update(cache_key(kind, key) for key in keys)
            return
        query, binding = query_spec(kind, keys)
        started = time.monotonic()
        before = self.requests
        rows, reason = self.request(query)
        self.request_counts[kind] += self.requests - before
        self.request_seconds[kind] += time.monotonic() - started
        required = {
            "isbn": {"isbn", "book"}, "book_detail": {"book", "predicate", "value"},
            "inverse_creator": {"book", "author"}, "authority": {"author", "predicate", "value"},
            "author_title": {"author", "book", "matched_title"}, "title_search": {"book", "matched_title"},
        }[kind]
        if rows is not None and any(
            not required <= row.keys() or any(not isinstance(row[field], str) for field in required)
            or (binding and binding_key(row, binding) not in {tuple(k) if isinstance(k, list) else k for k in keys}) for row in rows
        ):
            rows, reason = None, "unexpected_query_binding"
        if rows is None and len(keys) > 1 and reason == "possible_response_truncation":
            middle = len(keys) // 2
            self.run_query(kind, keys[:middle])
            self.run_query(kind, keys[middle:])
            return
        for key in keys:
            token = cache_key(kind, key)
            self.attempted.add(token)
            record = {"version": POLICY, "cache_key": token}
            if rows is None:
                record.update(status="error", error=reason)
                self.failures[token] = reason
            else:
                subset = [row for row in rows if not binding or binding_key(row, binding) == (tuple(key) if isinstance(key, list) else key)]
                if kind == "author_title":
                    subset = [{k: v for k, v in row.items() if k != "author"} for row in subset]
                record.update(status="ok", rows=subset)
            with self.path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
            self.cache_line += 1
            if rows is not None:
                self.put(kind, key, subset, self.path.name, self.cache_line, "new_api")

    def book(self, uri, allow_creator_cache=False):
        kind = "book_detail"
        if (allow_creator_cache and cache_key(kind, uri) not in self.entries
                and cache_key("book_creator", uri) in self.entries):
            kind = "book_creator"
        rows, detail = self.get(kind, uri)
        fields = defaultdict(set)
        for row in rows:
            fields[row["predicate"]].add(row["value"])
        types = fields[RDF_TYPE]
        # ISBN searches include electronic records. An explicit online type
        # rules them out without needing creator coverage.
        online_only = allow_creator_cache and NLON + "OnlineMaterial" in types
        inverse_rows, inverse = ([], None) if online_only else self.get("inverse_creator", uri)
        direct = {value for value in fields["http://purl.org/dc/terms/creator"] if uri_kac(value)}
        reverse = {row["author"] for row in inverse_rows if uri_kac(row["author"])}
        titles = fields["http://purl.org/dc/terms/title"] | fields["http://purl.org/dc/terms/alternative"]
        return {
            "uri": uri, "titles": titles,
            "labels": fields["http://www.w3.org/2000/01/rdf-schema#label"],
            "isbns": fields["http://purl.org/ontology/bibo/isbn"], "types": types,
            "direct": direct, "inverse": reverse, "authors": direct | reverse,
            "paper": {NLON + "Book", NLON + "OfflineMaterial"} <= types and NLON + "OnlineMaterial" not in types,
            "complete": bool(detail and rows and (inverse or online_only)),
            "excluded_online": online_only,
            "references": [ref for ref in (detail, inverse) if ref],
        }


def verify_authority(cache, profile, candidate, uri, occurrences=None):
    rows, ref = cache.get("authority", uri)
    names, isnis = authority_fields(rows)
    if ref is None or not names:
        return [], ref, "authority_lookup_incomplete"
    ids = identity(uri, sorted(isnis))
    if (ids["invalid_isni"] or len(ids["isni"]) > 1
            or (ids["isni"] and profile["isni"] and ids["isni"] != profile["isni"])
            or any(cache.isni_owners[isni] - {profile["canonical_entity_id"]}
                   for isni in ids["isni"] if cache.isni_owners.get(isni))):
        return [], ref, "authority_identifier_conflict"
    name_index = {key for name in names for key in name_keys(name)}
    # DB member names alone are candidate retrieval keys. Authority aliases
    # and explicitly verified DB aliases can participate in verification.
    for alias in profile["aliases"]:
        if alias["status"] == "verified":
            name_index.update(name_keys(alias["alias_text"]))
    if occurrences is None:
        occurrences = candidate["occurrences"]
    matched = [o for o in occurrences if name_keys(o["author_name"]) & name_index]
    return matched, ref, None if matched else "authority_name_mismatch"


def match_title(title, titles):
    ranked = sorted(((-MATCH_SCORES[method], value, method)
                     for value in titles if (method := compare_titles(title, value))),
                    key=lambda item: (item[0], item[1]))
    return (ranked[0][1], ranked[0][2]) if ranked else (None, "name_only")


def make_evidence(candidate, book, author, occurrences, refs, method, edition=None):
    title, title_match = match_title(candidate["title"], book["titles"] or book["labels"])
    return {
        "match_method": method, "book_uri": book["uri"], "authority_uri": author,
        "matched_title": title, "title_match": title_match if title_match in STRONG else None,
        "matched_book_edition_ids": [edition["book_edition_id"]] if edition else [],
        "matched_isbns": [edition["isbn13"]] if edition else [],
        "bibliographic_isbns": sorted(book["isbns"]), "rdf_types": sorted(book["types"]),
        "creator_directions": [direction for direction, field in
                               (("dcterms:creator", "direct"), ("inverse:nlon:create", "inverse"))
                               if author in book[field]],
        "local_role_occurrences": occurrences, "query_sources": refs,
        "role_book_edition_ids": sorted({o["book_edition_id"] for o in occurrences
                                         if o.get("book_edition_id") is not None}),
        "used_new_api": any(ref["origin"] == "new_api" for ref in refs),
    }


def isbn_entries(cache, edition):
    forms = edition["isbn_forms"]
    entries = defaultdict(list)
    all_refs = []
    for form in forms:
        rows, ref = cache.get("isbn", form)
        if ref is not None:
            all_refs.append(ref)
            for row in rows:
                if local_uri(row["book"]):
                    entries[row["book"]].append(ref)
        for row in cache.hints.get(cache_key("isbn", form), []):
            if local_uri(row["book"]):
                entries.setdefault(row["book"], [])
    return entries, all_refs, len(forms) == len(all_refs)


def prepare_isbn_fetch(cache, items):
    relevant = [edition for item in items for edition in item["editions"]
                if edition["isbn_forms"] and edition_occurrences(item, edition)]
    cache.fetch_missing("isbn", {value for edition in relevant for value in edition["isbn_forms"]})
    def edition_books(edition):
        return cache.isbn_bibliographies[edition["isbn13"]] | {
            uri for uri, refs in isbn_entries(cache, edition)[0].items() if refs
        }

    books = {uri for edition in relevant for uri in edition_books(edition)}
    cache.fetch_missing("book_detail", [uri for uri in books
                        if cache_key("book_detail", uri) not in cache.entries])
    cache.fetch_missing("inverse_creator", [
        uri for uri in sorted(books) if cache_key("book_detail", uri) in cache.entries
        and not cache.book(uri, allow_creator_cache=True)["excluded_online"]
    ])
    authorities = set()
    for uri in sorted(books):
        book = cache.book(uri, allow_creator_cache=True)
        if book["paper"]:
            authorities.update(book["authors"])
    cache.fetch_missing("authority", authorities)


def edition_occurrences(candidate, edition):
    return [row for row in candidate["occurrences"]
            if row.get("book_edition_id") == edition["book_edition_id"]]


def reset_lookup(cache):
    cache.candidate_missing.clear()
    cache.candidate_failures.clear()


def lookup_status(cache, mode, data_incomplete=False):
    queries = []
    for token, (kind, key) in sorted(cache.candidate_missing.items()):
        if token in cache.failures:
            state = "failed"
        elif token in cache.budget_deferred or (cache.fetch and cache.requests >= cache.max_requests
                                                and mode == "fetch"):
            state = "budget_deferred"
        else:
            state = "not_attempted" if mode == "fetch" else mode
        item = {"kind": kind, "key": key, "state": state}
        if state == "failed":
            item["error"] = cache.failures[token]
        elif token in cache.prior_failures:
            item["previous_error"] = cache.prior_failures[token]
        queries.append(item)
    return {"state": "incomplete" if queries or data_incomplete else "complete",
            "unresolved_queries": queries, "data_incomplete": data_incomplete}


def verify_isbn(cache, candidate, profile, mode="offline"):
    evidence, reasons, editions = [], set(), []
    known = {BASE + code for code in profile["kac_ids"]}
    for edition in candidate["editions"]:
        reset_lookup(cache)
        edition_id = edition["book_edition_id"]
        occurrences = edition_occurrences(candidate, edition)
        if not edition["isbn_forms"] or not occurrences:
            reason = "no_valid_isbn" if not edition["isbn_forms"] else "no_explicit_role_on_isbn_edition"
            editions.append({"book_edition_id": edition_id, "isbn13": edition["isbn13"],
                             "state": "not_applicable", "reasons": [reason]})
            reasons.add(reason)
            continue
        matched_edition, edition_reasons = [], set()
        entries, all_refs, complete = isbn_entries(cache, edition)
        if not complete:
            edition_reasons.add("isbn_lookup_incomplete")
        observed_uris = cache.isbn_bibliographies[edition["isbn13"]]
        # Inspect every known hit, including cached hits from just one ISBN form.
        books = observed_uris | {uri for uri, refs in entries.items() if refs}
        if not books and complete:
            edition_reasons.add("isbn_not_found")
        complete_books = []
        for uri in sorted(books):
            book = cache.book(uri, allow_creator_cache=True)
            if not book["complete"]:
                edition_reasons.add("isbn_book_lookup_incomplete")
                continue
            if not book["paper"]:
                edition_reasons.add("isbn_book_not_confirmed_paper")
                continue
            observed = cache.detail_isbns([
                {"predicate": "http://purl.org/ontology/bibo/isbn", "value": value}
                for value in book["isbns"]
            ])
            if observed and edition["isbn13"] not in observed:
                edition_reasons.add("isbn_bibliographic_conflict")
                continue
            complete_books.append(book)
            if not book["authors"] & known:
                edition_reasons.add("isbn_kac_mismatch")
            if uri not in observed_uris and not complete:
                continue
            for authority in sorted(book["authors"] & known):
                matched, ref, reason = verify_authority(cache, profile, candidate, authority, occurrences)
                if reason:
                    edition_reasons.add(reason)
                    continue
                isbn_refs = all_refs if uri not in observed_uris else []
                matched_edition.append(make_evidence(
                    candidate, book, authority, matched, isbn_refs + book["references"] + [ref],
                    "isbn_direct", edition,
                ))
        competitor_refs = []
        competitors = set()
        if matched_edition:
            occurrence_keys = {key for row in occurrences for key in name_keys(row["author_name"])}
            other_creators = {author for book in complete_books for author in book["authors"] - known}
            for author in sorted(other_creators):
                rows, ref = cache.get("authority", author)
                names, raw_isnis = authority_fields(rows)
                if ref is None or not names:
                    edition_reasons.add("isbn_competing_authority_lookup_incomplete")
                    continue
                competitor_refs.append(ref)
                other_names = {key for name in names for key in name_keys(name)}
                other_ids = {valid_isni(value) for value in raw_isnis}
                if occurrence_keys & other_names or set(profile["isni"]) & other_ids:
                    competitors.add(author)
            if competitors:
                edition_reasons.add("isbn_competing_authority")
        if cache.candidate_failures:
            edition_reasons.update({"api_lookup_failed", *cache.candidate_failures})
        blockers = {
            "authority_identifier_conflict", "authority_lookup_incomplete", "isbn_bibliographic_conflict",
            "isbn_book_lookup_incomplete", "isbn_competing_authority_lookup_incomplete",
            "isbn_competing_authority", "api_lookup_failed",
        }
        if not edition_reasons & blockers:
            for item in matched_edition:
                item["query_sources"].extend(competitor_refs)
                item["used_new_api"] |= any(ref["origin"] == "new_api" for ref in competitor_refs)
            evidence.extend(matched_edition)
        status = lookup_status(cache, mode, bool(edition_reasons & {
            "isbn_book_lookup_incomplete", "isbn_competing_authority_lookup_incomplete",
            "authority_lookup_incomplete",
        }))
        editions.append({"book_edition_id": edition_id, "isbn13": edition["isbn13"], **status,
                         "verified": bool(matched_edition and not edition_reasons & blockers),
                         "competing_authority_uris": sorted(competitors), "reasons": sorted(edition_reasons)})
        reasons.update(edition_reasons)
    states = {item["state"] for item in editions}
    state = ("incomplete" if "incomplete" in states else "complete" if "complete" in states
             else "not_applicable")
    if reasons & {"authority_identifier_conflict", "isbn_bibliographic_conflict", "isbn_competing_authority"}:
        evidence = []
    return evidence, reasons, {"state": state, "editions": editions}


def title_keys(candidate, profile):
    variants = title_variants(candidate["title"])
    return variants, [(BASE + code, title) for code in profile["kac_ids"] for title in variants]


def title_results(cache, candidate, profile):
    variants, targeted = title_keys(candidate, profile)

    refs = []
    targeted_books = set()
    complete = bool(variants and targeted)

    # 1. KAC 기반 저자·제목 검색
    for key in targeted:
        rows, ref = cache.get("author_title", key)

        if ref is None:
            complete = False
            continue

        refs.append(ref)

        for row in rows:
            if not local_uri(row["book"]):
                continue

            method = compare_titles(
                candidate["title"],
                row.get("matched_title") or key[1],
            )

            if method in STRONG:
                targeted_books.add(row["book"])

    # 검색 미완료: 일치 후보 없음으로 판단하지 않음
    if not complete:
        return set(), refs, False

    # KAC 기반 강한 일치 후보가 없으면 조기 종료
    if not targeted_books:
        return set(), refs, True

    # 2. 경쟁 전거 확인을 위한 전체 제목 검색
    books = set(targeted_books)

    for key in variants:
        rows, ref = cache.get("title_search", key)

        if ref is None:
            complete = False
            continue

        refs.append(ref)

        for row in rows:
            if not local_uri(row["book"]):
                continue

            method = compare_titles(
                candidate["title"],
                row.get("matched_title") or key,
            )

            if method in STRONG:
                books.add(row["book"])

    return books, refs, complete


def prepare_title_fetch(cache, items, profiles):
    targeted = set()

    # 1. KAC 기반 검색 키 수집
    for candidate in items:
        profile = profiles[candidate["canonical_entity_id"]]
        _, keys = title_keys(candidate, profile)
        targeted.update(keys)

    cache.fetch_missing("author_title", targeted)

    # 2. KAC 기반 강한 일치 후보가 있는 관계만 선별
    shortlisted = []
    variants = set()

    for candidate in items:
        profile = profiles[candidate["canonical_entity_id"]]
        titles, keys = title_keys(candidate, profile)

        complete = bool(keys)
        has_strong_match = False

        for key in keys:
            rows, ref = cache.get("author_title", key)

            if ref is None:
                complete = False
                continue

            for row in rows:
                if (
                    local_uri(row["book"])
                    and compare_titles(
                        candidate["title"],
                        row.get("matched_title") or key[1],
                    ) in STRONG
                ):
                    has_strong_match = True

        if complete and has_strong_match:
            shortlisted.append(candidate)
            variants.update(titles)

    if not shortlisted:
        return

    # 3. 경쟁 전거 확인용 전체 제목 검색
    cache.fetch_missing("title_search", variants)

    # 4. 검색이 완료된 후보의 서지만 수집
    books = set()

    for candidate in shortlisted:
        profile = profiles[candidate["canonical_entity_id"]]

        hits, _, complete = title_results(
            cache,
            candidate,
            profile,
        )

        if complete:
            books.update(hits)

    if not books:
        return

    # 5. 서지 상세 조회
    cache.fetch_missing("book_detail", books)

    # 6. 종이책으로 확인된 서지만 역방향 creator 조회
    paper_books = set()

    for uri in books:
        rows, ref = cache.get("book_detail", uri)

        if ref is None:
            continue

        types = {
            row["value"]
            for row in rows
            if row["predicate"] == RDF_TYPE
        }

        if (
            {NLON + "Book", NLON + "OfflineMaterial"} <= types
            and NLON + "OnlineMaterial" not in types
        ):
            paper_books.add(uri)

    cache.fetch_missing("inverse_creator", paper_books)

    # 7. 서지 및 creator 조회가 완료된 전거만 조회
    authorities = set()

    for uri in paper_books:
        book = cache.book(uri)

        if book["complete"] and book["paper"]:
            authorities.update(book["authors"])

    cache.fetch_missing("authority", authorities)


def verify_title(cache, candidate, profile):
    reset_lookup(cache)
    known = {BASE + code for code in profile["kac_ids"]}
    books, refs, complete = title_results(cache, candidate, profile)
    if not complete:
        reasons = {"title_lookup_incomplete"}
        if cache.candidate_failures:
            reasons.update({"api_lookup_failed", *cache.candidate_failures})
        return [], reasons
    if not books:
        return [], {"title_no_verified_match"}
    evidence, reasons, competition = [], set(), set()
    competition_refs = []
    occurrence_keys = {key for row in candidate["occurrences"] for key in name_keys(row["author_name"])}
    for uri in sorted(books):
        rows, detail_ref = cache.get("book_detail", uri)

        if detail_ref is None or not rows:
            reasons.add("title_book_lookup_incomplete")
            continue

        types = {
            row["value"]
            for row in rows
            if row["predicate"] == RDF_TYPE
        }

        is_paper = (
            {NLON + "Book", NLON + "OfflineMaterial"} <= types
            and NLON + "OnlineMaterial" not in types
        )

        if not is_paper:
            # 명시적인 온라인 자료는 제외.
            # 자료 유형 자체가 불충분하면 검증 보류.
            if NLON + "OnlineMaterial" in types:
                reasons.add("title_book_not_confirmed_paper")
            else:
                reasons.add("title_book_lookup_incomplete")
            continue

        book = cache.book(uri)

        if not book["complete"]:
            reasons.add("title_book_lookup_incomplete")
            continue
        _, method = match_title(candidate["title"], book["titles"])
        if method not in STRONG:
            reasons.add("title_not_strong")
            continue
        competition_refs.extend(book["references"])
        for author in sorted(book["authors"] - known):
            rows, ref = cache.get("authority", author)
            names, isnis = authority_fields(rows)
            if ref is None or not names:
                reasons.add("competing_authority_lookup_incomplete")
                continue
            competition_refs.append(ref)
            keys = {key for name in names for key in name_keys(name)}
            if occurrence_keys & keys or set(profile["isni"]) & {
                normalized for raw in isnis if (normalized := valid_isni(raw))
            }:
                competition.add(author)
        for author in sorted(book["authors"] & known):
            matched, ref, reason = verify_authority(cache, profile, candidate, author)
            if reason:
                reasons.add(reason)
                continue
            evidence.append(make_evidence(candidate, book, author, matched,
                                          book["references"] + [ref], "authority_title"))
    if competition:
        reasons.add("competing_authority")
    if any(len(row["name_match_representatives"]) > 1 for row in candidate["occurrences"]):
        reasons.add("competing_local_representative")
    blockers = {"title_book_lookup_incomplete", "competing_authority_lookup_incomplete",
                "competing_authority", "competing_local_representative",
                "authority_lookup_incomplete", "authority_identifier_conflict"}
    if cache.candidate_failures:
        return [], reasons | {"api_lookup_failed", *cache.candidate_failures}
    if reasons & blockers:
        return [], reasons
    if not evidence:
        reasons.add("title_no_verified_match")
    for item in evidence:
        unique = {json.dumps(ref, sort_keys=True): ref for ref in refs + competition_refs + item["query_sources"]}
        item["query_sources"] = list(unique.values())
        item["used_new_api"] = any(ref["origin"] == "new_api" for ref in unique.values())
    return evidence, reasons


def verify_candidates(cache, candidates, profiles, stage="all", relations=()):
    verified, review = [], []
    eligible = []
    outcomes, coverage = {}, {}
    for eid, profile in profiles.items():
        for isni in profile["isni"]:
            cache.isni_owners[isni].add(eid)
    for candidate in candidates:
        key = candidate["content_id"], candidate["canonical_entity_id"]
        profile = profiles[key[1]]
        if profile["conflicts"] or not profile["kac_ids"]:
            reason = "profile_identifier_conflict" if profile["conflicts"] else "no_trusted_kac"
            outcomes[key] = [], {reason}
            coverage[key] = {"isbn": {"state": "not_applicable"}, "title": {"state": "not_applicable"}}
        else:
            eligible.append(candidate)

    isbn_mode = "stage_disabled" if stage == "title" else "fetch" if cache.fetch else "offline"
    isbn_results = {}
    for candidate in eligible:
        key = candidate["content_id"], candidate["canonical_entity_id"]
        isbn_results[key] = verify_isbn(cache, candidate, profiles[key[1]], isbn_mode)
    if cache.fetch and stage != "title":
        pending = [c for c in eligible if isbn_results[c["content_id"], c["canonical_entity_id"]][2]["state"] == "incomplete"]
        # Complete dependent lookups for a small group before discovering more ISBNs.
        for start in range(0, len(pending), 12):
            if cache.requests >= cache.max_requests:
                break
            prepare_isbn_fetch(cache, pending[start:start + 12])
        for candidate in eligible:
            key = candidate["content_id"], candidate["canonical_entity_id"]
            isbn_results[key] = verify_isbn(cache, candidate, profiles[key[1]], isbn_mode)

    fallback = []
    isbn_blockers = {"authority_identifier_conflict", "isbn_bibliographic_conflict", "isbn_competing_authority",
                     "isbn_competing_authority_lookup_incomplete", "isbn_book_lookup_incomplete",
                     "authority_lookup_incomplete", "api_lookup_failed"}
    for candidate in eligible:
        key = candidate["content_id"], candidate["canonical_entity_id"]
        items, reasons, status = isbn_results[key]
        coverage[key] = {"isbn": status}
        if items:
            coverage[key]["title"] = {"state": "not_needed"}
        elif stage == "isbn":
            coverage[key]["title"] = {"state": "not_run_stage"}
        elif reasons & isbn_blockers or status["state"] == "incomplete":
            coverage[key]["title"] = {"state": "not_run_isbn_conflict_or_error"}
        else:
            fallback.append(candidate)
            continue
        outcomes[key] = items, reasons

    def evaluate_title(candidate):
        key = candidate["content_id"], candidate["canonical_entity_id"]
        items, reasons = verify_title(cache, candidate, profiles[key[1]])
        coverage[key]["title"] = lookup_status(cache, "fetch" if cache.fetch else "offline",
            bool(reasons & {"title_lookup_incomplete", "title_book_lookup_incomplete",
                            "competing_authority_lookup_incomplete", "authority_lookup_incomplete"}))
        outcomes[key] = items, reasons | isbn_results[key][1]

    for candidate in fallback:
        evaluate_title(candidate)

    if cache.fetch:
        pending = [
            c for c in fallback
            if coverage[
                c["content_id"], c["canonical_entity_id"]
            ]["title"]["state"] == "incomplete"
        ]

        # 1. 전체 미완료 후보의 KAC 검색을 우선 수행
        targeted = set()

        for candidate in pending:
            profile = profiles[candidate["canonical_entity_id"]]
            _, keys = title_keys(candidate, profile)
            targeted.update(keys)

        cache.fetch_missing("author_title", targeted)

        # 2. KAC 검색 완료 결과를 반영
        for candidate in pending:
            evaluate_title(candidate)

        # 3. 추가 검증이 필요한 후보만 후속 처리
        pending = [
            c for c in pending
            if coverage[
                c["content_id"], c["canonical_entity_id"]
            ]["title"]["state"] == "incomplete"
        ]

        for start in range(0, len(pending), 12):
            if cache.requests >= cache.max_requests:
                break

            prepare_title_fetch(
                cache,
                pending[start:start + 12],
                profiles,
            )

        # 4. 최종 검증
        for candidate in fallback:
            evaluate_title(candidate)

    # One explicit local credit cannot establish two different representatives.
    # Preserve each otherwise valid evidence item in review for adjudication.
    name_owners = defaultdict(set)
    for (cid, eid), (items, _) in outcomes.items():
        for item in items:
            for occurrence in item["local_role_occurrences"]:
                for name in name_keys(occurrence["author_name"]):
                    name_owners[cid, name].add(eid)
    # Include existing non-rejected relations, including representatives outside the limit.
    for relation in relations:
        if relation["fact_status"] == "rejected" or relation["evidence_status"] == "insufficient":
            continue
        eid = relation["canonical_entity_id"]
        for label in profiles.get(eid, {}).get("trusted_names", [relation["entity_name"]]):
            for name in name_keys(label):
                name_owners[relation["content_id"], name].add(eid)
    ambiguous = defaultdict(set)
    for (cid, _), eids in name_owners.items():
        if len(eids) > 1:
            for eid in eids:
                ambiguous[cid, eid].update(eids - {eid})

    for candidate in candidates:
        key = candidate["content_id"], candidate["canonical_entity_id"]
        profile = profiles[key[1]]
        items, reasons = outcomes[key]
        record = {field: candidate[field] for field in
                  ("content_id", "canonical_entity_id", "entity_name", "link_role")}
        if items and any(set(o["name_match_representatives"]) - {key[1]}
                         for o in candidate["occurrences"]):
            # Full-run adjudication is required for competing local identities.
            # Do not accept a local name credit with another unverified owner.
            if any((key[0], other) not in outcomes for o in candidate["occurrences"]
                   for other in o["name_match_representatives"] if other != key[1]):
                reasons = reasons | {"competing_local_representative_outside_scope"}
                items = []
        if not items or key in ambiguous:
            review.append({
                **record, "title": candidate["title"], "kac_ids": profile["kac_ids"],
                "isni": profile["isni"], "profile_conflicts": profile["conflicts"],
                "reasons": sorted(reasons | ({"multiple_confirmed_canonical_authors"} if key in ambiguous else set())),
                "occurrences": candidate["occurrences"], "lookup": coverage[key],
                "conflicting_canonical_entity_ids": sorted(ambiguous.get(key, ())),
                "conflicting_evidence": items if key in ambiguous else [],
                "candidate_isbns": sorted({r["isbn13"] for r in candidate["editions"] if r["isbn13"]}),
            })
            continue
        verified.append({
            **record,
            **{field: items[0][field] for field in
               ("match_method", "matched_title", "title_match", "book_uri", "authority_uri")},
            "matched_book_edition_ids": sorted({x for item in items for x in item["matched_book_edition_ids"]}),
            "matched_isbns": sorted({x for item in items for x in item["matched_isbns"]}),
            "kac_ids": profile["kac_ids"], "isni": profile["isni"],
            "evidence": items, "lookup": coverage[key],
            "verified_using_new_api": any(item["used_new_api"] for item in items),
        })
    return verified, review


def write_output(path, rows, run_id):
    temp = path.with_name(f".{path.name}.{run_id}.tmp")
    try:
        with temp.open("w", encoding="utf-8", newline="\n") as stream:
            if path.suffix == ".jsonl":
                for row in rows:
                    stream.write(json.dumps({**row, "run_id": run_id, "policy_version": POLICY},
                                            ensure_ascii=False) + "\n")
            else:
                json.dump(rows, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
        temp.replace(path)
    finally:
        if temp.exists():
            temp.unlink()


def missing_kac_report(profiles, relations, candidates, cache):
    by_author = defaultdict(list)
    for relation in relations:
        by_author[relation["canonical_entity_id"]].append(relation)
    candidate_counts = Counter(row["canonical_entity_id"] for row in candidates)
    names, isni_index = defaultdict(set), defaultdict(set)
    records = {}
    for p in profiles:
        if p["kac_ids"]:
            continue
        eid = p["canonical_entity_id"]
        for name in p["trusted_names"] + [row["alias_text"] for row in p["aliases"]]:
            for key in name_keys(name):
                names[key].add(eid)
        for value in p["isni"]:
            isni_index[value].add(eid)
        existing = p["identifier_evidence"] + p["proposed_evidence"]
        isbn_anchor = {r["isbn13"] for r in existing if isbn_forms(r["isbn13"])}
        alias_ids = []
        for alias in p["aliases"]:
            ref = alias["source_ref"] or ""
            kacs = re.findall(r"(?<![A-Z0-9])KAC[0-9A-Z]+", ref.upper())
            isnis = re.findall(r"(?i)(?:ISNI:|isni\.org/isni/)([0-9X -]+)", ref)
            if kacs or isnis:
                alias_ids.append({**alias, **identity(kacs, isnis),
                                  "adoption_reason": "alias_reference_is_not_verified_identity_evidence"})
        records[eid] = {
            "canonical_entity_id": eid, "entity_name": p["entity_name"],
            "existing_relation_count": len(by_author[eid]),
            "existing_relation_status_counts": [
                {"fact_status": fact, "evidence_status": status, "count": count}
                for (fact, status), count in sorted(Counter(
                    (r["fact_status"], r["evidence_status"]) for r in by_author[eid]
                ).items())
            ],
            "db_identifier_evidence": p["identifier_evidence"],
            "db_untrusted_evidence": p["proposed_evidence"],
            "alias_identifiers": alias_ids, "historical_identifier_candidates": [],
            "candidate_count": candidate_counts[eid], "profile_conflicts": p["conflicts"],
            "observed_evidence_isbns": sorted(isbn_anchor),
        }

    def attach(source, reference, labels, ids, isbn=None, pending=False):
        eids = {eid for label in labels for key in name_keys(label) for eid in names[key]}
        eids.update(eid for value in ids["isni"] for eid in isni_index[value])
        for eid in sorted(eids):
            record = records[eid]
            corroborating = next((item for item in missing_profiles[eid]["corroborating_evidence"]
                                  if item.get("source") == source
                                  and item.get("reference") == reference), None)
            if pending:
                reason = "manual_review_not_approved"
            elif corroborating and not corroborating["accepted"]:
                reason = "conflicting_or_invalid_identifiers"
            elif not ids["kac_ids"]:
                reason = "no_valid_kac_in_source_record"
            else:
                reason = "no_eligible_verified_db_identifier_or_edition_bridge"
            record["historical_identifier_candidates"].append({
                "source": source, "reference": reference, "isbn13": isbn, **ids,
                "adoption_reason": reason,
            })

    missing_profiles = {p["canonical_entity_id"]: p for p in profiles if not p["kac_ids"]}
    for filename, reference, isbn, name, ids, approved in historical_records():
        attach(filename, reference, [name], ids, isbn, not approved)
    for token, (rows, ref) in cache.entries.items():
        kind, uri = json.loads(token)
        if kind == "authority":
            labels, raw_isnis = authority_fields(rows)
            attach(ref["source"], ref["line"], labels, identity(uri, sorted(raw_isnis)))
    for token, rows in cache.hints.items():
        kind, uri = json.loads(token)
        if kind == "authority":
            labels, raw_isnis = authority_fields(rows)
            attach("author_alias_raw.jsonl", uri, labels, identity(uri, sorted(raw_isnis)))
    for record in records.values():
        reasons = {item["adoption_reason"] for item in record["historical_identifier_candidates"]}
        if any(item["kac_ids"] for item in record["db_untrusted_evidence"]):
            reasons.add("db_kac_only_on_untrusted_evidence")
        if record["alias_identifiers"]:
            reasons.add("alias_reference_is_not_verified_identity_evidence")
        record["non_adoption_reasons"] = sorted(reasons | {"no_trusted_kac"})
    return list(records.values())


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--offline", action="store_true", help="Use local caches only (default).")
    mode.add_argument("--fetch", action="store_true", help="Permit limited external LOD requests.")
    parser.add_argument("--stage", choices=("isbn", "title", "all"), default="all")
    parser.add_argument("--limit-authors", type=int)
    parser.add_argument("--delay", type=float, default=1.5)
    parser.add_argument("--max-requests", type=int, default=200)
    parser.add_argument("--retry-structural", action="store_true", help="Retry previously truncated single-key queries.")
    args = parser.parse_args()
    if args.limit_authors is not None and args.limit_authors < 1:
        parser.error("--limit-authors must be positive")
    if not 0 <= args.delay < float("inf") or args.max_requests < 0:
        parser.error("--delay and --max-requests must be finite and nonnegative")
    return args


def main():
    args = parse_args()
    database, relations, eligible, members, aliases, evidence, editions, occurrences = load_database()
    mode = "fetch" if args.fetch else "offline"
    out = OUTPUT / "reviewed_v4" / ("validation" if mode == "offline" else "fetch") / args.stage
    if args.limit_authors is not None:
        out /= f"limited_{args.limit_authors}"
    out.mkdir(parents=True, exist_ok=True)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    cache_path = OUTPUT / "04_1_query_cache.jsonl"
    cache = LodCache(cache_path, args.fetch, args.delay, args.max_requests, args.retry_structural)
    profiles = build_profiles(eligible, members, aliases, evidence, editions, cache)
    selected = set(sorted(profiles)[:args.limit_authors])
    candidates, excluded = build_candidates(profiles, relations, editions, occurrences, selected)
    verified, review = verify_candidates(cache, candidates, profiles, args.stage, relations)
    run_id = uuid4().hex
    run_profiles = [profiles[eid] for eid in sorted(selected)]
    results = verified + review
    isbn_states = Counter(r["lookup"]["isbn"]["state"] for r in results)
    title_states = Counter(r["lookup"]["title"]["state"] for r in results)
    query_states = {}
    for row in results:
        lookup = row["lookup"]
        for phase in [*lookup["isbn"].get("editions", []), lookup["title"]]:
            for item in phase.get("unresolved_queries", []):
                query_states[item["state"], cache_key(item["kind"], item["key"])] = item
    unresolved = Counter(state for state, _ in query_states)
    def relation_key(row):
        return row["content_id"], row["canonical_entity_id"], row["link_role"]
    expected = {relation_key(row) for row in candidates}
    actual = {relation_key(row) for row in results}
    classification_complete = len(results) == len(candidates) == len(expected) == len(actual) and expected == actual
    if not classification_complete:
        raise RuntimeError("Candidate classification partition mismatch.")
    isbn_complete = not isbn_states["incomplete"]
    title_complete = args.stage != "isbn" and not any(title_states[state] for state in (
        "incomplete", "not_run_stage", "not_run_isbn_conflict_or_error",
    ))
    unexecuted = bool(set(unresolved) - {"failed"} or title_states["not_run_stage"]
                      or title_states["not_run_isbn_conflict_or_error"])
    lookup_complete = classification_complete and isbn_complete and title_complete and not unexecuted
    identity_blocked = sum(bool(set(row["reasons"]) & {"no_trusted_kac", "profile_identifier_conflict"}) for row in review)
    validation_complete = lookup_complete and not identity_blocked and not review
    missing_kac = missing_kac_report(run_profiles, relations, candidates, cache)
    summary = {
        "run_id": run_id, "policy_version": POLICY, "integrated_database": database,
        "mode": mode, "stage": args.stage, "scope": "full" if args.limit_authors is None else "limited",
        "author_limit": args.limit_authors, "completed": True,
        "all_selected_candidates_processed": classification_complete,
        "candidate_classification_complete": classification_complete,
        "isbn_lookup_complete": isbn_complete, "title_lookup_complete": title_complete,
        "isbn_candidate_lookup_states": dict(isbn_states), "title_candidate_lookup_states": dict(title_states),
        "unresolved_query_key_states": dict(unresolved), "unexecuted_lookup_exists": unexecuted,
        "api_error_occurred": bool(cache.errors or cache.failures),
        "overall_validation_complete": validation_complete,
        "eligible_lookup_complete": lookup_complete,
        "identity_blocked_candidate_count": identity_blocked,
        "all_candidates_verified": classification_complete and not review,
        "eligible_for_load_scope": args.limit_authors is None,
        "lookup_incomplete_review_count": sum(
            any(phase["state"] == "incomplete" for phase in row["lookup"].values()) for row in review
        ),
        "full_scope_lookup_complete": args.limit_authors is None and lookup_complete,
        "missing_kac_author_count": len(missing_kac),
        "existing_author_relation_count": len(relations),
        "eligible_existing_author_relation_count": len(eligible),
        "existing_book_count": len({r["content_id"] for r in eligible}),
        "available_author_profiles": len(profiles), "author_profile_count": len(run_profiles),
        "author_profiles_with_kac": sum(bool(p["kac_ids"]) for p in run_profiles),
        "author_profiles_with_isni": sum(bool(p["isni"]) for p in run_profiles),
        "author_profiles_with_both": sum(bool(p["kac_ids"] and p["isni"]) for p in run_profiles),
        "author_profiles_with_conflict": sum(bool(p["conflicts"]) for p in run_profiles),
        "candidate_count": len(candidates),
        "unique_isbn_count": len({e["isbn13"] for c in candidates for e in c["editions"] if e["isbn13"]}),
        "verified_relation_count": len(verified),
        "verified_from_cache_count": sum(not r["verified_using_new_api"] for r in verified),
        "verified_from_new_api_count": sum(r["verified_using_new_api"] for r in verified),
        "match_method_counts": dict(Counter(r["match_method"] for r in verified)),
        "review_count": len(review),
        "review_reason_counts": dict(Counter(reason for r in review for reason in r["reasons"])),
        "excluded_counts": dict(excluded),
        "isbn_incomplete_verified_count": sum(r["lookup"]["isbn"]["state"] == "incomplete" for r in verified),
        "isbn_incomplete_review_count": sum(r["lookup"]["isbn"]["state"] == "incomplete" for r in review),
        "structural_deferred_count": len(cache.structural_deferred),
        "http_requests_by_query": dict(cache.request_counts),
        "http_seconds_by_query": {k: round(v, 3) for k, v in cache.request_seconds.items()},
        "http_request_limit": args.max_requests if args.fetch else 0,
        "http_requests": cache.requests, "http_attempt_errors": cache.errors,
        "failed_query_counts": dict(Counter(cache.failures.values())),
        "request_limit_reached": args.fetch and cache.requests >= args.max_requests,
        "api_request_budget_exhausted": args.fetch and cache.requests >= args.max_requests,
        "distinct_cache_hits_by_origin": dict(Counter(v for v in cache.used.values() if v != "new_api")),
        "distinct_missing_keys_by_query": dict(Counter(kind for kind, _ in cache.missing.values())),
    }
    for suffix, rows in (("author_profiles", run_profiles), ("candidates", candidates),
                         ("missing_kac_authors", missing_kac),
                         ("verified_relations", verified), ("review", review)):
        write_output(out / f"04_1_{suffix}.jsonl", rows, run_id)
    write_output(out / "04_1_summary.json", summary, run_id)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, psycopg.Error) as exc:
        if isinstance(exc, psycopg.Error):
            sys.exit(f"Integrated database query failed (SQLSTATE {exc.sqlstate or 'unknown'}).")
        sys.exit(str(exc))
