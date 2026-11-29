
import os
import re
import json
import unicodedata

from pathlib import Path
from collections import defaultdict, Counter
from datetime import datetime, timezone

import psycopg
from psycopg.rows import dict_row
from psycopg.conninfo import conninfo_to_dict, make_conninfo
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

INPUT_MAPPING = DATA_DIR / "01_book_mapping.jsonl"
INPUT_EDITION = DATA_DIR / "01_edition_mapping.jsonl"
INPUT_SUMMARY = DATA_DIR / "01_summary.json"

OUTPUT_MAPPING = DATA_DIR / "01_2_book_mapping.jsonl"
OUTPUT_EDITION = DATA_DIR / "01_2_edition_mapping.jsonl"
OUTPUT_REVIEW = DATA_DIR / "01_2_review_candidates.jsonl"
OUTPUT_SUMMARY = DATA_DIR / "01_2_summary.json"

POLICY_VERSION = "legacy-book-secondary-mapping-v1"


# =========================================================
# 2. 공통 함수
# =========================================================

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
            f.write(
                json.dumps(
                    row,
                    ensure_ascii=False,
                    default=str,
                )
                + "\n"
            )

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


def normalize_text(value):

    if value is None:
        return ""

    value = unicodedata.normalize(
        "NFKC",
        str(value),
    )

    value = value.casefold().strip()

    return re.sub(r"\s+", " ", value)


def normalize_title(value):

    value = normalize_text(value)

    # 구두점과 공백만 정규화.
    # 권차, 숫자, 부제는 제거하지 않음.
    value = re.sub(
        r"[^\w\s]",
        " ",
        value,
    )

    return re.sub(
        r"\s+",
        "",
        value,
    )


def normalize_isbn(value):

    if value is None:
        return None

    value = re.sub(
        r"[\s-]+",
        "",
        str(value),
    )

    if not re.fullmatch(r"[0-9]{13}", value):
        return None

    if not value.startswith(("978", "979")):
        return None

    checksum = sum(
        int(digit) * (1 if i % 2 == 0 else 3)
        for i, digit in enumerate(value[:12])
    )

    if (10 - checksum % 10) % 10 != int(value[-1]):
        return None

    return value


def normalize_product_id(value):

    if value is None:
        return None

    value = str(value).strip()

    if not re.fullmatch(r"[0-9]+", value):
        return None

    if int(value) <= 0:
        return None

    return value


# =========================================================
# 3. DB 연결
# =========================================================

def validate_environment():

    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL이 없습니다.")

    if LEGACY_DB != "backup_20261030":
        raise RuntimeError(
            f"기존 DB 설정 오류: {LEGACY_DB}"
        )

    if INTEGRATED_DB != (
        "content_exploration_shared_20261128"
    ):
        raise RuntimeError(
            f"통합 DB 설정 오류: {INTEGRATED_DB}"
        )


def connect_db(database_name):

    params = conninfo_to_dict(DATABASE_URL)
    params["dbname"] = database_name

    conn = psycopg.connect(
        make_conninfo(**params),
        row_factory=dict_row,
        autocommit=True,
    )

    try:

        conn.execute(
            "SET default_transaction_read_only = on"
        )

        actual = conn.execute(
            "SELECT current_database() AS db"
        ).fetchone()["db"]

        if actual != database_name:
            raise RuntimeError(
                f"DB 불일치: {actual}"
            )

        print(
            f"[INFO] Connected: {actual} (READ ONLY)"
        )

        return conn

    except Exception:

        conn.close()
        raise


# =========================================================
# 4. 기존 매핑 파일 검증
# =========================================================

