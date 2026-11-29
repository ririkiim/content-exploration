import argparse
import json
import os
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import psycopg
from dotenv import load_dotenv
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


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

BOOK_MAPPING_FILE = DATA_DIR / "01_2_book_mapping.jsonl"
EDITION_MAPPING_FILE = DATA_DIR / "01_2_edition_mapping.jsonl"
MAPPING_SUMMARY_FILE = DATA_DIR / "01_2_summary.json"

PLAN_FILE = DATA_DIR / "03_restore_plan.jsonl"
HOLDS_FILE = DATA_DIR / "03_restore_holds.jsonl"
RESULTS_FILE = DATA_DIR / "03_restore_results.jsonl"
SUMMARY_FILE = DATA_DIR / "03_summary.json"

RULE_VERSION = "legacy-original-work-migration-v1"
ORIGINAL_POLICY = "original-work-v1"
MAPPING_POLICY = "legacy-book-secondary-mapping-v1"

STATUS_FIELDS = (
    "fact_status",
    "evidence_status",
    "next_hop_eligible",
    "relation_basis",
    "policy_version",
    "score",
    "score_version",
)

EVIDENCE_FIELDS = (
    "evidence_type",
    "source_name",
    "source_group",
    "source_ref",
    "evidence_text",
    "evidence_location",
    "keyword_id",
    "extraction_id",
    "quote_valid",
)


# =========================================================
# 2. 공통 함수
# =========================================================

def utc_now():
    return datetime.now(timezone.utc).isoformat()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_jsonl(path):
    with path.open("r", encoding="utf-8") as f:
        return [
            json.loads(line)
            for line in f
            if line.strip()
        ]


def write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)

    temp_path = path.with_suffix(path.suffix + ".tmp")

    with temp_path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(
                json.dumps(
                    row,
                    ensure_ascii=False,
                    default=str,
                )
                + "\n"
            )

    temp_path.replace(path)


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)

    temp_path = path.with_suffix(path.suffix + ".tmp")

    with temp_path.open("w", encoding="utf-8") as f:
        json.dump(
            data,
            f,
            ensure_ascii=False,
            indent=2,
            default=str,
        )

    temp_path.replace(path)


def unique_index(rows, field):
    result = {}

    for row in rows:
        key = row[field]

        require(
            key not in result,
            f"Duplicate mapping key: {field}={key}",
        )

        result[key] = row

    return result


def normalize_isbn(value):
    if value is None:
        return None

    value = (
        str(value)
        .strip()
        .replace("-", "")
        .replace(" ", "")
    )

    if len(value) != 13 or not value.isascii():
        return None

    if not value.isdigit():
        return None

    checksum = sum(
        int(char) * (1 if i % 2 == 0 else 3)
        for i, char in enumerate(value[:12])
    )

    expected = (10 - checksum % 10) % 10

    if expected != int(value[-1]):
        return None

    return value


def same_fields(a, b, fields):
    return all(a[field] == b[field] for field in fields)


# =========================================================
# 3. DB 연결
# =========================================================

def validate_environment():
    require(DATABASE_URL, "DATABASE_URL is missing.")
    require(LEGACY_DB, "LEGACY_DATABASE_NAME is missing.")
    require(INTEGRATED_DB, "INTEGRATED_DATABASE_NAME is missing.")

    require(
        LEGACY_DB == "backup_20261030",
        f"Unexpected legacy database: {LEGACY_DB}",
    )

    require(
        INTEGRATED_DB == "content_exploration_shared_20261128",
        f"Unexpected integrated database: {INTEGRATED_DB}",
    )

    require(
        LEGACY_DB != INTEGRATED_DB,
        "Legacy and integrated databases must differ.",
    )


def connect_db(database_name, read_only):
    conn = psycopg.connect(
        make_conninfo(
            DATABASE_URL,
            dbname=database_name,
        ),
        row_factory=dict_row,
        autocommit=True,
    )

    actual_db = conn.execute(
        "SELECT current_database() AS database_name"
    ).fetchone()["database_name"]

    if actual_db != database_name:
        conn.close()
        raise RuntimeError(
            f"Database mismatch: {actual_db}"
        )

    if read_only:
        conn.execute(
            "SET default_transaction_read_only = on"
        )

    mode = "READ ONLY" if read_only else "WRITE"

    print(f"[INFO] Connected: {actual_db} ({mode})")

    return conn


def fetch_one(conn, sql, params=()):
    return conn.execute(sql, params).fetchone()


def fetch_all(conn, sql, params=()):
    return conn.execute(sql, params).fetchall()


# =========================================================
# 4. 매핑 파일 로드
# =========================================================

