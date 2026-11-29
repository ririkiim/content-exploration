
import argparse
import copy
import json
import os
import re
import uuid

from collections import Counter, defaultdict
from pathlib import Path
from datetime import datetime, timezone

import psycopg
from psycopg.rows import dict_row
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.types.json import Jsonb
from dotenv import load_dotenv


# =========================================================
# 1. 환경 설정
# =========================================================

PROJECT_ROOT = Path(__file__).resolve().parents[2]

load_dotenv(PROJECT_ROOT / ".env")

DATABASE_URL = os.getenv("DATABASE_URL")
LEGACY_DB = os.getenv("LEGACY_DATABASE_NAME")
INTEGRATED_DB = os.getenv("INTEGRATED_DATABASE_NAME")

DATA_DIR = (
    PROJECT_ROOT
    / "structured_relations"
    / "data"
    / "migration"
)

INPUT_BOOKS = DATA_DIR / "01_2_book_mapping.jsonl"
INPUT_EDITIONS = DATA_DIR / "01_2_edition_mapping.jsonl"
INPUT_SUMMARY = DATA_DIR / "01_2_summary.json"

OUTPUT_PLAN = DATA_DIR / "02_restore_plan.jsonl"
OUTPUT_HOLDS = DATA_DIR / "02_restore_holds.jsonl"
OUTPUT_SKIPPED = DATA_DIR / "02_restore_skipped.jsonl"
OUTPUT_SUMMARY = DATA_DIR / "02_summary.json"

RULE = "legacy-author-migration-v1"

ALLOWED_POLICIES = {
    "nlk-author-merge-v1",
    "book-author-incremental-v1",
}

STATUS_FIELDS = (
    "fact_status",
    "evidence_status",
    "next_hop_eligible",
)


# =========================================================
# 2. 공통 함수
# =========================================================

def clean(value):
    return str(value if value is not None else "").strip()


def status(row):
    return tuple(row[field] for field in STATUS_FIELDS)


def json_string(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )


def read_jsonl(path):

    with path.open("r", encoding="utf-8") as f:
        return [
            json.loads(line)
            for line in f
            if line.strip()
        ]


def write_jsonl(path, rows):

    temp = path.with_suffix(path.suffix + ".tmp")

    with temp.open("w", encoding="utf-8") as f:

        for row in rows:
            f.write(json_string(row) + "\n")

    temp.replace(path)


def write_json(path, data):

    temp = path.with_suffix(path.suffix + ".tmp")

    with temp.open("w", encoding="utf-8") as f:

        json.dump(
            data,
            f,
            ensure_ascii=False,
            indent=2,
            default=str,
        )

    temp.replace(path)


def unique_index(rows, field):

    result = {}

    for row in rows:

        key = row[field]

        if key in result:
            raise RuntimeError(
                f"Duplicate {field}: {key}"
            )

        result[key] = row

    return result


def normalize_isbn(value):

    value = re.sub(r"[\s-]+", "", clean(value))

    if not re.fullmatch(r"(978|979)[0-9]{10}", value):
        return None

    checksum = sum(
        int(digit) * (1 if i % 2 == 0 else 3)
        for i, digit in enumerate(value[:12])
    )

    if (10 - checksum % 10) % 10 != int(value[-1]):
        return None

    return value


def normalize_isni(value):

    value = re.sub(
        r"[\s-]+",
        "",
        clean(value),
    ).upper()

    if not re.fullmatch(r"[0-9]{15}[0-9X]", value):
        return None

    total = 0

    for digit in value[:15]:
        total = (total + int(digit)) * 2

    check = (12 - total % 11) % 11

    expected = "X" if check == 10 else str(check)

    return value if value[-1] == expected else None


def normalize_kac(value):

    value = clean(value).rstrip("/").split("/")[-1].upper()

    if not re.fullmatch(r"KAC[0-9A-Z]+", value):
        return None

    return value


def as_list(value):

    if value is None:
        return []

    if isinstance(value, list):
        return value

    return [value]


# =========================================================
# 3. DB 연결
# =========================================================

def validate_environment():

    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is missing")

    if LEGACY_DB != "backup_20261030":
        raise RuntimeError(
            f"Invalid legacy DB: {LEGACY_DB}"
        )

    if INTEGRATED_DB != (
        "content_exploration_shared_20261128"
    ):
        raise RuntimeError(
            f"Invalid integrated DB: {INTEGRATED_DB}"
        )