def load_previous_results():

    with INPUT_SUMMARY.open(
        "r",
        encoding="utf-8",
    ) as f:

        summary = json.load(f)

    if summary.get("result") != "completed":
        raise RuntimeError(
            "01번 실행이 정상 완료되지 않았습니다."
        )

    if summary.get("legacy_database") != LEGACY_DB:
        raise RuntimeError(
            "01번 기존 DB 이름 불일치"
        )

    if summary.get("integrated_database") != INTEGRATED_DB:
        raise RuntimeError(
            "01번 통합 DB 이름 불일치"
        )

    if summary.get("policy_version") != (
        "legacy-book-isbn-mapping-v1"
    ):
        raise RuntimeError(
            "01번 정책 버전 불일치"
        )

    books = read_jsonl(INPUT_MAPPING)
    editions = read_jsonl(INPUT_EDITION)

    for rows in (books, editions):

        for row in rows:

            if row.get("run_id") != summary["run_id"]:
                raise RuntimeError(
                    "01번 결과 파일의 run_id 불일치"
                )

            if row.get("legacy_database") != LEGACY_DB:
                raise RuntimeError(
                    "01번 행의 기존 DB 이름 불일치"
                )

            if row.get("integrated_database") != INTEGRATED_DB:
                raise RuntimeError(
                    "01번 행의 통합 DB 이름 불일치"
                )

    if len(books) != summary["legacy_book_count"]:
        raise RuntimeError(
            "01번 콘텐츠 매핑 건수 불일치"
        )

    if len(editions) != summary["legacy_edition_count"]:
        raise RuntimeError(
            "01번 판본 매핑 건수 불일치"
        )

    if len({
        r["legacy_content_id"] for r in books
    }) != len(books):

        raise RuntimeError(
            "01번 콘텐츠 매핑 ID 중복"
        )

    if len({
        r["legacy_book_edition_id"] for r in editions
    }) != len(editions):

        raise RuntimeError(
            "01번 판본 매핑 ID 중복"
        )

    return books, editions, summary


# =========================================================
# 5. 기존 DB 조회
# =========================================================

def load_legacy_data(conn):

    editions = conn.execute(
        """
        SELECT
            be.book_edition_id,
            be.content_id,
            be.isbn13,
            be.yes24_product_id,
            c.title
        FROM public.book_edition be
        JOIN public.content c
            ON c.content_id = be.content_id
        WHERE c.content_type = 'book'
        ORDER BY be.book_edition_id
        """
    ).fetchall()

    authors = conn.execute(
        """
        SELECT DISTINCT
            ce.content_id,
            COALESCE(
                e.canonical_entity_id,
                e.entity_id
            ) AS canonical_entity_id,
            root.entity_name AS author_name,
            ce.fact_status,
            ce.evidence_status
        FROM public.content_entity ce
        JOIN public.content c
            ON c.content_id = ce.content_id
        JOIN public.entity e
            ON e.entity_id = ce.entity_id
        JOIN public.entity root
            ON root.entity_id = COALESCE(
                e.canonical_entity_id,
                e.entity_id
            )
        WHERE c.content_type = 'book'
          AND ce.link_role = 'author'
          AND e.entity_type = 'PERSON'
          AND root.entity_type = 'PERSON'
          AND root.canonical_entity_id IS NULL
          AND ce.fact_status IN (
              'verified',
              'proposed'
          )
          AND ce.evidence_status IN (
              'checked',
              'unchecked'
          )
        """
    ).fetchall()

    relations = conn.execute(
        """
        SELECT
            ce.content_entity_id,
            ce.content_id,
            COALESCE(
                e.canonical_entity_id,
                e.entity_id
            ) AS canonical_entity_id,
            ce.link_role
        FROM public.content_entity ce
        JOIN public.content c
            ON c.content_id = ce.content_id
        JOIN public.entity e
            ON e.entity_id = ce.entity_id
        WHERE c.content_type = 'book'
          AND ce.link_role IN (
              'author',
              'represents_work'
          )
        """
    ).fetchall()

    return editions, authors, relations


# =========================================================
# 6. 신규 DB 조회
# =========================================================