def load_mapping():
    with MAPPING_SUMMARY_FILE.open(
        "r",
        encoding="utf-8",
    ) as f:
        summary = json.load(f)

    books = read_jsonl(BOOK_MAPPING_FILE)
    editions = read_jsonl(EDITION_MAPPING_FILE)

    book_index = unique_index(
        books,
        "legacy_content_id",
    )

    edition_index = unique_index(
        editions,
        "legacy_book_edition_id",
    )

    selected_books = {}
    selected_editions = {}

    for row in books + editions:
        require(
            row["legacy_database"] == LEGACY_DB,
            "Mapping legacy database mismatch.",
        )

        require(
            row["integrated_database"] == INTEGRATED_DB,
            "Mapping integrated database mismatch.",
        )

        require(
            row["policy_version"] == MAPPING_POLICY,
            "Mapping policy mismatch.",
        )

        require(
            row["run_id"] == summary["run_id"],
            "Mapping run_id mismatch.",
        )

    for old_id, row in book_index.items():
        if row["status"] != "MATCHED":
            continue

        require(
            row["auto_migration_candidate"] is True,
            f"Invalid migration candidate: {old_id}",
        )

        require(
            row["secondary_status"] == "PRESERVED",
            f"Unexpected secondary mapping: {old_id}",
        )

        require(
            row["integrated_content_id"] is not None,
            f"Missing integrated content: {old_id}",
        )

        selected_books[old_id] = row

    for old_edition_id, row in edition_index.items():
        if row["status"] != "MATCHED":
            continue

        old_content_id = row["legacy_content_id"]

        if old_content_id not in selected_books:
            continue

        require(
            row["match_method"] == "isbn13_exact",
            f"Unexpected match method: {old_edition_id}",
        )

        old_isbn = normalize_isbn(row["legacy_isbn13"])
        new_isbn = normalize_isbn(row["integrated_isbn13"])

        require(
            old_isbn is not None and old_isbn == new_isbn,
            f"Invalid ISBN mapping: {old_edition_id}",
        )

        require(
            row["integrated_content_id"]
            == selected_books[old_content_id][
                "integrated_content_id"
            ],
            f"Edition/content mapping mismatch: {old_edition_id}",
        )

        selected_editions.setdefault(
            old_content_id,
            [],
        ).append(row)

    print(f"[INFO] Selected books: {len(selected_books)}")

    print(
        "[INFO] Selected editions: "
        f"{sum(map(len, selected_editions.values()))}"
    )

    return selected_books, selected_editions


# =========================================================
# 5. 신규 UNIQUE 인덱스 확인
# =========================================================

def validate_metadata_index(conn):
    row = fetch_one(
        conn,
        """
        SELECT
            i.indisunique,
            i.indisvalid,
            i.indisready,
            i.indnullsnotdistinct,
            pg_get_expr(
                i.indpred,
                i.indrelid
            ) AS predicate,
            ARRAY(
                SELECT a.attname::text
                FROM unnest(i.indkey)
                    WITH ORDINALITY AS k(attnum, ord)
                JOIN pg_attribute a
                  ON a.attrelid = i.indrelid
                 AND a.attnum = k.attnum
                WHERE k.ord <= i.indnkeyatts
                ORDER BY k.ord
            ) AS key_columns
        FROM pg_index i
        JOIN pg_class idx
          ON idx.oid = i.indexrelid
        WHERE i.indrelid =
            'public.content_entity_evidence'::regclass
          AND idx.relname = 'uq_evidence_metadata_ref'
        """,
    )

    require(
        row is not None,
        "uq_evidence_metadata_ref does not exist.",
    )

    require(
        row["indisunique"]
        and row["indisvalid"]
        and row["indisready"]
        and row["indnullsnotdistinct"],
        "Metadata UNIQUE index is not valid.",
    )

    require(
        row["key_columns"] == [
            "content_entity_id",
            "source_name",
            "source_group",
            "source_ref",
        ],
        "Unexpected metadata index columns.",
    )

    predicate = (
        (row["predicate"] or "")
        .replace("(", "")
        .replace(")", "")
        .replace("::text", "")
        .strip()
    )

    require(
        predicate == "evidence_type = 'metadata'",
        f"Unexpected metadata index predicate: {predicate}",
    )

    print("[VALIDATION] Metadata UNIQUE index OK")


# =========================================================
# 6. 기존 원작 관계 및 근거 조회
# =========================================================

def load_legacy_relations(conn):
    return fetch_all(
        conn,
        """
        SELECT
            ce.*,
            c.title AS content_title,
            e.entity_name,
            e.entity_type
        FROM public.content_entity ce
        JOIN public.content c
          ON c.content_id = ce.content_id
        JOIN public.entity e
          ON e.entity_id = ce.entity_id
        WHERE c.content_type = 'book'
          AND ce.link_role = 'represents_work'
        ORDER BY ce.content_entity_id
        """,
    )