def connect_db(database_name, read_only):

    params = conninfo_to_dict(DATABASE_URL)
    params["dbname"] = database_name

    conn = psycopg.connect(
        make_conninfo(**params),
        row_factory=dict_row,
        autocommit=True,
    )

    try:

        conn.execute(
            "SET default_transaction_read_only = "
            + ("on" if read_only else "off")
        )

        actual = conn.execute(
            "SELECT current_database() AS db"
        ).fetchone()["db"]

        if actual != database_name:
            raise RuntimeError(
                f"Database mismatch: {actual}"
            )

        print(
            f"[INFO] Connected: {actual} "
            f"({'READ ONLY' if read_only else 'WRITE'})"
        )

        return conn

    except Exception:

        conn.close()
        raise


# =========================================================
# 4. 매핑 파일 검증
# =========================================================

def load_mapping():

    summary = json.loads(
        INPUT_SUMMARY.read_text(encoding="utf-8")
    )

    if (
        summary.get("result") != "completed"
        or summary.get("database_modified") is not False
        or summary.get("legacy_database") != LEGACY_DB
        or summary.get("integrated_database") != INTEGRATED_DB
        or summary.get("policy_version")
        != "legacy-book-secondary-mapping-v1"
    ):
        raise RuntimeError("Invalid 01_2 summary")

    books = read_jsonl(INPUT_BOOKS)
    editions = read_jsonl(INPUT_EDITIONS)

    for rows in (books, editions):

        for row in rows:

            for field in (
                "run_id",
                "legacy_database",
                "integrated_database",
                "policy_version",
            ):

                if row.get(field) != summary.get(field):
                    raise RuntimeError(
                        f"Mapping metadata mismatch: {field}"
                    )

    if len(books) != summary["legacy_book_count"]:
        raise RuntimeError("Book mapping count mismatch")

    if len(editions) != summary["legacy_edition_count"]:
        raise RuntimeError("Edition mapping count mismatch")

    book_index = unique_index(
        books,
        "legacy_content_id",
    )

    edition_index = unique_index(
        editions,
        "legacy_book_edition_id",
    )

    selected_books = {}

    for row in books:

        if (
            row["status"] == "MATCHED"
            and row["auto_migration_candidate"] is True
            and row["secondary_status"] == "PRESERVED"
        ):

            selected_books[row["legacy_content_id"]] = row

    selected_editions = {}

    for row in editions:

        old_content_id = row["legacy_content_id"]

        if old_content_id not in selected_books:
            continue

        book = selected_books[old_content_id]

        if (
            row["status"] != "MATCHED"
            or row["match_method"] != "isbn13_exact"
            or row["integrated_content_id"]
            != book["integrated_content_id"]
        ):
            raise RuntimeError(
                "Book and edition mapping mismatch"
            )

        old_isbn = normalize_isbn(row["legacy_isbn13"])
        new_isbn = normalize_isbn(row["integrated_isbn13"])

        if not old_isbn or old_isbn != new_isbn:
            raise RuntimeError("Invalid mapped ISBN")

        selected_editions[
            row["legacy_book_edition_id"]
        ] = row

    edition_counts = Counter(
        row["legacy_content_id"]
        for row in selected_editions.values()
    )

    for old_id, row in selected_books.items():

        if edition_counts[old_id] != row["legacy_edition_count"]:
            raise RuntimeError(
                f"Incomplete edition mapping: {old_id}"
            )

    print(
        f"[INFO] Selected books: {len(selected_books):,}"
    )

    print(
        f"[INFO] Selected editions: {len(selected_editions):,}"
    )

    return (
        summary,
        book_index,
        edition_index,
        selected_books,
        selected_editions,
    )


# =========================================================
# 5. PERSON 및 canonical ID
# =========================================================

def load_entities(conn):

    return unique_index(
        conn.execute("""
            SELECT
                entity_id,
                entity_name,
                entity_type,
                canonical_entity_id,
                wikidata_qid
            FROM public.entity
        """).fetchall(),
        "entity_id",
    )


def resolve_root(entities, entity_id):

    entity = entities.get(entity_id)

    if not entity:
        raise ValueError("missing_entity")

    root_id = (
        entity["canonical_entity_id"]
        if entity["canonical_entity_id"] is not None
        else entity_id
    )

    root = entities.get(root_id)

    if not root:
        raise ValueError("missing_canonical_entity")

    if root["canonical_entity_id"] is not None:
        raise ValueError("canonical_chain_detected")

    if (
        entity["entity_type"] != "PERSON"
        or root["entity_type"] != "PERSON"
    ):
        raise ValueError("person_type_mismatch")

    return root_id


def empty_identity():

    return {
        "KAC": set(),
        "ISNI": set(),
    }