def load_integrated_data(conn):

    editions = conn.execute(
        """
        SELECT
            be.book_edition_id,
            be.content_id,
            be.isbn13,
            be.yes24_product_id,
            c.title
        FROM serving_v1.book_edition be
        JOIN serving_v1.content c
            ON c.content_id = be.content_id
        WHERE c.content_type = 'book'
        ORDER BY be.book_edition_id
        """
    ).fetchall()

    authors = conn.execute(
        """
        SELECT DISTINCT
            content_id,
            author_name,
            author_role,
            role_basis
        FROM book_ingestion.v_book_author_catalogue_v1
        WHERE author_role IN (
            'author',
            'original_author',
            'comic_creator'
        )
          AND role_basis IN (
              'EXPLICIT',
              'EXPLICIT_COMPOSITE'
          )
        """
    ).fetchall()

    return editions, authors


# =========================================================
# 7. 인덱스 생성
# =========================================================

def build_indexes(
    legacy_editions,
    legacy_authors,
    integrated_editions,
    integrated_authors,
):

    old_by_content = defaultdict(list)
    old_authors = defaultdict(list)

    new_by_id = {}
    new_by_product = defaultdict(list)
    new_by_title = defaultdict(list)
    new_by_normalized_title = defaultdict(list)
    new_authors = defaultdict(list)

    for row in legacy_editions:

        old_by_content[row["content_id"]].append(row)

    for row in legacy_authors:

        old_authors[row["content_id"]].append(row)

    for row in integrated_editions:

        edition_id = row["book_edition_id"]

        if edition_id in new_by_id:
            raise RuntimeError(
                f"신규 판본 ID 중복: {edition_id}"
            )

        new_by_id[edition_id] = row

        product_id = normalize_product_id(
            row["yes24_product_id"]
        )

        if product_id:
            new_by_product[product_id].append(row)

        title = normalize_text(row["title"])

        if title:
            new_by_title[title].append(row)

        normalized = normalize_title(row["title"])

        if normalized:
            new_by_normalized_title[
                normalized
            ].append(row)

    for row in integrated_authors:

        new_authors[row["content_id"]].append(row)

    return {
        "old_by_content": old_by_content,
        "old_authors": old_authors,
        "new_by_id": new_by_id,
        "new_by_product": new_by_product,
        "new_by_title": new_by_title,
        "new_by_normalized_title": (
            new_by_normalized_title
        ),
        "new_authors": new_authors,
    }


# =========================================================
# 8. 기존 01번 매핑 재검증
# =========================================================

def validate_previous_mapping(
    previous_books,
    previous_editions,
    legacy_editions,
    indexes,
):

    old_by_id = {
        r["book_edition_id"]: r
        for r in legacy_editions
    }

    if len(old_by_id) != len(legacy_editions):
        raise RuntimeError("기존 판본 ID 중복")

    if len(previous_editions) != len(legacy_editions):
        raise RuntimeError(
            "01번 실행 이후 기존 판본 건수 변경"
        )

    edition_groups = defaultdict(list)

    for row in previous_editions:

        old = old_by_id.get(
            row["legacy_book_edition_id"]
        )

        if not old:
            raise RuntimeError(
                "기존 판본이 변경되었습니다."
            )

        if (
            old["content_id"] != row["legacy_content_id"]
            or old["isbn13"] != row["legacy_isbn13"]
            or old["title"] != row["legacy_title"]
        ):
            raise RuntimeError(
                "01번 실행 이후 기존 판본 정보 변경"
            )

        edition_groups[
            row["legacy_content_id"]
        ].append(row)

        if row["status"] != "MATCHED":
            continue

        new = indexes["new_by_id"].get(
            row["integrated_book_edition_id"]
        )

        if not new:
            raise RuntimeError(
                "기존 매핑 대상 판본이 사라졌습니다."
            )

        if (
            new["content_id"] != row["integrated_content_id"]
            or normalize_isbn(new["isbn13"])
            != normalize_isbn(old["isbn13"])
        ):
            raise RuntimeError(
                "01번 실행 이후 신규 판본 매핑 변경"
            )

    for book in previous_books:

        if book["status"] != "MATCHED":
            continue

        rows = edition_groups[
            book["legacy_content_id"]
        ]

        if not rows or any(
            r["status"] != "MATCHED"
            or r["integrated_content_id"]
            != book["integrated_content_id"]
            for r in rows
        ):
            raise RuntimeError(
                "기존 콘텐츠·판본 매핑 불일치"
            )