def load_legacy_evidence(conn, relation_id):
    return fetch_all(
        conn,
        """
        SELECT *
        FROM public.content_entity_evidence
        WHERE content_entity_id = %s
        ORDER BY evidence_id
        """,
        (relation_id,),
    )


def load_legacy_status_logs(conn, relation_id):
    return fetch_all(
        conn,
        """
        SELECT *
        FROM public.content_entity_status_log
        WHERE content_entity_id = %s
        ORDER BY log_id
        """,
        (relation_id,),
    )


# =========================================================
# 7. 도서 ISBN 재검증
# =========================================================

def validate_book_mapping(
    legacy_conn,
    integrated_conn,
    mapping,
    editions,
):
    old_content_id = mapping["legacy_content_id"]
    new_content_id = mapping["integrated_content_id"]

    require(
        editions,
        f"Missing matched edition: {old_content_id}",
    )

    require(
        len(editions) == mapping["matched_edition_count"],
        f"Matched edition count mismatch: {old_content_id}",
    )

    for row in editions:
        old_edition = fetch_one(
            legacy_conn,
            """
            SELECT
                b.book_edition_id,
                b.content_id,
                b.isbn13
            FROM public.book_edition b
            JOIN public.content c
              ON c.content_id = b.content_id
            WHERE b.book_edition_id = %s
              AND c.content_type = 'book'
            """,
            (row["legacy_book_edition_id"],),
        )

        new_edition = fetch_one(
            integrated_conn,
            """
            SELECT
                book_edition_id,
                content_id,
                isbn13
            FROM serving_v1.book_edition
            WHERE book_edition_id = %s
            """,
            (row["integrated_book_edition_id"],),
        )

        require(
            old_edition is not None
            and new_edition is not None,
            f"Edition no longer exists: {old_content_id}",
        )

        require(
            old_edition["content_id"] == old_content_id
            and new_edition["content_id"] == new_content_id,
            f"Edition content mismatch: {old_content_id}",
        )

        old_isbn = normalize_isbn(old_edition["isbn13"])
        new_isbn = normalize_isbn(new_edition["isbn13"])

        require(
            old_isbn is not None
            and old_isbn == new_isbn
            and old_isbn
            == normalize_isbn(row["legacy_isbn13"]),
            f"Live ISBN mismatch: {old_content_id}",
        )

    return new_content_id


# =========================================================
# 8. canonical entity 검증
# =========================================================

def resolve_entity(conn, entity_id, expected_type):
    row = fetch_one(
        conn,
        """
        SELECT
            e.entity_id,
            e.entity_name,
            e.entity_type,
            COALESCE(
                e.canonical_entity_id,
                e.entity_id
            ) AS canonical_id,
            root.entity_name AS canonical_name,
            root.entity_type AS canonical_type,
            root.canonical_entity_id AS parent_id
        FROM public.entity e
        LEFT JOIN public.entity root
          ON root.entity_id = COALESCE(
              e.canonical_entity_id,
              e.entity_id
          )
        WHERE e.entity_id = %s
        """,
        (entity_id,),
    )

    require(
        row is not None,
        f"Entity does not exist: {entity_id}",
    )

    require(
        row["entity_type"] == expected_type
        and row["canonical_type"] == expected_type,
        f"Entity type mismatch: {entity_id}",
    )

    require(
        row["parent_id"] is None,
        f"Invalid canonical chain: {entity_id}",
    )

    return row


def validate_preserved_entity(
    legacy_conn,
    integrated_conn,
    entity_id,
    expected_type,
):
    old = resolve_entity(
        legacy_conn,
        entity_id,
        expected_type,
    )

    new = resolve_entity(
        integrated_conn,
        entity_id,
        expected_type,
    )

    old_root_in_new = resolve_entity(
        integrated_conn,
        old["canonical_id"],
        expected_type,
    )

    require(
        old_root_in_new["canonical_id"]
        == new["canonical_id"],
        f"Canonical identity mismatch: {entity_id}",
    )

    require(
        old["entity_name"] == new["entity_name"],
        f"Preserved entity name mismatch: {entity_id}",
    )

    return new["canonical_id"]


# =========================================================
# 9. 영화–WORK 및 저자 관계 확인
# =========================================================

def validate_movie_work(conn, movie_id, work_id):
    rows = fetch_all(
        conn,
        """
        SELECT ce.content_entity_id
        FROM public.content_entity ce
        JOIN public.content c
          ON c.content_id = ce.content_id
        JOIN public.entity e
          ON e.entity_id = ce.entity_id
        WHERE ce.content_id = %s
          AND c.content_type = 'movie'
          AND ce.link_role = 'original_story'
          AND COALESCE(
              e.canonical_entity_id,
              e.entity_id
          ) = %s
          AND ce.fact_status = 'verified'
          AND ce.evidence_status = 'checked'
          AND ce.next_hop_eligible = true
        """,
        (movie_id, work_id),
    )

    require(
        len(rows) == 1,
        f"Missing or duplicate movie-WORK relation: "
        f"{movie_id}, {work_id}",
    )