def load_identity_index(conn, entities):

    by_root = defaultdict(empty_identity)
    by_identifier = defaultdict(set)

    rows = conn.execute("""
        SELECT
            a.entity_id,
            a.source_ref
        FROM public.entity_alias a
        JOIN public.entity e
            ON e.entity_id = a.entity_id
        WHERE e.entity_type = 'PERSON'
          AND a.source_ref IS NOT NULL
    """).fetchall()

    for row in rows:

        ref = clean(row["source_ref"])
        upper_ref = ref.upper()

        identifier = None
        kind = None

        if upper_ref.startswith("ISNI:"):

            identifier = normalize_isni(
                ref.split(":", 1)[1]
            )

            kind = "ISNI"

        elif upper_ref.startswith("KAC:"):

            identifier = normalize_kac(
                ref.split(":", 1)[1]
            )

            kind = "KAC"

        elif re.fullmatch(
            r"KAC[0-9A-Z]+",
            upper_ref,
        ):

            identifier = normalize_kac(ref)
            kind = "KAC"

        elif re.fullmatch(
            r"[0-9]{15}[0-9X]",
            upper_ref,
        ):

            identifier = normalize_isni(ref)
            kind = "ISNI"

        elif ref.startswith((
            "http://lod.nl.go.kr/resource/KAC",
            "https://lod.nl.go.kr/resource/KAC",
        )):

            identifier = normalize_kac(ref)
            kind = "KAC"

        if not identifier or not kind:
            continue

        root = resolve_root(
            entities,
            row["entity_id"],
        )

        by_root[root][kind].add(identifier)

        by_identifier[
            (kind, identifier)
        ].add(root)

    return by_root, by_identifier


def evidence_identifiers(evidence_rows):

    result = empty_identity()

    for ev in evidence_rows:

        location = ev["evidence_location"]

        if not isinstance(location, dict):
            raise ValueError("invalid_evidence_location")

        for value in as_list(location.get("kac_ids")):

            if not clean(value):
                continue

            identifier = normalize_kac(value)

            if not identifier:
                raise ValueError("invalid_kac")

            result["KAC"].add(identifier)

        for value in as_list(location.get("isni")):

            if not clean(value):
                continue

            identifier = normalize_isni(value)

            if not identifier:
                raise ValueError("invalid_isni")

            result["ISNI"].add(identifier)

    if len(result["ISNI"]) > 1:
        raise ValueError("multiple_isni")

    return result


def validate_person(
    relation,
    evidence_rows,
    old_entities,
    new_entities,
    old_identity,
    new_identity,
):

    entity_id = relation["entity_id"]

    old_root = resolve_root(
        old_entities,
        entity_id,
    )

    new_root = resolve_root(
        new_entities,
        entity_id,
    )

    if resolve_root(new_entities, old_root) != new_root:
        raise ValueError("canonical_mapping_changed")

    old_person = old_entities[old_root]
    new_person = new_entities[new_root]

    if old_person["entity_name"] != new_person["entity_name"]:
        raise ValueError("canonical_name_changed")

    old_qid = old_person["wikidata_qid"]
    new_qid = new_person["wikidata_qid"]

    if old_qid and new_qid and old_qid != new_qid:
        raise ValueError("wikidata_qid_conflict")

    evidence_ids = evidence_identifiers(
        evidence_rows
    )

    old_by_root, old_reverse = old_identity
    new_by_root, new_reverse = new_identity

    old_ids = old_by_root.get(
        old_root,
        empty_identity(),
    )

    new_ids = new_by_root.get(
        new_root,
        empty_identity(),
    )

    for kind in ("KAC", "ISNI"):

        known = (
            evidence_ids[kind]
            | old_ids[kind]
        )

        combined = known | new_ids[kind]

        if kind == "ISNI" and len(combined) > 1:
            raise ValueError("isni_conflict")

        if (
            kind == "KAC"
            and evidence_ids[kind]
            and old_ids[kind]
            and not evidence_ids[kind].intersection(
                old_ids[kind]
            )
        ):
            raise ValueError("legacy_kac_conflict")

        if (
            kind == "KAC"
            and known
            and new_ids[kind]
            and not known.intersection(new_ids[kind])
        ):
            raise ValueError("kac_conflict")

        for identifier in combined:

            old_owners = old_reverse.get(
                (kind, identifier),
                set(),
            )

            new_owners = new_reverse.get(
                (kind, identifier),
                set(),
            )

            if old_owners - {old_root}:
                raise ValueError(
                    "legacy_identifier_collision"
                )

            if new_owners - {new_root}:
                raise ValueError(
                    "integrated_identifier_collision"
                )

    return new_root


# =========================================================
# 6. 원본 관계 및 근거 조회
# =========================================================

def load_legacy_relations(conn):

    return conn.execute("""
        SELECT
            ce.*,
            c.title AS content_title
        FROM public.content_entity ce
        JOIN public.content c
            ON c.content_id = ce.content_id
        WHERE c.content_type = 'book'
          AND ce.link_role = 'author'
        ORDER BY ce.content_entity_id
    """).fetchall()