# =========================================================
# 9. YES24 상품 ID 기반 매핑
# =========================================================

def match_product_id(old, indexes):

    product_id = normalize_product_id(
        old["yes24_product_id"]
    )

    if not product_id:
        return None, "missing_product_id", []

    candidates = indexes["new_by_product"].get(
        product_id,
        [],
    )

    if not candidates:
        return None, "product_id_not_found", []

    if len(candidates) != 1:
        return (
            None,
            "duplicate_product_id",
            candidates,
        )

    target = candidates[0]

    old_isbn = normalize_isbn(old["isbn13"])
    new_isbn = normalize_isbn(target["isbn13"])

    # 상품 ID가 같아도 유효 ISBN이 서로 다르면 보류.
    if (
        old_isbn
        and new_isbn
        and old_isbn != new_isbn
    ):
        return (
            None,
            "product_id_isbn_conflict",
            candidates,
        )

    # 상품 ID가 같더라도 제목이 크게 다르면 보류.
    if (
        not normalize_title(old["title"])
        or normalize_title(old["title"])
        != normalize_title(target["title"])
    ):
        return (
            None,
            "product_id_title_review",
            candidates,
        )

    return target, "yes24_product_id_exact", candidates


# =========================================================
# 10. 제목 및 저자 후보 생성
# =========================================================

def collect_title_candidates(old, indexes):

    candidates = {}

    exact_title = normalize_text(old["title"])
    normalized_title = normalize_title(old["title"])

    for row in indexes["new_by_title"].get(
        exact_title,
        [],
    ):

        candidates[row["book_edition_id"]] = (
            row,
            "title_exact",
        )

    for row in indexes[
        "new_by_normalized_title"
    ].get(normalized_title, []):

        candidates.setdefault(
            row["book_edition_id"],
            (row, "title_normalized"),
        )

    old_author_rows = indexes["old_authors"].get(
        old["content_id"],
        [],
    )

    old_names = {
        normalize_text(r["author_name"])
        for r in old_author_rows
        if normalize_text(r["author_name"])
    }

    old_verified_names = {
        normalize_text(r["author_name"])
        for r in old_author_rows
        if (
            r["fact_status"] == "verified"
            and r["evidence_status"] == "checked"
            and normalize_text(r["author_name"])
        )
    }

    grouped = {}

    for row, title_method in candidates.values():

        content_id = row["content_id"]

        author_rows = indexes["new_authors"].get(
            content_id,
            [],
        )

        new_names = {
            normalize_text(a["author_name"])
            for a in author_rows
            if normalize_text(a["author_name"])
        }

        shared = old_names & new_names
        verified_shared = old_verified_names & new_names

        if verified_shared:
            priority = 1

        elif shared:
            priority = 2

        else:
            priority = 3

        if content_id not in grouped:

            grouped[content_id] = {
                "integrated_content_id": content_id,
                "integrated_title": row["title"],
                "title_match_method": title_method,
                "priority": priority,
                "old_authors": sorted(old_names),
                "new_authors": sorted(new_names),
                "shared_authors": sorted(shared),
                "shared_verified_authors": sorted(
                    verified_shared
                ),
                "author_set_exact_match": bool(
                    old_names and old_names == new_names
                ),
                "candidate_editions": [],
                "auto_migration_candidate": False,
            }

        group = grouped[content_id]

        if title_method == "title_exact":
            group["title_match_method"] = "title_exact"

        group["candidate_editions"].append({
            "book_edition_id": row["book_edition_id"],
            "isbn13": row["isbn13"],
            "yes24_product_id": row["yes24_product_id"],
        })

    return sorted(
        grouped.values(),
        key=lambda row: (
            row["priority"],
            row["title_match_method"] != "title_exact",
            row["integrated_content_id"],
        ),
    )