def validate_author_relation(conn, content_id, author_id):
    rows = fetch_all(
        conn,
        """
        SELECT
            ce.content_entity_id,
            ce.fact_status,
            ce.evidence_status
        FROM public.content_entity ce
        JOIN public.entity e
          ON e.entity_id = ce.entity_id
        WHERE ce.content_id = %s
          AND ce.link_role = 'author'
          AND COALESCE(
              e.canonical_entity_id,
              e.entity_id
          ) = %s
        """,
        (content_id, author_id),
    )

    require(
        len(rows) == 1,
        f"Missing or duplicate author relation: "
        f"{content_id}, {author_id}",
    )

    require(
        rows[0]["fact_status"] != "rejected"
        and rows[0]["evidence_status"] != "insufficient",
        f"Protected author relation: "
        f"{content_id}, {author_id}",
    )

    return rows[0]


# =========================================================
# 10. KMDb credit 보존 여부 확인
# =========================================================

def validate_credits(
    legacy_conn,
    integrated_conn,
    credit_ids,
):
    require(
        isinstance(credit_ids, list) and credit_ids,
        "Missing credit_ids.",
    )

    require(
        all(
            isinstance(i, int)
            and not isinstance(i, bool)
            for i in credit_ids
        ),
        "Invalid credit_ids.",
    )

    fields = (
        "credit_id",
        "kmdb_id",
        "person_id",
        "person_name",
        "link_role",
        "original_title",
        "original_type",
        "original_parse_status",
    )

    sql = """
        SELECT
            credit_id,
            kmdb_id,
            person_id,
            person_name,
            link_role,
            original_title,
            original_type,
            original_parse_status
        FROM public.kmdb_credit
        WHERE credit_id = %s
    """

    for credit_id in set(credit_ids):
        old = fetch_one(
            legacy_conn,
            sql,
            (credit_id,),
        )

        new = fetch_one(
            integrated_conn,
            sql,
            (credit_id,),
        )

        require(
            old is not None and new is not None,
            f"Missing KMDb credit: {credit_id}",
        )

        require(
            same_fields(old, new, fields),
            f"KMDb credit changed: {credit_id}",
        )


# =========================================================
# 11. 기존 근거 변환
# =========================================================

def transform_evidence(
    legacy_conn,
    integrated_conn,
    relation,
    evidence,
    new_content_id,
    work_id,
):
    require(
        evidence["evidence_type"] == "metadata",
        "Unexpected evidence type.",
    )

    require(
        evidence["source_name"] == "kmdb_nlk"
        and evidence["source_group"] == ORIGINAL_POLICY,
        "Unexpected original-work evidence source.",
    )

    require(
        evidence["keyword_id"] is None
        and evidence["extraction_id"] is None,
        "Unexpected evidence foreign key.",
    )

    location = evidence["evidence_location"]

    require(
        isinstance(location, dict),
        "Invalid evidence_location.",
    )

    require(
        "_legacy_migration" not in location,
        "Evidence already contains migration metadata.",
    )

    old_content_id = relation["content_id"]

    require(
        location.get("book_content_id") == old_content_id,
        "Evidence book_content_id mismatch.",
    )

    movie_id = location.get("kmdb_content_id")

    require(
        isinstance(movie_id, int)
        and not isinstance(movie_id, bool),
        "Invalid kmdb_content_id.",
    )

    expected_old_ref = (
        f"original_work:{movie_id}:{old_content_id}"
    )

    require(
        evidence["source_ref"] == expected_old_ref,
        "Unexpected source_ref.",
    )

    validate_movie_work(
        integrated_conn,
        movie_id,
        work_id,
    )

    validate_credits(
        legacy_conn,
        integrated_conn,
        location.get("credit_ids"),
    )

    author_map = location.get("author_entity_ids")
    shared_authors = location.get("shared_authors")

    require(
        isinstance(author_map, dict) and author_map,
        "Missing author_entity_ids.",
    )

    require(
        isinstance(shared_authors, list)
        and shared_authors
        and set(shared_authors) == set(author_map),
        "Shared author evidence mismatch.",
    )

    new_author_map = {}

    for author_name, entity_ids in author_map.items():
        require(
            isinstance(entity_ids, list) and entity_ids,
            f"Missing author IDs: {author_name}",
        )

        canonical_ids = set()

        for entity_id in entity_ids:
            author_id = validate_preserved_entity(
                legacy_conn,
                integrated_conn,
                entity_id,
                "PERSON",
            )

            author_relation = validate_author_relation(
                integrated_conn,
                new_content_id,
                author_id,
            )

            if relation["next_hop_eligible"]:
                require(
                    author_relation["fact_status"]
                    == "verified"
                    and author_relation["evidence_status"]
                    == "checked",
                    f"Verified author evidence missing: "
                    f"{author_name}",
                )

            canonical_ids.add(author_id)

        new_author_map[author_name] = sorted(
            canonical_ids
        )

    new_location = dict(location)

    new_location["book_content_id"] = new_content_id
    new_location["author_entity_ids"] = new_author_map

    new_location["_legacy_migration"] = {
        "rule_version": RULE_VERSION,
        "legacy_database": LEGACY_DB,
        "legacy_content_entity_id": relation[
            "content_entity_id"
        ],
        "legacy_evidence_id": evidence["evidence_id"],
        "legacy_content_id": old_content_id,
        "legacy_entity_id": relation["entity_id"],
        "legacy_source_ref": evidence["source_ref"],
        "legacy_status": {
            field: relation[field]
            for field in (
                "fact_status",
                "evidence_status",
                "next_hop_eligible",
            )
        },
        "original_evidence_location": location,
        "original_created_at": (
            evidence["created_at"].isoformat()
        ),
    }

    return {
        "evidence_type": evidence["evidence_type"],
        "source_name": evidence["source_name"],
        "source_group": evidence["source_group"],
        "source_ref": (
            f"original_work:{movie_id}:{new_content_id}"
        ),
        "evidence_text": evidence["evidence_text"],
        "evidence_location": new_location,
        "keyword_id": None,
        "extraction_id": None,
        "quote_valid": evidence["quote_valid"],
    }