def load_evidence(conn, relation_ids):

    result = defaultdict(list)

    if not relation_ids:
        return result

    rows = conn.execute("""
        SELECT *
        FROM public.content_entity_evidence
        WHERE content_entity_id = ANY(%s)
        ORDER BY evidence_id
    """, (relation_ids,)).fetchall()

    for row in rows:

        result[row["content_entity_id"]].append(row)

    return result


def load_status_logs(conn, relation_ids):

    result = defaultdict(list)

    if not relation_ids:
        return result

    rows = conn.execute("""
        SELECT *
        FROM public.content_entity_status_log
        WHERE content_entity_id = ANY(%s)
        ORDER BY log_id
    """, (relation_ids,)).fetchall()

    for row in rows:

        result[row["content_entity_id"]].append(row)

    return result


# =========================================================
# 7. 실제 판본 매핑 재검증
# =========================================================

def validate_live_editions(
    old_conn,
    new_conn,
    selected_editions,
):

    old_ids = list(selected_editions)

    new_ids = sorted({
        row["integrated_book_edition_id"]
        for row in selected_editions.values()
    })

    old_rows = old_conn.execute("""
        SELECT
            be.book_edition_id,
            be.content_id,
            be.isbn13
        FROM public.book_edition be
        JOIN public.content c
            ON c.content_id = be.content_id
        WHERE c.content_type = 'book'
          AND be.book_edition_id = ANY(%s)
    """, (old_ids,)).fetchall()

    new_rows = new_conn.execute("""
        SELECT
            book_edition_id,
            content_id,
            isbn13
        FROM serving_v1.book_edition
        WHERE book_edition_id = ANY(%s)
    """, (new_ids,)).fetchall()

    old_index = unique_index(
        old_rows,
        "book_edition_id",
    )

    new_index = unique_index(
        new_rows,
        "book_edition_id",
    )

    for old_id, mapping in selected_editions.items():

        old = old_index.get(old_id)

        new = new_index.get(
            mapping["integrated_book_edition_id"]
        )

        if not old or not new:
            raise RuntimeError(
                f"Mapped edition missing: {old_id}"
            )

        if (
            old["content_id"] != mapping["legacy_content_id"]
            or new["content_id"]
            != mapping["integrated_content_id"]
        ):
            raise RuntimeError(
                f"Mapped content changed: {old_id}"
            )

        isbn = normalize_isbn(old["isbn13"])

        if (
            not isbn
            or isbn != normalize_isbn(new["isbn13"])
            or isbn != mapping["normalized_isbn13"]
        ):
            raise RuntimeError(
                f"Mapped ISBN changed: {old_id}"
            )


# =========================================================
# 8. 근거 변환
# =========================================================

def transform_evidence(
    ev,
    relation,
    book_mapping,
    edition_mapping,
    status_logs,
):

    if ev["evidence_type"] != "metadata":
        raise ValueError("unsupported_evidence_type")

    if ev["source_group"] != relation["policy_version"]:
        raise ValueError("evidence_policy_mismatch")

    if ev["source_name"] not in {
        "nlk_lod",
        "manual_review",
    }:
        raise ValueError("unsupported_evidence_source")

    # 다른 DB의 keyword/extraction FK를
    # 그대로 복사하지 않는다.
    if (
        ev["keyword_id"] is not None
        or ev["extraction_id"] is not None
    ):
        raise ValueError("unexpected_evidence_foreign_key")

    original = ev["evidence_location"]

    if not isinstance(original, dict):
        raise ValueError("invalid_evidence_location")

    location = copy.deepcopy(original)

    if "_legacy_migration" in location:
        raise ValueError("nested_migration_detected")

    old_edition_id = location.get("book_edition_id")

    if old_edition_id is None:
        raise ValueError("missing_evidence_edition_id")

    try:
        old_edition_id = int(old_edition_id)

    except (TypeError, ValueError):
        raise ValueError("invalid_evidence_edition_id")

    edition = edition_mapping.get(old_edition_id)

    if not edition:
        raise ValueError("unmapped_evidence_edition")

    if (
        edition["legacy_content_id"] != relation["content_id"]
        or edition["integrated_content_id"]
        != book_mapping["integrated_content_id"]
    ):
        raise ValueError("evidence_edition_content_mismatch")

    evidence_isbn = normalize_isbn(
        location.get("isbn13")
    )

    if (
        evidence_isbn
        and evidence_isbn != edition["normalized_isbn13"]
    ):
        raise ValueError("evidence_isbn_conflict")

    # 직접 참조만 신규 DB 기준으로 변환.
    location["book_edition_id"] = (
        edition["integrated_book_edition_id"]
    )

    if "content_id" in location:

        if str(location["content_id"]) != str(
            relation["content_id"]
        ):
            raise ValueError("evidence_content_id_conflict")

        location["content_id"] = (
            book_mapping["integrated_content_id"]
        )

    # 원본 근거와 상태 변경 이력을 보존한다.
    # 원본 ID는 현재 DB의 FK로 사용하지 않는다.
    location["_legacy_migration"] = {
        "rule": RULE,
        "legacy_database": LEGACY_DB,
        "legacy_content_entity_id": (
            relation["content_entity_id"]
        ),
        "legacy_evidence_id": ev["evidence_id"],
        "legacy_content_id": relation["content_id"],
        "legacy_entity_id": relation["entity_id"],
        "legacy_book_edition_id": old_edition_id,
        "legacy_status": {
            field: relation[field]
            for field in STATUS_FIELDS
        },
        "legacy_status_logs": status_logs,
        "original_evidence_location": original,
        "original_created_at": str(ev["created_at"]),
    }

    return {
        "evidence_type": ev["evidence_type"],
        "source_name": ev["source_name"],
        "source_ref": ev["source_ref"],
        "source_group": ev["source_group"],
        "evidence_text": ev["evidence_text"],
        "evidence_location": json.loads(
            json_string(location)
        ),
        "quote_valid": ev["quote_valid"],
    }


