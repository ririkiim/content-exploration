
import argparse
import csv
import os
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

import psycopg
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT.parent.parent / ".env")


def normalize(text):
    return unicodedata.normalize(
        "NFKC", text or ""
    ).strip().casefold()


def get_connection():
    dsn = (
        os.getenv("DATABASE_URL")
        or os.getenv("PG_DSN")
    )
    if not dsn:
        raise RuntimeError(
            "DATABASE_URL 또는 PG_DSN 환경변수가 없습니다."
        )
    return psycopg.connect(dsn)


def load_v2_terms(conn):
    with conn.cursor() as cur:
        cur.execute("""
            SELECT term_id, normalized_term
            FROM dictionary_v2.term
        """)
        db_rows = cur.fetchall()

    exact = defaultdict(set)
    normalized = defaultdict(set)

    for term_id, term in db_rows:
        exact[term].add(term_id)
        normalized[normalize(term)].add(term_id)

    return exact, normalized


def resolve_term(term, exact, normalized):
    matches = exact.get(term, set())

    if len(matches) == 1:
        return next(iter(matches)), "EXACT"

    if len(matches) > 1:
        return None, "AMBIGUOUS"

    matches = normalized.get(normalize(term), set())

    if len(matches) == 1:
        return next(iter(matches)), "NORMALIZED"

    if len(matches) > 1:
        return None, "AMBIGUOUS"

    return None, "UNMATCHED"


def convert_status(status, count):
    status = status.strip().upper()

    if status in ("SUCCESS", "FOUND"):
        return "FOUND" if count > 0 else "EMPTY"

    if status in ("NO_RESULTS", "EMPTY"):
        if count != 0:
            raise ValueError(
                "NO_RESULTS인데 result_count가 0이 아닙니다."
            )
        return "EMPTY"

    if status in ("FAILED", "ERROR"):
        return "FAILED"

    if status in ("PENDING", ""):
        return "PENDING"

    raise ValueError(f"알 수 없는 상태: {status}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--csv", required=True, type=Path
    )
    args = parser.parse_args()

    if not args.csv.is_file():
        raise FileNotFoundError(args.csv)

    conn = get_connection()

    with conn:
        exact, normalized = load_v2_terms(conn)

        records = []
        stats = Counter()
        unmatched = []

        with args.csv.open(
            encoding="utf-8-sig", newline=""
        ) as f:
            reader = csv.DictReader(f)

            required = {
                "term_id", "term", "language",
                "content_df", "status", "result_count"
            }
            if not required.issubset(reader.fieldnames or []):
                raise ValueError(
                    f"CSV 컬럼 부족: {required - set(reader.fieldnames or [])}"
                )

            for row in reader:
                source_id = row["term_id"].strip()
                term = row["term"].strip()
                language = row["language"].strip()

                if not source_id or not term or not language:
                    raise ValueError(
                        f"필수 값 누락: {row}"
                    )

                count = int(row["result_count"] or 0)
                state = convert_status(
                    row["status"], count
                )

                v2_id, match_type = resolve_term(
                    term, exact, normalized
                )

                stats[match_type] += 1
                stats[f"STATUS_{state}"] += 1

                if v2_id is None:
                    unmatched.append({
                        "source_term_id": source_id,
                        "term": term,
                        "reason": match_type,
                    })

                records.append((
                    source_id,
                    term,
                    language,
                    int(row["content_df"])
                    if row["content_df"] else None,
                    v2_id,
                    state,
                    count,
                ))

        sql = """
            INSERT INTO dictionary_v2.wikidata_search_status (
                source_term_id,
                source_term,
                source_language,
                content_df,
                term_id,
                status,
                result_count
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (source_term_id)
            DO UPDATE SET
                source_term = EXCLUDED.source_term,
                source_language = EXCLUDED.source_language,
                content_df = EXCLUDED.content_df,
                term_id = EXCLUDED.term_id,
                status = EXCLUDED.status,
                result_count = EXCLUDED.result_count,
                updated_at = NOW()
        """

        with conn.cursor() as cur:
            cur.executemany(sql, records)

    conn.close()

    report_path = ROOT / "07_1_unmatched_terms.csv"

    with report_path.open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "source_term_id", "term", "reason"
            ],
        )
        writer.writeheader()
        writer.writerows(unmatched)

    print("\n=== Wikidata 검색 상태 적재 완료 ===")
    print(f"전체: {len(records):,}")

    for key in (
        "EXACT", "NORMALIZED",
        "AMBIGUOUS", "UNMATCHED",
        "STATUS_FOUND", "STATUS_EMPTY",
        "STATUS_PENDING", "STATUS_FAILED",
    ):
        print(f"{key}: {stats[key]:,}")

    print(f"매칭 실패 보고서: {report_path}")


if __name__ == "__main__":
    main()