# =========================================================
# 12. 기존 관계 및 근거 중복 확인
# =========================================================

def find_existing_relation(conn, content_id, work_id):
    rows = fetch_all(
        conn,
        """
        SELECT ce.*
        FROM public.content_entity ce
        JOIN public.entity e
          ON e.entity_id = ce.entity_id
        WHERE ce.content_id = %s
          AND ce.link_role = 'represents_work'
          AND COALESCE(
              e.canonical_entity_id,
              e.entity_id
          ) = %s
        """,
        (content_id, work_id),
    )

    require(
        len(rows) <= 1,
        f"Duplicate canonical WORK relations: "
        f"{content_id}, {work_id}",
    )

    return rows[0] if rows else None


def find_existing_evidence(conn, relation_id, evidence):
    rows = fetch_all(
        conn,
        """
        SELECT *
        FROM public.content_entity_evidence
        WHERE content_entity_id = %s
          AND evidence_type = 'metadata'
          AND source_name IS NOT DISTINCT FROM %s
          AND source_group IS NOT DISTINCT FROM %s
          AND source_ref IS NOT DISTINCT FROM %s
        """,
        (
            relation_id,
            evidence["source_name"],
            evidence["source_group"],
            evidence["source_ref"],
        ),
    )

    require(
        len(rows) <= 1,
        f"Duplicate metadata evidence: {relation_id}",
    )

    return rows[0] if rows else None


def find_candidate_overlap(conn, content_id, work_id):
    return fetch_all(
        conn,
        """
        SELECT
            relation_key,
            link_role,
            fact_status,
            evidence_status,
            traversal_eligible,
            source_layer
        FROM serving_v1.content_entity
        WHERE content_id = %s
          AND canonical_entity_id = %s
          AND source_layer = 'book_original_candidate'
        ORDER BY relation_key
        """,
        (content_id, work_id),
    )


# =========================================================
# 13. 복원 계획 생성
# =========================================================