# =========================================================
# 9. 신규 DB 기존 관계 조회
# =========================================================

def load_existing_relations(
    conn,
    target_content_ids,
    entities,
):

    rows = conn.execute("""
        SELECT ce.*
        FROM public.content_entity ce
        WHERE ce.content_id = ANY(%s)
          AND ce.link_role = 'author'
        ORDER BY ce.content_entity_id
    """, (target_content_ids,)).fetchall()

    result = defaultdict(list)

    for row in rows:

        root = resolve_root(
            entities,
            row["entity_id"],
        )

        key = (
            row["content_id"],
            root,
            row["link_role"],
        )

        result[key].append(row)

    return result


# =========================================================
# 10. 복원 계획 생성
# =========================================================

def build_plan(
    old_conn,
    new_conn,
    selected_books,
    selected_editions,
):

    old_entities = load_entities(old_conn)
    new_entities = load_entities(new_conn)

    old_identity = load_identity_index(
        old_conn,
        old_entities,
    )

    new_identity = load_identity_index(
        new_conn,
        new_entities,
    )

    relations = load_legacy_relations(old_conn)

    relation_ids = [
        row["content_entity_id"]
        for row in relations
    ]

    evidence = load_evidence(
        old_conn,
        relation_ids,
    )

    logs = load_status_logs(
        old_conn,
        relation_ids,
    )

    groups = defaultdict(list)

    holds = []
    skipped = []

    def hold(row, reason):

        holds.append({
            "legacy_content_entity_id": (
                row["content_entity_id"]
            ),
            "legacy_content_id": row["content_id"],
            "legacy_title": row["content_title"],
            "legacy_entity_id": row["entity_id"],
            "reason": reason,
        })

    for relation in relations:

        rid = relation["content_entity_id"]

        mapping = selected_books.get(
            relation["content_id"]
        )

        if not mapping:

            skipped.append({
                "legacy_content_entity_id": rid,
                "legacy_content_id": relation["content_id"],
                "legacy_title": relation["content_title"],
                "reason": "unmapped_book",
            })

            continue

        try:

            if relation["policy_version"] not in ALLOWED_POLICIES:
                raise ValueError("unsupported_policy")

            if relation["relation_basis"] != "source_fact":
                raise ValueError("not_source_fact")

            if relation["fact_status"] not in {
                "verified",
                "proposed",
            }:
                raise ValueError("protected_fact_status")

            if relation["evidence_status"] not in {
                "checked",
                "unchecked",
            }:
                raise ValueError("protected_evidence_status")

            if (
                relation["next_hop_eligible"]
                and status(relation)
                != ("verified", "checked", True)
            ):
                raise ValueError("invalid_status_invariant")

            ev_rows = evidence.get(rid, [])

            if not ev_rows:
                raise ValueError("missing_evidence")

            root = validate_person(
                relation,
                ev_rows,
                old_entities,
                new_entities,
                old_identity,
                new_identity,
            )

            transformed = [
                transform_evidence(
                    ev,
                    relation,
                    mapping,
                    selected_editions,
                    logs.get(rid, []),
                )
                for ev in ev_rows
            ]

            key = (
                mapping["integrated_content_id"],
                root,
                "author",
            )

            groups[key].append({
                "relation": relation,
                "evidence": transformed,
            })

        except ValueError as exc:

            hold(relation, str(exc))

    target_ids = sorted({
        key[0] for key in groups
    })

    existing = load_existing_relations(
        new_conn,
        target_ids,
        new_entities,
    )

    existing_ids = [
        row["content_entity_id"]
        for rows in existing.values()
        for row in rows
    ]

    existing_evidence = load_evidence(
        new_conn,
        existing_ids,
    )

    plan = []

    for key, items in sorted(groups.items()):

        content_id, entity_id, link_role = key

        source_rows = [
            item["relation"]
            for item in items
        ]

        statuses = {
            status(row)
            for row in source_rows
        }

        policies = {
            row["policy_version"]
            for row in source_rows
        }

        # 상태 또는 정책이 서로 다른 관계를
        # 임의로 하나의 관계로 승격하지 않는다.
        if len(statuses) != 1 or len(policies) != 1:

            for row in source_rows:
                hold(row, "merged_relation_policy_or_status_conflict")

            continue

        expected_status = next(iter(statuses))
        policy = next(iter(policies))

        existing_rows = existing.get(key, [])

        if len(existing_rows) > 1:

            for row in source_rows:
                hold(row, "existing_canonical_duplicate")

            continue

        existing_row = (
            existing_rows[0]
            if existing_rows
            else None
        )

        if existing_row:

            if (
                status(existing_row) != expected_status
                or existing_row["policy_version"] != policy
                or existing_row["relation_basis"] != "source_fact"
            ):

                for row in source_rows:
                    hold(row, "existing_relation_conflict")

                continue

        all_evidence = [
            ev
            for item in items
            for ev in item["evidence"]
        ]

        current_evidence = (
            existing_evidence.get(
                existing_row["content_entity_id"],
                [],
            )
            if existing_row
            else []
        )

        # 동일 원본 evidence_id가 이미 이전되었는지 확인.
        migrated = {}

        for ev in current_evidence:

            location = ev["evidence_location"]

            if not isinstance(location, dict):
                continue

            meta = location.get("_legacy_migration")

            if not isinstance(meta, dict):
                continue

            if meta.get("legacy_database") != LEGACY_DB:
                continue

            source_id = meta.get("legacy_evidence_id")

            if source_id is not None:

                if source_id in migrated:
                    raise RuntimeError(
                        "Duplicate migrated evidence"
                    )

                migrated[source_id] = ev

        pending_evidence = []
        conflict = False

        for ev in all_evidence:

            source_id = ev["evidence_location"][
                "_legacy_migration"
            ]["legacy_evidence_id"]

            previous = migrated.get(source_id)

            if previous:

                if any(
                    previous[field] != ev[field]
                    for field in ev
                ):
                    conflict = True
                    break

            else:

                pending_evidence.append(ev)

        if conflict:

            for row in source_rows:
                hold(row, "migrated_evidence_changed")

            continue

        action = (
            "INSERT_RELATION"
            if existing_row is None
            else (
                "INSERT_EVIDENCE"
                if pending_evidence
                else "UNCHANGED"
            )
        )

        plan.append({
            "action": action,
            "content_id": content_id,
            "entity_id": entity_id,
            "entity_name": new_entities[entity_id]["entity_name"],
            "link_role": link_role,
            "fact_status": expected_status[0],
            "evidence_status": expected_status[1],
            "next_hop_eligible": expected_status[2],
            "relation_basis": "source_fact",
            "policy_version": policy,
            "existing_relation_id": (
                existing_row["content_entity_id"]
                if existing_row
                else None
            ),
            "legacy_relation_ids": [
                row["content_entity_id"]
                for row in source_rows
            ],
            "evidence_to_insert": pending_evidence,
        })

    accounted = (
        sum(
            len(row["legacy_relation_ids"])
            for row in plan
        )
        + len(holds)
        + len(skipped)
    )

    if accounted != len(relations):
        raise RuntimeError("Relation accounting mismatch")

    return plan, holds, skipped, len(relations)


