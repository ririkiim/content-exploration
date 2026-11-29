
import os
import re
import json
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
LEGACY_DATABASE_NAME = os.getenv("LEGACY_DATABASE_NAME")
INTEGRATED_DATABASE_NAME = os.getenv("INTEGRATED_DATABASE_NAME")

OUTPUT_DIR = (
    PROJECT_ROOT
    / "structured_relations"
    / "data"
    / "migration"
)

BOOK_MAPPING_FILE = OUTPUT_DIR / "01_book_mapping.jsonl"
EDITION_MAPPING_FILE = OUTPUT_DIR / "01_edition_mapping.jsonl"
ISSUES_FILE = OUTPUT_DIR / "01_mapping_issues.jsonl"
SUMMARY_FILE = OUTPUT_DIR / "01_summary.json"

POLICY_VERSION = "legacy-book-isbn-mapping-v1"

EXPECTED_LEGACY_DB = "backup_20261030"
EXPECTED_INTEGRATED_DB = (
    "content_exploration_shared_20261128"
)

TARGET_ROLES = (
    "author",
    "represents_work",
)


# =========================================================
# 2. 환경 및 DB 접속 검증
# =========================================================

def validate_environment():

    required = {
        "DATABASE_URL": DATABASE_URL,
        "LEGACY_DATABASE_NAME": LEGACY_DATABASE_NAME,
        "INTEGRATED_DATABASE_NAME": INTEGRATED_DATABASE_NAME,
    }

    for name, value in required.items():
        if not value:
            raise RuntimeError(
                f".env에 {name}이 없습니다."
            )

    if LEGACY_DATABASE_NAME == INTEGRATED_DATABASE_NAME:
        raise RuntimeError(
            "기존 DB와 신규 DB가 동일합니다."
        )

    if LEGACY_DATABASE_NAME != EXPECTED_LEGACY_DB:
        raise RuntimeError(
            "기존 DB 이름이 현재 마이그레이션 "
            f"기준과 다릅니다: {LEGACY_DATABASE_NAME}"
        )

    if INTEGRATED_DATABASE_NAME != EXPECTED_INTEGRATED_DB:
        raise RuntimeError(
            "신규 DB 이름이 현재 마이그레이션 "
            f"기준과 다릅니다: {INTEGRATED_DATABASE_NAME}"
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

        actual_db = conn.execute(
            "SELECT current_database() AS db"
        ).fetchone()["db"]

        if actual_db != database_name:
            raise RuntimeError(
                f"DB 접속 불일치: "
                f"expected={database_name}, "
                f"actual={actual_db}"
            )

        read_only = conn.execute(
            "SHOW default_transaction_read_only"
        ).fetchone()["default_transaction_read_only"]

        if read_only != "on":
            raise RuntimeError(
                "읽기 전용 설정에 실패했습니다."
            )

        print(f"[INFO] Connected: {actual_db} (READ ONLY)")

        return conn

    except Exception:
        conn.close()
        raise


def validate_db_objects(conn, object_names):

    for object_name in object_names:

        row = conn.execute(
            """
            SELECT to_regclass(%s) AS object_name
            """,
            (object_name,),
        ).fetchone()

        if row["object_name"] is None:
            raise RuntimeError(
                f"필수 DB 객체 없음: {object_name}"
            )


# =========================================================
# 3. ISBN 정규화 및 유효성 검사
# =========================================================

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

    expected_check_digit = (
        10 - checksum % 10
    ) % 10

    if expected_check_digit != int(value[-1]):
        return None

    return value


# =========================================================
# 4. 기존 DB 조회
# =========================================================

def load_legacy_books(conn):

    return conn.execute(
        """
        SELECT
            c.content_id,
            c.title
        FROM public.content c
        WHERE c.content_type = 'book'
        ORDER BY c.content_id
        """
    ).fetchall()


def load_legacy_editions(conn):

    return conn.execute(
        """
        SELECT
            be.book_edition_id,
            be.content_id,
            be.isbn13,
            c.title
        FROM public.book_edition be
        JOIN public.content c
            ON c.content_id = be.content_id
        WHERE c.content_type = 'book'
        ORDER BY
            be.content_id,
            be.book_edition_id
        """
    ).fetchall()


def load_legacy_relations(conn):

    return conn.execute(
        """
        SELECT
            ce.content_entity_id,
            ce.content_id,
            ce.entity_id,
            COALESCE(
                e.canonical_entity_id,
                e.entity_id
            ) AS canonical_entity_id,
            e.entity_name,
            e.entity_type,
            ce.link_role,
            ce.fact_status,
            ce.evidence_status,
            ce.next_hop_eligible,
            ce.policy_version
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
        ORDER BY ce.content_entity_id
        """
    ).fetchall()


# =========================================================
# 5. 신규 통합 DB 조회
# =========================================================

def load_integrated_books(conn):

    return conn.execute(
        """
        SELECT
            content_id,
            title
        FROM serving_v1.content
        WHERE content_type = 'book'
        ORDER BY content_id
        """
    ).fetchall()


def load_integrated_editions(conn):

    return conn.execute(
        """
        SELECT
            be.book_edition_id,
            be.content_id,
            be.isbn13,
            c.title
        FROM serving_v1.book_edition be
        JOIN serving_v1.content c
            ON c.content_id = be.content_id
        WHERE c.content_type = 'book'
        ORDER BY
            be.content_id,
            be.book_edition_id
        """
    ).fetchall()


# =========================================================
# 6. 조회 결과 무결성 검증
# =========================================================

def validate_unique(rows, key, label):

    counts = Counter(
        row[key] for row in rows
    )

    duplicates = [
        value
        for value, count in counts.items()
        if count > 1
    ]

    if duplicates:
        raise RuntimeError(
            f"{label} 중복 발견: "
            f"{duplicates[:10]}"
        )


def validate_edition_references(
    books,
    editions,
    label,
):

    book_ids = {
        row["content_id"]
        for row in books
    }

    orphan_editions = [
        row["book_edition_id"]
        for row in editions
        if row["content_id"] not in book_ids
    ]

    if orphan_editions:
        raise RuntimeError(
            f"{label} 고아 판본 발견: "
            f"{orphan_editions[:10]}"
        )


# =========================================================
# 7. 신규 ISBN 인덱스 생성
# =========================================================

def build_isbn_index(editions):

    index = defaultdict(list)
    invalid_rows = []

    for row in editions:

        isbn = normalize_isbn(
            row["isbn13"]
        )

        if isbn is None:

            invalid_rows.append({
                "issue_type": "INVALID_INTEGRATED_ISBN",
                "integrated_content_id": row["content_id"],
                "integrated_book_edition_id": (
                    row["book_edition_id"]
                ),
                "isbn13": row["isbn13"],
                "title": row["title"],
            })

            continue

        index[isbn].append(row)

    return index, invalid_rows


# =========================================================
# 8. 기존 판본 -> 신규 판본 매핑
# =========================================================

def map_editions(
    legacy_editions,
    integrated_isbn_index,
):

    mappings = []

    for old in legacy_editions:

        isbn = normalize_isbn(
            old["isbn13"]
        )

        result = {
            "legacy_content_id": old["content_id"],
            "legacy_book_edition_id": (
                old["book_edition_id"]
            ),
            "legacy_title": old["title"],
            "legacy_isbn13": old["isbn13"],
            "normalized_isbn13": isbn,

            "integrated_content_id": None,
            "integrated_book_edition_id": None,
            "integrated_title": None,
            "integrated_isbn13": None,

            "candidate_content_ids": [],
            "candidate_edition_ids": [],

            "status": None,
            "match_method": None,
            "reason": None,
        }

        if isbn is None:

            result["status"] = "INVALID_ISBN"
            result["reason"] = (
                "missing_or_invalid_legacy_isbn"
            )

            mappings.append(result)
            continue

        candidates = integrated_isbn_index.get(
            isbn,
            [],
        )

        result["candidate_content_ids"] = sorted({
            row["content_id"]
            for row in candidates
        })

        result["candidate_edition_ids"] = sorted({
            row["book_edition_id"]
            for row in candidates
        })

        if not candidates:

            result["status"] = "UNMATCHED"
            result["reason"] = (
                "isbn_not_found_in_integrated_db"
            )

        elif len(candidates) != 1:

            result["status"] = "CONFLICT"
            result["reason"] = (
                "multiple_integrated_editions_for_isbn"
            )

        else:

            target = candidates[0]

            result.update({
                "integrated_content_id": (
                    target["content_id"]
                ),
                "integrated_book_edition_id": (
                    target["book_edition_id"]
                ),
                "integrated_title": target["title"],
                "integrated_isbn13": target["isbn13"],
                "status": "MATCHED",
                "match_method": "isbn13_exact",
                "reason": None,
            })

        mappings.append(result)

    return mappings


# =========================================================
# 9. 기존 콘텐츠 -> 신규 콘텐츠 매핑
# =========================================================

def map_books(
    legacy_books,
    edition_mappings,
    integrated_books,
):

    edition_groups = defaultdict(list)

    for row in edition_mappings:
        edition_groups[
            row["legacy_content_id"]
        ].append(row)

    integrated_by_id = {
        row["content_id"]: row
        for row in integrated_books
    }

    mappings = []

    for old in legacy_books:

        old_id = old["content_id"]

        editions = edition_groups.get(
            old_id,
            [],
        )

        matched = [
            row
            for row in editions
            if row["status"] == "MATCHED"
        ]

        conflicts = [
            row
            for row in editions
            if row["status"] == "CONFLICT"
        ]

        valid_isbns = {
            row["normalized_isbn13"]
            for row in editions
            if row["normalized_isbn13"]
        }

        matched_target_ids = {
            row["integrated_content_id"]
            for row in matched
        }

        all_candidate_ids = {
            target_id
            for row in editions
            for target_id in row["candidate_content_ids"]
        }

        result = {
            "legacy_content_id": old_id,
            "legacy_title": old["title"],

            "integrated_content_id": None,
            "integrated_title": None,

            "legacy_edition_count": len(editions),
            "valid_isbn_count": len(valid_isbns),
            "matched_edition_count": len(matched),

            "legacy_isbns": sorted(valid_isbns),

            "matched_isbns": sorted({
                row["normalized_isbn13"]
                for row in matched
            }),

            "candidate_content_ids": sorted(
                all_candidate_ids
            ),

            "edition_status_counts": dict(
                Counter(
                    row["status"]
                    for row in editions
                )
            ),

            "status": None,
            "reason": None,

            "auto_migration_candidate": False,

            "many_to_one": False,
            "related_legacy_content_ids": [],
        }

        if conflicts or len(matched_target_ids) > 1:

            result["status"] = "CONFLICT"
            result["reason"] = (
                "ambiguous_or_multiple_target_contents"
            )

        elif not valid_isbns:

            result["status"] = "NO_ISBN"
            result["reason"] = (
                "no_valid_legacy_isbn"
            )

        elif not matched:

            result["status"] = "UNMATCHED"
            result["reason"] = (
                "no_matching_integrated_isbn"
            )

        else:

            target_id = next(
                iter(matched_target_ids)
            )

            target = integrated_by_id[target_id]

            result["integrated_content_id"] = target_id
            result["integrated_title"] = target["title"]

            if len(matched) == len(editions):

                result["status"] = "MATCHED"

                result[
                    "auto_migration_candidate"
                ] = True

            else:

                result["status"] = "PARTIAL_MATCH"

                result["reason"] = (
                    "some_legacy_editions_not_matched"
                )

        mappings.append(result)

    return mappings


# =========================================================
# 10. 다대일 콘텐츠 매핑 확인
# =========================================================

def mark_many_to_one(book_mappings):

    reverse_index = defaultdict(list)

    for row in book_mappings:

        if row["status"] not in (
            "MATCHED",
            "PARTIAL_MATCH",
        ):
            continue

        target_id = row["integrated_content_id"]

        reverse_index[target_id].append(
            row["legacy_content_id"]
        )

    for row in book_mappings:

        target_id = row["integrated_content_id"]

        old_ids = reverse_index.get(
            target_id,
            [],
        )

        if len(old_ids) > 1:

            row["many_to_one"] = True

            row["related_legacy_content_ids"] = sorted(
                old_ids
            )

    return {
        target_id: sorted(old_ids)
        for target_id, old_ids in reverse_index.items()
        if len(old_ids) > 1
    }


# =========================================================
# 11. 기존 관계의 복원 가능 범위 집계
# =========================================================

def analyze_relation_coverage(
    relations,
    book_mappings,
):

    mapping_by_id = {
        row["legacy_content_id"]: row
        for row in book_mappings
    }

    coverage = defaultdict(Counter)
    target_relation_keys = Counter()
    issues = []

    for relation in relations:

        old_content_id = relation["content_id"]
        role = relation["link_role"]

        mapping = mapping_by_id.get(
            old_content_id
        )

        status = (
            mapping["status"]
            if mapping
            else "MISSING_CONTENT_MAPPING"
        )

        coverage[role][status] += 1

        if status == "MATCHED":

            key = (
                mapping["integrated_content_id"],
                relation["canonical_entity_id"],
                role,
            )

            target_relation_keys[key] += 1

        else:

            issues.append({
                "issue_type": (
                    "RELATION_MAPPING_REVIEW"
                ),
                "legacy_content_entity_id": (
                    relation["content_entity_id"]
                ),
                "legacy_content_id": old_content_id,
                "entity_id": relation["entity_id"],
                "canonical_entity_id": (
                    relation["canonical_entity_id"]
                ),
                "entity_name": relation["entity_name"],
                "link_role": role,
                "fact_status": relation["fact_status"],
                "evidence_status": (
                    relation["evidence_status"]
                ),
                "mapping_status": status,
            })

    duplicate_targets = []

    for key, count in sorted(
        target_relation_keys.items()
    ):

        if count <= 1:
            continue

        content_id, canonical_id, role = key

        duplicate_targets.append({
            "issue_type": (
                "POTENTIAL_DUPLICATE_TARGET_RELATION"
            ),
            "integrated_content_id": content_id,
            "legacy_canonical_entity_id": canonical_id,
            "link_role": role,
            "legacy_relation_count": count,
        })

    issues.extend(duplicate_targets)

    return {
        "coverage_by_role": {
            role: dict(counts)
            for role, counts in coverage.items()
        },
        "matched_relation_count": sum(
            target_relation_keys.values()
        ),
        "potential_distinct_target_relations": len(
            target_relation_keys
        ),
        "potential_duplicate_target_groups": len(
            duplicate_targets
        ),
    }, issues


# =========================================================
# 12. 매핑 결과 검증
# =========================================================

def validate_mapping_results(
    legacy_books,
    legacy_editions,
    book_mappings,
    edition_mappings,
):

    if len(legacy_books) != len(book_mappings):
        raise RuntimeError(
            "콘텐츠 매핑 결과 건수 불일치"
        )

    if len(legacy_editions) != len(edition_mappings):
        raise RuntimeError(
            "판본 매핑 결과 건수 불일치"
        )

    validate_unique(
        book_mappings,
        "legacy_content_id",
        "기존 콘텐츠 매핑",
    )

    validate_unique(
        edition_mappings,
        "legacy_book_edition_id",
        "기존 판본 매핑",
    )

    for row in edition_mappings:

        if row["status"] != "MATCHED":
            continue

        old_isbn = normalize_isbn(
            row["legacy_isbn13"]
        )

        new_isbn = normalize_isbn(
            row["integrated_isbn13"]
        )

        if old_isbn is None or old_isbn != new_isbn:
            raise RuntimeError(
                "MATCHED 판본의 ISBN 불일치"
            )

    for row in book_mappings:

        if row["status"] == "MATCHED":

            if row["integrated_content_id"] is None:
                raise RuntimeError(
                    "MATCHED 콘텐츠의 대상 ID 누락"
                )

            if (
                row["legacy_edition_count"]
                != row["matched_edition_count"]
            ):
                raise RuntimeError(
                    "MATCHED 콘텐츠의 판본 건수 불일치"
                )


# =========================================================
# 13. 결과 파일 저장
# =========================================================

def write_jsonl(path, rows):

    temp_path = path.with_suffix(
        path.suffix + ".tmp"
    )

    with temp_path.open(
        "w",
        encoding="utf-8",
    ) as f:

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

    temp_path = path.with_suffix(
        path.suffix + ".tmp"
    )

    with temp_path.open(
        "w",
        encoding="utf-8",
    ) as f:

        json.dump(
            data,
            f,
            ensure_ascii=False,
            indent=2,
            default=str,
        )

    temp_path.replace(path)


# =========================================================
# 14. 요약 출력
# =========================================================

def print_summary(summary):

    print("\n" + "=" * 60)
    print("LEGACY BOOK MAPPING SUMMARY")
    print("=" * 60)

    print(
        f"Legacy books: "
        f"{summary['legacy_book_count']:,}"
    )

    print(
        f"Legacy editions: "
        f"{summary['legacy_edition_count']:,}"
    )

    print(
        f"Integrated books: "
        f"{summary['integrated_book_count']:,}"
    )

    print(
        f"Integrated editions: "
        f"{summary['integrated_edition_count']:,}"
    )

    print("\n[BOOK MAPPING]")

    for status, count in sorted(
        summary["book_mapping_status"].items()
    ):
        print(f"  {status}: {count:,}")

    print("\n[EDITION MAPPING]")

    for status, count in sorted(
        summary["edition_mapping_status"].items()
    ):
        print(f"  {status}: {count:,}")

    print(
        "\n[MANY TO ONE]"
        f"\n  Groups: "
        f"{summary['many_to_one_group_count']:,}"
    )

    print("\n[RELATION COVERAGE]")

    for role, counts in (
        summary["relation_coverage"]
        ["coverage_by_role"].items()
    ):

        print(f"  {role}")

        for status, count in sorted(
            counts.items()
        ):
            print(f"    {status}: {count:,}")

    print(
        "\n[INFO] Potential matched relations: "
        f"{summary['relation_coverage']['matched_relation_count']:,}"
    )

    print(
        "[INFO] Potential distinct target relations: "
        f"{summary['relation_coverage']['potential_distinct_target_relations']:,}"
    )

    print(
        f"[INFO] Issues: "
        f"{summary['issue_count']:,}"
    )

    print(f"\n[INFO] Output: {OUTPUT_DIR}")
    print("[DONE] READ-ONLY mapping completed")


# =========================================================
# 15. Main
# =========================================================

def main():

    validate_environment()

    OUTPUT_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    # 이전 실행의 완료 요약을 성공 결과로
    # 오인하지 않도록 실행 시작 시 제거
    SUMMARY_FILE.unlink(missing_ok=True)

    started_at = datetime.now(
        timezone.utc
    )

    # -----------------------------------------------------
    # DB 조회
    # -----------------------------------------------------

    with connect_db(
        LEGACY_DATABASE_NAME
    ) as legacy_conn:

        with connect_db(
            INTEGRATED_DATABASE_NAME
        ) as integrated_conn:

            with legacy_conn.transaction():

                legacy_conn.execute(
                    """
                    SET TRANSACTION
                    ISOLATION LEVEL REPEATABLE READ,
                    READ ONLY
                    """
                )

                with integrated_conn.transaction():

                    integrated_conn.execute(
                        """
                        SET TRANSACTION
                        ISOLATION LEVEL REPEATABLE READ,
                        READ ONLY
                        """
                    )

                    validate_db_objects(
                        legacy_conn,
                        (
                            "public.content",
                            "public.book_edition",
                            "public.entity",
                            "public.content_entity",
                        ),
                    )

                    validate_db_objects(
                        integrated_conn,
                        (
                            "serving_v1.content",
                            "serving_v1.book_edition",
                        ),
                    )

                    legacy_books = load_legacy_books(
                        legacy_conn
                    )

                    legacy_editions = load_legacy_editions(
                        legacy_conn
                    )

                    legacy_relations = load_legacy_relations(
                        legacy_conn
                    )

                    integrated_books = load_integrated_books(
                        integrated_conn
                    )

                    integrated_editions = (
                        load_integrated_editions(
                            integrated_conn
                        )
                    )

    print(
        f"[INFO] Legacy books: "
        f"{len(legacy_books):,}"
    )

    print(
        f"[INFO] Integrated books: "
        f"{len(integrated_books):,}"
    )

    print(
        f"[INFO] Legacy target relations: "
        f"{len(legacy_relations):,}"
    )

    if not legacy_books:
        raise RuntimeError(
            "기존 DB에 도서 데이터가 없습니다."
        )

    if not integrated_books or not integrated_editions:
        raise RuntimeError(
            "신규 DB에 활성 도서 또는 판본이 없습니다."
        )

    if not legacy_relations:
        raise RuntimeError(
            "기존 DB에 복원 대상 관계가 없습니다."
        )

    # -----------------------------------------------------
    # 조회 결과 검증
    # -----------------------------------------------------

    validate_unique(
        legacy_books,
        "content_id",
        "기존 콘텐츠",
    )

    validate_unique(
        integrated_books,
        "content_id",
        "신규 콘텐츠",
    )

    validate_unique(
        legacy_editions,
        "book_edition_id",
        "기존 판본",
    )

    validate_unique(
        integrated_editions,
        "book_edition_id",
        "신규 판본",
    )

    validate_unique(
        legacy_relations,
        "content_entity_id",
        "기존 관계",
    )

    validate_edition_references(
        legacy_books,
        legacy_editions,
        "기존 DB",
    )

    validate_edition_references(
        integrated_books,
        integrated_editions,
        "신규 DB",
    )

    # -----------------------------------------------------
    # ISBN 인덱스
    # -----------------------------------------------------

    isbn_index, invalid_integrated = build_isbn_index(
        integrated_editions
    )

    issues = list(
        invalid_integrated
    )

    duplicate_isbns = {
        isbn: rows
        for isbn, rows in isbn_index.items()
        if len(rows) > 1
    }

    for isbn, rows in sorted(
        duplicate_isbns.items()
    ):

        issues.append({
            "issue_type": (
                "DUPLICATE_INTEGRATED_ISBN"
            ),
            "isbn13": isbn,
            "integrated_content_ids": sorted({
                row["content_id"]
                for row in rows
            }),
            "integrated_book_edition_ids": sorted({
                row["book_edition_id"]
                for row in rows
            }),
        })

    # -----------------------------------------------------
    # 판본 및 콘텐츠 매핑
    # -----------------------------------------------------

    edition_mappings = map_editions(
        legacy_editions,
        isbn_index,
    )

    book_mappings = map_books(
        legacy_books,
        edition_mappings,
        integrated_books,
    )

    many_to_one = mark_many_to_one(
        book_mappings
    )

    validate_mapping_results(
        legacy_books,
        legacy_editions,
        book_mappings,
        edition_mappings,
    )

    # -----------------------------------------------------
    # 검토 대상 기록
    # -----------------------------------------------------

    for row in edition_mappings:

        if row["status"] != "MATCHED":

            issues.append({
                "issue_type": "EDITION_MAPPING_REVIEW",
                **row,
            })

    for row in book_mappings:

        if row["status"] != "MATCHED":

            issues.append({
                "issue_type": "BOOK_MAPPING_REVIEW",
                **row,
            })

    for target_id, old_ids in sorted(
        many_to_one.items()
    ):

        issues.append({
            "issue_type": "MANY_TO_ONE_CONTENT_MAPPING",
            "integrated_content_id": target_id,
            "legacy_content_ids": old_ids,
        })

    # -----------------------------------------------------
    # 관계 복원 가능 범위 분석
    # -----------------------------------------------------

    relation_coverage, relation_issues = (
        analyze_relation_coverage(
            legacy_relations,
            book_mappings,
        )
    )

    issues.extend(relation_issues)

    # -----------------------------------------------------
    # 실행 메타데이터
    # -----------------------------------------------------

    run_id = started_at.strftime(
        "%Y%m%dT%H%M%S%fZ"
    )

    for rows in (
        book_mappings,
        edition_mappings,
        issues,
    ):

        for row in rows:

            row["run_id"] = run_id
            row["policy_version"] = POLICY_VERSION
            row["legacy_database"] = LEGACY_DATABASE_NAME
            row["integrated_database"] = (
                INTEGRATED_DATABASE_NAME
            )

    book_status = Counter(
        row["status"]
        for row in book_mappings
    )

    edition_status = Counter(
        row["status"]
        for row in edition_mappings
    )

    summary = {
        "run_id": run_id,
        "policy_version": POLICY_VERSION,

        "legacy_database": LEGACY_DATABASE_NAME,
        "integrated_database": INTEGRATED_DATABASE_NAME,

        "legacy_book_count": len(legacy_books),
        "legacy_edition_count": len(legacy_editions),

        "integrated_book_count": len(integrated_books),
        "integrated_edition_count": len(integrated_editions),

        "integrated_valid_unique_isbn_count": len(
            isbn_index
        ),

        "integrated_invalid_isbn_count": len(
            invalid_integrated
        ),

        "integrated_duplicate_isbn_group_count": len(
            duplicate_isbns
        ),

        "legacy_relation_count": len(
            legacy_relations
        ),

        "legacy_relation_count_by_role": dict(
            Counter(
                row["link_role"]
                for row in legacy_relations
            )
        ),

        "book_mapping_status": dict(book_status),
        "edition_mapping_status": dict(edition_status),

        "book_exact_match_rate": round(
            book_status["MATCHED"]
            / len(legacy_books)
            * 100,
            4,
        ),

        "many_to_one_group_count": len(
            many_to_one
        ),

        "many_to_one_legacy_content_count": sum(
            len(old_ids)
            for old_ids in many_to_one.values()
        ),

        "relation_coverage": relation_coverage,

        "issue_count": len(issues),

        "issue_count_by_type": dict(
            Counter(
                row["issue_type"]
                for row in issues
            )
        ),

        "started_at": started_at.isoformat(),

        "completed_at": datetime.now(
            timezone.utc
        ).isoformat(),

        "database_modified": False,
        "result": "completed",
    }

    # -----------------------------------------------------
    # 결과 저장
    # -----------------------------------------------------

    write_jsonl(
        BOOK_MAPPING_FILE,
        book_mappings,
    )

    write_jsonl(
        EDITION_MAPPING_FILE,
        edition_mappings,
    )

    write_jsonl(
        ISSUES_FILE,
        issues,
    )

    # 요약 파일은 모든 결과 저장 이후 생성
    write_json(
        SUMMARY_FILE,
        summary,
    )

    print_summary(summary)


if __name__ == "__main__":
    main()