def build_plan(
    legacy_conn,
    integrated_conn,
    book_mapping,
    edition_mapping,
):
    relations = load_legacy_relations(legacy_conn)

    plan = []
    holds = []
    skipped = []
    seen_keys = set()

    for relation in relations:
        old_relation_id = relation["content_entity_id"]
        old_content_id = relation["content_id"]

        base = {
            "legacy_content_entity_id": old_relation_id,
            "legacy_content_id": old_content_id,
            "legacy_title": relation["content_title"],
            "legacy_entity_id": relation["entity_id"],
            "work_name": relation["entity_name"],
        }

        if old_content_id not in book_mapping:
            skipped.append({
                **base,
                "action": "SKIPPED",
                "reason": "book_not_mapped",
            })

            continue

        try:
            require(
                relation["policy_version"] == ORIGINAL_POLICY
                and relation["relation_basis"] == "source_fact"
                and relation["entity_type"] == "WORK",
                "Unexpected original-work relation.",
            )

            require(
                relation["fact_status"] != "rejected"
                and relation["evidence_status"]
                != "insufficient",
                "Protected relation status.",
            )

            require(
                not relation["next_hop_eligible"]
                or (
                    relation["fact_status"] == "verified"
                    and relation["evidence_status"] == "checked"
                ),
                "Invalid next-hop status.",
            )

            require(
                not load_legacy_status_logs(
                    legacy_conn,
                    old_relation_id,
                ),
                "Legacy status logs require separate migration.",
            )

            new_content_id = validate_book_mapping(
                legacy_conn,
                integrated_conn,
                book_mapping[old_content_id],
                edition_mapping.get(old_content_id, []),
            )

            work_id = validate_preserved_entity(
                legacy_conn,
                integrated_conn,
                relation["entity_id"],
                "WORK",
            )

            key = (
                new_content_id,
                work_id,
                "represents_work",
            )

            require(
                key not in seen_keys,
                f"Duplicate migration target: {key}",
            )

            legacy_evidence = load_legacy_evidence(
                legacy_conn,
                old_relation_id,
            )

            require(
                legacy_evidence,
                "Missing legacy evidence.",
            )

            transformed = [
                transform_evidence(
                    legacy_conn,
                    integrated_conn,
                    relation,
                    evidence,
                    new_content_id,
                    work_id,
                )
                for evidence in legacy_evidence
            ]

            evidence_keys = [
                (
                    ev["source_name"],
                    ev["source_group"],
                    ev["source_ref"],
                )
                for ev in transformed
            ]

            require(
                len(evidence_keys)
                == len(set(evidence_keys)),
                "Duplicate transformed evidence keys.",
            )

            existing = find_existing_relation(
                integrated_conn,
                new_content_id,
                work_id,
            )

            evidence_to_insert = []

            if existing is None:
                action = "INSERT_RELATION"
                target_relation_id = None
                evidence_to_insert = transformed

            else:
                require(
                    same_fields(
                        relation,
                        existing,
                        STATUS_FIELDS,
                    ),
                    "Existing relation status or policy conflict.",
                )

                target_relation_id = existing[
                    "content_entity_id"
                ]

                for evidence in transformed:
                    old = find_existing_evidence(
                        integrated_conn,
                        target_relation_id,
                        evidence,
                    )

                    if old is None:
                        evidence_to_insert.append(evidence)

                    else:
                        require(
                            same_fields(
                                old,
                                evidence,
                                EVIDENCE_FIELDS,
                            ),
                            "Existing evidence payload conflict.",
                        )

                action = (
                    "INSERT_EVIDENCE"
                    if evidence_to_insert
                    else "UNCHANGED"
                )

            overlap = find_candidate_overlap(
                integrated_conn,
                new_content_id,
                work_id,
            )

            plan.append({
                **base,
                "integrated_content_id": new_content_id,
                "canonical_entity_id": work_id,
                "link_role": "represents_work",
                "relation_status": {
                    field: relation[field]
                    for field in STATUS_FIELDS
                },
                "target_relation_id": target_relation_id,
                "action": action,
                "all_evidence": transformed,
                "evidence_to_insert": evidence_to_insert,
                "candidate_overlap": overlap,
            })

            seen_keys.add(key)

        except ValueError as exc:
            holds.append({
                **base,
                "action": "HOLD",
                "reason": str(exc),
            })

    require(
        len(relations)
        == len(plan) + len(holds) + len(skipped),
        "Restore plan accounting mismatch.",
    )

    return relations, plan, holds, skipped


# =========================================================
# 14. 관계 및 근거 적재
# =========================================================

def insert_relation(conn, item):
    status = item["relation_status"]

    row = fetch_one(
        conn,
        """
        INSERT INTO public.content_entity (
            content_id,
            entity_id,
            link_role,
            fact_status,
            evidence_status,
            relation_basis,
            next_hop_eligible,
            policy_version,
            score,
            score_version
        )
        VALUES (
            %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s
        )
        RETURNING content_entity_id
        """,
        (
            item["integrated_content_id"],
            item["canonical_entity_id"],
            item["link_role"],
            status["fact_status"],
            status["evidence_status"],
            status["relation_basis"],
            status["next_hop_eligible"],
            status["policy_version"],
            status["score"],
            status["score_version"],
        ),
    )

    return row["content_entity_id"]