# =========================================================
# 11. 실제 적재
# =========================================================

def apply_plan(conn, plan):

    inserted_relations = 0
    inserted_evidence = 0

    for item in plan:

        relation_id = item["existing_relation_id"]

        if item["action"] == "INSERT_RELATION":

            row = conn.execute("""
                INSERT INTO public.content_entity (
                    content_id,
                    entity_id,
                    link_role,
                    fact_status,
                    evidence_status,
                    next_hop_eligible,
                    relation_basis,
                    policy_version
                )
                VALUES (
                    %s, %s, %s, %s,
                    %s, %s, %s, %s
                )
                RETURNING content_entity_id
            """, (
                item["content_id"],
                item["entity_id"],
                item["link_role"],
                item["fact_status"],
                item["evidence_status"],
                item["next_hop_eligible"],
                item["relation_basis"],
                item["policy_version"],
            )).fetchone()

            relation_id = row["content_entity_id"]

            inserted_relations += 1

        if relation_id is None:
            raise RuntimeError("Missing target relation ID")

        for ev in item["evidence_to_insert"]:

            conn.execute("""
                INSERT INTO public.content_entity_evidence (
                    content_entity_id,
                    evidence_type,
                    source_name,
                    source_ref,
                    source_group,
                    evidence_text,
                    evidence_location,
                    quote_valid
                )
                VALUES (
                    %s, %s, %s, %s,
                    %s, %s, %s, %s
                )
            """, (
                relation_id,
                ev["evidence_type"],
                ev["source_name"],
                ev["source_ref"],
                ev["source_group"],
                ev["evidence_text"],
                Jsonb(ev["evidence_location"]),
                ev["quote_valid"],
            ))

            inserted_evidence += 1

        item["target_relation_id"] = relation_id

    return {
        "inserted_relations": inserted_relations,
        "inserted_evidence": inserted_evidence,
    }