# =========================================================
# 11. 미매핑 도서 처리
# =========================================================

def resolve_books(
    previous_books,
    previous_editions,
    indexes,
):

    books = []
    reviews = []

    editions = {
        row["legacy_book_edition_id"]: dict(row)
        for row in previous_editions
    }

    for previous in previous_books:

        row = dict(previous)

        row["previous_status"] = previous["status"]
        row["previous_run_id"] = previous["run_id"]
        row["secondary_match_method"] = None

        if previous["status"] == "MATCHED":

            row["secondary_status"] = "PRESERVED"

            books.append(row)
            continue

        old_id = row["legacy_content_id"]

        old_editions = indexes[
            "old_by_content"
        ].get(old_id, [])

        # 현재 기존 DB는 콘텐츠당 판본 1개.
        # 복수 판본은 임의로 자동 매핑하지 않음.
        if (
            len(old_editions) != 1
            or previous["status"] == "CONFLICT"
        ):

            row["secondary_status"] = "REVIEW_REQUIRED"

            reviews.append({
                "legacy_content_id": old_id,
                "legacy_title": row["legacy_title"],
                "reason": "edition_count_or_conflict_review",
                "legacy_edition_count": len(old_editions),
                "candidates": [],
            })

            books.append(row)
            continue

        old = old_editions[0]

        target, reason, product_candidates = (
            match_product_id(old, indexes)
        )

        if target is not None:

            row.update({
                "integrated_content_id": (
                    target["content_id"]
                ),
                "integrated_title": target["title"],
                "matched_edition_count": 1,
                "matched_isbns": [],
                "candidate_content_ids": [
                    target["content_id"]
                ],
                "edition_status_counts": {
                    "MATCHED": 1
                },
                "status": "MATCHED",
                "reason": None,
                "auto_migration_candidate": True,
                "secondary_status": "MATCHED_PRODUCT_ID",
                "secondary_match_method": (
                    "yes24_product_id_exact"
                ),
            })

            edition = editions[old["book_edition_id"]]

            edition.update({
                "previous_status": edition["status"],
                "integrated_content_id": (
                    target["content_id"]
                ),
                "integrated_book_edition_id": (
                    target["book_edition_id"]
                ),
                "integrated_title": target["title"],
                "integrated_isbn13": target["isbn13"],
                "legacy_yes24_product_id": (
                    old["yes24_product_id"]
                ),
                "integrated_yes24_product_id": (
                    target["yes24_product_id"]
                ),
                "candidate_content_ids": [
                    target["content_id"]
                ],
                "candidate_edition_ids": [
                    target["book_edition_id"]
                ],
                "status": "MATCHED",
                "match_method": "yes24_product_id_exact",
                "reason": None,
            })

            books.append(row)
            continue

        title_candidates = collect_title_candidates(
            old,
            indexes,
        )

        if product_candidates:

            secondary_status = "PRODUCT_ID_REVIEW"

        elif any(
            c["shared_authors"]
            for c in title_candidates
        ):

            secondary_status = "TITLE_AUTHOR_REVIEW"

        elif title_candidates:

            secondary_status = "TITLE_ONLY_REVIEW"

        else:

            secondary_status = "UNRESOLVED"

        row["secondary_status"] = secondary_status
        row["auto_migration_candidate"] = False

        reviews.append({
            "legacy_content_id": old_id,
            "legacy_book_edition_id": old["book_edition_id"],
            "legacy_title": old["title"],
            "legacy_isbn13": old["isbn13"],
            "legacy_yes24_product_id": (
                old["yes24_product_id"]
            ),
            "secondary_status": secondary_status,
            "product_match_reason": reason,
            "product_candidates": product_candidates,
            "title_candidate_count": len(title_candidates),
            "title_candidates": title_candidates,
        })

        books.append(row)

    return books, list(editions.values()), reviews