def insert_evidence(conn, relation_id, evidence):
    row = fetch_one(
        conn,
        """
        INSERT INTO public.content_entity_evidence (
            content_entity_id,
            evidence_type,
            source_name,
            source_group,
            source_ref,
            evidence_text,
            evidence_location,
            keyword_id,
            extraction_id,
            quote_valid
        )
        VALUES (
            %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s
        )
        ON CONFLICT (
            content_entity_id,
            source_name,
            source_group,
            source_ref
        )
        WHERE evidence_type = 'metadata'
        DO NOTHING
        RETURNING evidence_id
        """,
        (
            relation_id,
            evidence["evidence_type"],
            evidence["source_name"],
            evidence["source_group"],
            evidence["source_ref"],
            evidence["evidence_text"],
            Jsonb(evidence["evidence_location"]),
            evidence["keyword_id"],
            evidence["extraction_id"],
            evidence["quote_valid"],
        ),
    )

    if row is not None:
        return True

    existing = find_existing_evidence(
        conn,
        relation_id,
        evidence,
    )

    require(
        existing is not None
        and same_fields(
            existing,
            evidence,
            EVIDENCE_FIELDS,
        ),
        f"Metadata UNIQUE conflict with different payload: "
        f"{relation_id}",
    )

    return False


def apply_plan(conn, plan):
    results = []

    for item in plan:
        relation_id = item["target_relation_id"]

        if item["action"] == "INSERT_RELATION":
            relation_id = insert_relation(conn, item)

        require(
            relation_id is not None,
            "Missing target relation ID.",
        )

        inserted_evidence = 0

        for evidence in item["evidence_to_insert"]:
            inserted_evidence += int(
                insert_evidence(
                    conn,
                    relation_id,
                    evidence,
                )
            )

        item["target_relation_id"] = relation_id

        results.append({
            "legacy_content_entity_id": item[
                "legacy_content_entity_id"
            ],
            "target_relation_id": relation_id,
            "integrated_content_id": item[
                "integrated_content_id"
            ],
            "canonical_entity_id": item[
                "canonical_entity_id"
            ],
            "work_name": item["work_name"],
            "action": item["action"],
            "inserted_evidence": inserted_evidence,
        })

    return results


# =========================================================
# 15. 적재 후 검증
# =========================================================

def validate_after(conn, plan):
    for item in plan:
        relation_id = item["target_relation_id"]

        relation = find_existing_relation(
            conn,
            item["integrated_content_id"],
            item["canonical_entity_id"],
        )

        require(
            relation is not None
            and relation["content_entity_id"] == relation_id,
            f"Restored relation missing: {relation_id}",
        )

        require(
            same_fields(
                relation,
                item["relation_status"],
                STATUS_FIELDS,
            ),
            f"Restored relation status mismatch: {relation_id}",
        )

        for evidence in item["all_evidence"]:
            existing = find_existing_evidence(
                conn,
                relation_id,
                evidence,
            )

            require(
                existing is not None
                and same_fields(
                    existing,
                    evidence,
                    EVIDENCE_FIELDS,
                ),
                f"Restored evidence mismatch: {relation_id}",
            )

        rows = fetch_all(
            conn,
            """
            SELECT
                content_id,
                canonical_entity_id,
                link_role,
                fact_status,
                evidence_status,
                traversal_eligible
            FROM serving_v1.content_entity
            WHERE content_entity_id = %s
              AND source_layer = 'existing_entity'
            """,
            (relation_id,),
        )

        require(
            len(rows) == 1,
            f"Serving view relation mismatch: {relation_id}",
        )

        row = rows[0]
        status = item["relation_status"]

        require(
            row["content_id"]
            == item["integrated_content_id"]
            and row["canonical_entity_id"]
            == item["canonical_entity_id"]
            and row["link_role"] == "represents_work"
            and row["fact_status"] == status["fact_status"]
            and row["evidence_status"]
            == status["evidence_status"]
            and row["traversal_eligible"]
            == status["next_hop_eligible"],
            f"Serving view status mismatch: {relation_id}",
        )

    print(
        "[VALIDATION] Relations, evidence "
        "and serving view OK"
    )


# =========================================================
# 16. 실행 결과 출력
# =========================================================

def print_plan(summary):
    print("\n[RESTORE PLAN]")

    print(
        "Legacy original-work relations: "
        f"{summary['legacy_relations']}"
    )

    print(
        "Mapped relations: "
        f"{summary['mapped_relations']}"
    )

    for action, count in summary["actions"].items():
        print(f"  {action}: {count}")

    print(f"Holds: {summary['holds']}")
    print(f"Skipped: {summary['skipped']}")

    for reason, count in summary["hold_reasons"].items():
        print(f"  {reason}: {count}")

    print(
        "Evidence to insert: "
        f"{summary['evidence_to_insert']}"
    )

    print(
        "Traversal eligible: "
        f"{summary['traversal_eligible']}"
    )

    print(
        "Candidate overlap relations: "
        f"{summary['candidate_overlap_relations']}"
    )


# =========================================================
# 17. 메인 실행
# =========================================================