# =========================================================
# 12. 적재 후 검증
# =========================================================

def validate_after(conn, plan):

    if not plan:
        return

    ids = [
        row["target_relation_id"]
        for row in plan
    ]

    actual = unique_index(
        conn.execute("""
            SELECT
                ce.*,
                COALESCE(
                    e.canonical_entity_id,
                    e.entity_id
                ) AS canonical_entity_id
            FROM public.content_entity ce
            JOIN public.entity e
                ON e.entity_id = ce.entity_id
            WHERE ce.content_entity_id = ANY(%s)
        """, (ids,)).fetchall(),
        "content_entity_id",
    )

    actual_evidence = load_evidence(conn, ids)

    serving = conn.execute("""
        SELECT
            content_entity_id,
            content_id,
            canonical_entity_id,
            traversal_eligible
        FROM serving_v1.content_entity
        WHERE content_entity_id = ANY(%s)
          AND link_role = 'author'
    """, (ids,)).fetchall()

    serving_index = unique_index(
        serving,
        "content_entity_id",
    )

    for item in plan:

        rid = item["target_relation_id"]

        row = actual.get(rid)
        view_row = serving_index.get(rid)

        if not row or not view_row:
            raise RuntimeError(
                f"Relation missing after insert: {rid}"
            )

        if (
            row["content_id"] != item["content_id"]
            or row["canonical_entity_id"] != item["entity_id"]
            or row["link_role"] != "author"
            or status(row) != status(item)
            or row["policy_version"] != item["policy_version"]
            or row["relation_basis"] != "source_fact"
        ):
            raise RuntimeError(
                f"Relation validation failed: {rid}"
            )

        if (
            view_row["content_id"] != item["content_id"]
            or view_row["canonical_entity_id"] != item["entity_id"]
            or view_row["traversal_eligible"]
            != item["next_hop_eligible"]
        ):
            raise RuntimeError(
                f"Serving view validation failed: {rid}"
            )

        for expected in item["evidence_to_insert"]:

            matches = [
                ev
                for ev in actual_evidence[rid]
                if all(
                    ev[field] == expected[field]
                    for field in expected
                )
            ]

            if len(matches) != 1:
                raise RuntimeError(
                    f"Evidence validation failed: {rid}"
                )

    print("[VALIDATION] Relations, evidence and serving view OK")


# =========================================================
# 13. 실행 결과 요약
# =========================================================

def make_summary(
    mode,
    run_id,
    mapping_summary,
    plan,
    holds,
    skipped,
    legacy_total,
):

    actions = Counter(
        row["action"]
        for row in plan
    )

    states = Counter(
        (
            row["fact_status"],
            row["evidence_status"],
            row["next_hop_eligible"],
        )
        for row in plan
    )

    return {
        "run_id": run_id,
        "mapping_run_id": mapping_summary["run_id"],
        "policy_version": RULE,
        "mode": mode,
        "legacy_database": LEGACY_DB,
        "integrated_database": INTEGRATED_DB,

        "legacy_author_relation_count": legacy_total,

        "mapped_legacy_relation_count": (
            legacy_total - len(skipped)
        ),

        "approved_legacy_relation_count": sum(
            len(row["legacy_relation_ids"])
            for row in plan
        ),

        "distinct_target_relation_count": len(plan),

        "action_counts": dict(actions),

        "planned_evidence_inserts": sum(
            len(row["evidence_to_insert"])
            for row in plan
        ),

        "held_relation_count": len(holds),
        "hold_reasons": dict(
            Counter(row["reason"] for row in holds)
        ),

        "skipped_relation_count": len(skipped),

        "target_status_counts": [
            {
                "fact_status": key[0],
                "evidence_status": key[1],
                "next_hop_eligible": key[2],
                "count": count,
            }
            for key, count in sorted(states.items())
        ],

        "result": "planned",
    }


# =========================================================
# 14. Main
# =========================================================