# =========================================================
# 12. 다대일 관계 재계산
# =========================================================

def mark_many_to_one(books):

    reverse_index = defaultdict(list)

    for row in books:

        row["many_to_one"] = False
        row["related_legacy_content_ids"] = []

        if row["status"] == "MATCHED":

            reverse_index[
                row["integrated_content_id"]
            ].append(row["legacy_content_id"])

    for row in books:

        if row["status"] != "MATCHED":
            continue

        old_ids = reverse_index[
            row["integrated_content_id"]
        ]

        if len(old_ids) > 1:

            row["many_to_one"] = True

            row["related_legacy_content_ids"] = sorted(
                old_ids
            )

    return sum(
        len(ids) > 1
        for ids in reverse_index.values()
    )


# =========================================================
# 13. 관계 복원 가능 범위
# =========================================================

def analyze_relations(relations, books):

    mapping = {
        row["legacy_content_id"]: row
        for row in books
    }

    coverage = defaultdict(Counter)
    target_keys = Counter()

    for relation in relations:

        row = mapping.get(relation["content_id"])

        if row is None:
            raise RuntimeError(
                "관계에 대응하는 콘텐츠 매핑 없음"
            )

        role = relation["link_role"]
        status = row["status"]

        coverage[role][status] += 1

        if status == "MATCHED":

            target_keys[(
                row["integrated_content_id"],
                relation["canonical_entity_id"],
                role,
            )] += 1

    return {
        "coverage_by_role": {
            role: dict(counts)
            for role, counts in coverage.items()
        },
        "matched_relation_count": sum(
            target_keys.values()
        ),
        "potential_distinct_target_relations": len(
            target_keys
        ),
        "potential_duplicate_target_groups": sum(
            count > 1
            for count in target_keys.values()
        ),
    }


# =========================================================
# 14. Main
# =========================================================