def main():
    parser = argparse.ArgumentParser()

    modes = parser.add_mutually_exclusive_group()

    modes.add_argument(
        "--dry-run",
        action="store_true",
    )

    modes.add_argument(
        "--test-apply",
        action="store_true",
    )

    modes.add_argument(
        "--apply",
        action="store_true",
    )

    args = parser.parse_args()

    write_mode = args.apply or args.test_apply

    mode = (
        "apply" if args.apply
        else "test-apply" if args.test_apply
        else "dry-run"
    )

    validate_environment()

    book_mapping, edition_mapping = load_mapping()

    summary = {
        "rule_version": RULE_VERSION,
        "mode": mode,
        "legacy_database": LEGACY_DB,
        "integrated_database": INTEGRATED_DB,
        "started_at": utc_now(),
        "database_modified": False,
        "result": "started",
    }

    results = []

    try:
        with connect_db(
            LEGACY_DB,
            read_only=True,
        ) as legacy_conn:

            with connect_db(
                INTEGRATED_DB,
                read_only=not write_mode,
            ) as integrated_conn:

                with legacy_conn.transaction():
                    legacy_conn.execute(
                        """
                        SET TRANSACTION
                        ISOLATION LEVEL REPEATABLE READ
                        READ ONLY
                        """
                    )

                    with integrated_conn.transaction(
                        force_rollback=args.test_apply
                    ):
                        integrated_conn.execute(
                            "SET LOCAL lock_timeout = '15s'"
                        )

                        if write_mode:
                            integrated_conn.execute(
                                """
                                LOCK TABLE
                                    public.content_entity,
                                    public.content_entity_evidence
                                IN SHARE ROW EXCLUSIVE MODE
                                """
                            )

                            integrated_conn.execute(
                                """
                                LOCK TABLE
                                    public.content,
                                    public.entity,
                                    public.book_edition,
                                    public.kmdb_credit,
                                    book_ingestion.edition_state
                                IN SHARE MODE
                                """
                            )

                        else:
                            integrated_conn.execute(
                                """
                                SET TRANSACTION
                                ISOLATION LEVEL REPEATABLE READ
                                READ ONLY
                                """
                            )

                        validate_metadata_index(
                            integrated_conn
                        )

                        (
                            relations,
                            plan,
                            holds,
                            skipped,
                        ) = build_plan(
                            legacy_conn,
                            integrated_conn,
                            book_mapping,
                            edition_mapping,
                        )

                        summary.update({
                            "legacy_relations": len(relations),
                            "mapped_relations": (
                                len(plan) + len(holds)
                            ),
                            "actions": dict(Counter(
                                item["action"]
                                for item in plan
                            )),
                            "holds": len(holds),
                            "skipped": len(skipped),
                            "hold_reasons": dict(Counter(
                                item["reason"]
                                for item in holds
                            )),
                            "evidence_to_insert": sum(
                                len(item["evidence_to_insert"])
                                for item in plan
                            ),
                            "traversal_eligible": sum(
                                item["relation_status"][
                                    "next_hop_eligible"
                                ]
                                for item in plan
                            ),
                            "candidate_overlap_relations": sum(
                                bool(item["candidate_overlap"])
                                for item in plan
                            ),
                        })

                        print_plan(summary)

                        write_jsonl(PLAN_FILE, plan)

                        write_jsonl(
                            HOLDS_FILE,
                            holds + skipped,
                        )

                        if write_mode:
                            if holds:
                                raise RuntimeError(
                                    "Unexpected held relations. "
                                    "Review 03_restore_holds.jsonl."
                                )

                            results = apply_plan(
                                integrated_conn,
                                plan,
                            )

                            validate_after(
                                integrated_conn,
                                plan,
                            )

        # 이 시점에 실제 커밋 또는 롤백 완료

        summary["database_modified"] = bool(
            args.apply
            and any(
                row["action"] == "INSERT_RELATION"
                or row["inserted_evidence"] > 0
                for row in results
            )
        )

        summary["result"] = (
            "committed" if args.apply
            else "test_apply_rolled_back"
            if args.test_apply
            else "dry_run_completed"
        )

        summary["inserted_relations"] = sum(
            row["action"] == "INSERT_RELATION"
            for row in results
        )

        summary["inserted_evidence"] = sum(
            row["inserted_evidence"]
            for row in results
        )

        for row in results:
            row["transaction_result"] = summary["result"]

        summary["completed_at"] = utc_now()

        write_jsonl(RESULTS_FILE, results)
        write_json(SUMMARY_FILE, summary)

    except Exception as exc:
        summary["error"] = str(exc)

        if summary["result"] == "started":
            summary["result"] = "failed"

        summary["completed_at"] = utc_now()

        write_json(SUMMARY_FILE, summary)

        print(f"[ERROR] {exc}")

        raise

    print(f"\n[INFO] Output: {DATA_DIR}")
    print(f"[DONE] {summary['result']}")


if __name__ == "__main__":
    main()