def main():

    parser = argparse.ArgumentParser()

    modes = parser.add_mutually_exclusive_group()

    modes.add_argument("--dry-run", action="store_true")
    modes.add_argument("--test-apply", action="store_true")
    modes.add_argument("--apply", action="store_true")

    args = parser.parse_args()

    mode = (
        "apply"
        if args.apply
        else (
            "test-apply"
            if args.test_apply
            else "dry-run"
        )
    )

    write_mode = mode != "dry-run"

    validate_environment()

    DATA_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    OUTPUT_SUMMARY.unlink(missing_ok=True)

    run_id = str(uuid.uuid4())

    (
        mapping_summary,
        all_books,
        all_editions,
        selected_books,
        selected_editions,
    ) = load_mapping()

    if not selected_books:
        raise RuntimeError("No selected books")

    summary = None

    with connect_db(
        LEGACY_DB,
        read_only=True,
    ) as old_conn:

        with connect_db(
            INTEGRATED_DB,
            read_only=not write_mode,
        ) as new_conn:

            with old_conn.transaction():

                old_conn.execute("""
                    SET TRANSACTION
                    ISOLATION LEVEL REPEATABLE READ,
                    READ ONLY
                """)

                with new_conn.transaction(
                    force_rollback=(mode == "test-apply")
                ):

                    if write_mode:

                        new_conn.execute("""
                            SET LOCAL lock_timeout = '15s'
                        """)

                        new_conn.execute("""
                            LOCK TABLE
                                public.content_entity,
                                public.content_entity_evidence,
                                public.content_entity_status_log
                            IN SHARE ROW EXCLUSIVE MODE
                        """)

                        new_conn.execute("""
                            LOCK TABLE
                                public.entity,
                                public.entity_alias,
                                public.content,
                                public.book_edition,
                                book_ingestion.edition_state
                            IN SHARE MODE
                        """)

                    else:

                        new_conn.execute("""
                            SET TRANSACTION
                            ISOLATION LEVEL REPEATABLE READ,
                            READ ONLY
                        """)

                    validate_live_editions(
                        old_conn,
                        new_conn,
                        selected_editions,
                    )

                    plan, holds, skipped, legacy_total = (
                        build_plan(
                            old_conn,
                            new_conn,
                            selected_books,
                            selected_editions,
                        )
                    )

                    expected_total = mapping_summary[
                        "relation_coverage"
                    ]["coverage_by_role"]["author"]

                    if legacy_total != sum(
                        expected_total.values()
                    ):
                        raise RuntimeError(
                            "Legacy relation count changed"
                        )

                    if (
                        legacy_total - len(skipped)
                        != expected_total["MATCHED"]
                    ):
                        raise RuntimeError(
                            "Mapped relation count changed"
                        )

                    summary = make_summary(
                        mode,
                        run_id,
                        mapping_summary,
                        plan,
                        holds,
                        skipped,
                        legacy_total,
                    )

                    write_jsonl(OUTPUT_PLAN, plan)
                    write_jsonl(OUTPUT_HOLDS, holds)
                    write_jsonl(OUTPUT_SKIPPED, skipped)
                    write_json(OUTPUT_SUMMARY, summary)

                    print("\n[RESTORE PLAN]")

                    print(
                        f"Legacy author relations: {legacy_total:,}"
                    )

                    print(
                        f"Mapped relations: "
                        f"{legacy_total - len(skipped):,}"
                    )

                    for action, count in sorted(
                        summary["action_counts"].items()
                    ):
                        print(f"  {action}: {count:,}")

                    print(f"Holds: {len(holds):,}")
                    print(f"Skipped: {len(skipped):,}")

                    for reason, count in sorted(
                        summary["hold_reasons"].items()
                    ):
                        print(f"  {reason}: {count:,}")

                    print(
                        "Evidence to insert: "
                        f"{summary['planned_evidence_inserts']:,}"
                    )

                    if write_mode:

                        if holds:

                            print(
                                f"[WARN] {len(holds):,} held relations "
                                "will not be migrated."
                            )

                        summary["apply_counts"] = apply_plan(
                            new_conn,
                            plan,
                        )

                        validate_after(new_conn, plan)

    summary["result"] = {
        "dry-run": "dry_run_completed",
        "test-apply": "test_apply_rolled_back",
        "apply": "committed",
    }[mode]

    summary["database_modified"] = (
        mode == "apply"
        and any(
            summary.get("apply_counts", {}).values()
        )
    )

    summary["completed_at"] = datetime.now(
        timezone.utc
    ).isoformat()

    write_json(OUTPUT_SUMMARY, summary)

    print(f"\n[INFO] Output: {DATA_DIR}")
    print(f"[DONE] {summary['result']}")


if __name__ == "__main__":
    main()