def main():

    validate_environment()

    OUTPUT_SUMMARY.unlink(missing_ok=True)

    started_at = datetime.now(timezone.utc)

    previous_books, previous_editions, previous_summary = (
        load_previous_results()
    )

    with connect_db(LEGACY_DB) as old_conn:

        with connect_db(INTEGRATED_DB) as new_conn:

            with old_conn.transaction():

                old_conn.execute(
                    """
                    SET TRANSACTION
                    ISOLATION LEVEL REPEATABLE READ,
                    READ ONLY
                    """
                )

                with new_conn.transaction():

                    new_conn.execute(
                        """
                        SET TRANSACTION
                        ISOLATION LEVEL REPEATABLE READ,
                        READ ONLY
                        """
                    )

                    old_editions, old_authors, relations = (
                        load_legacy_data(old_conn)
                    )

                    new_editions, new_authors = (
                        load_integrated_data(new_conn)
                    )

    indexes = build_indexes(
        old_editions,
        old_authors,
        new_editions,
        new_authors,
    )

    validate_previous_mapping(
        previous_books,
        previous_editions,
        old_editions,
        indexes,
    )

    old_product_ids = [
        normalize_product_id(r["yes24_product_id"])
        for r in old_editions
    ]

    new_product_ids = [
        normalize_product_id(r["yes24_product_id"])
        for r in new_editions
    ]

    old_product_ids = [
        x for x in old_product_ids if x
    ]

    new_product_ids = [
        x for x in new_product_ids if x
    ]

    print(
        f"[INFO] Legacy editions: {len(old_editions):,}"
    )

    print(
        f"[INFO] Legacy valid product IDs: "
        f"{len(old_product_ids):,}"
    )

    print(
        f"[INFO] Integrated editions: "
        f"{len(new_editions):,}"
    )

    print(
        f"[INFO] Integrated valid product IDs: "
        f"{len(new_product_ids):,}"
    )

    books, editions, reviews = resolve_books(
        previous_books,
        previous_editions,
        indexes,
    )

    many_to_one_count = mark_many_to_one(books)

    coverage = analyze_relations(relations, books)

    if len(books) != len(previous_books):
        raise RuntimeError("콘텐츠 결과 건수 불일치")

    if len(editions) != len(previous_editions):
        raise RuntimeError("판본 결과 건수 불일치")

    status_counts = Counter(
        row["secondary_status"]
        for row in books
    )

    final_counts = Counter(
        row["status"]
        for row in books
    )

    run_id = started_at.strftime(
        "%Y%m%dT%H%M%S%fZ"
    )

    for rows in (books, editions, reviews):

        for row in rows:

            row["previous_run_id"] = previous_summary["run_id"]
            row["run_id"] = run_id
            row["policy_version"] = POLICY_VERSION
            row["legacy_database"] = LEGACY_DB
            row["integrated_database"] = INTEGRATED_DB

    summary = {
        "run_id": run_id,
        "previous_run_id": previous_summary["run_id"],
        "policy_version": POLICY_VERSION,
        "legacy_database": LEGACY_DB,
        "integrated_database": INTEGRATED_DB,

        "legacy_book_count": len(books),
        "legacy_edition_count": len(old_editions),
        "integrated_edition_count": len(new_editions),

        "legacy_valid_product_id_count": len(
            old_product_ids
        ),

        "legacy_unique_product_id_count": len(
            set(old_product_ids)
        ),

        "integrated_valid_product_id_count": len(
            new_product_ids
        ),

        "integrated_unique_product_id_count": len(
            set(new_product_ids)
        ),

        "previous_matched_count": (
            previous_summary["book_mapping_status"]
            .get("MATCHED", 0)
        ),

        "new_product_id_matched_count": (
            status_counts["MATCHED_PRODUCT_ID"]
        ),

        "secondary_status_counts": dict(status_counts),
        "final_mapping_status": dict(final_counts),

        "final_match_rate": round(
            final_counts["MATCHED"] / len(books) * 100,
            4,
        ),

        "many_to_one_group_count": many_to_one_count,
        "review_count": len(reviews),
        "relation_coverage": coverage,

        "database_modified": False,
        "result": "completed",

        "started_at": started_at.isoformat(),
        "completed_at": datetime.now(
            timezone.utc
        ).isoformat(),
    }

    write_jsonl(OUTPUT_MAPPING, books)
    write_jsonl(OUTPUT_EDITION, editions)
    write_jsonl(OUTPUT_REVIEW, reviews)
    write_json(OUTPUT_SUMMARY, summary)

    print("\n" + "=" * 60)
    print("SECONDARY BOOK MAPPING SUMMARY")
    print("=" * 60)

    for status, count in sorted(status_counts.items()):
        print(f"  {status}: {count:,}")

    print("\n[FINAL MAPPING]")

    for status, count in sorted(final_counts.items()):
        print(f"  {status}: {count:,}")

    print("\n[RELATION COVERAGE]")

    for role, counts in coverage[
        "coverage_by_role"
    ].items():

        print(f"  {role}")

        for status, count in sorted(counts.items()):
            print(f"    {status}: {count:,}")

    print(
        f"\n[INFO] Final match rate: "
        f"{summary['final_match_rate']}%"
    )

    print(f"[INFO] Review count: {len(reviews):,}")
    print(f"[INFO] Output: {DATA_DIR}")
    print("[DONE] READ-ONLY mapping completed")


if __name__ == "__main__":
    main()
