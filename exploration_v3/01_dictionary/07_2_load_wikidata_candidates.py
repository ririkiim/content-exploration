
import argparse
import csv
import os
import re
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
            "DATABASE_URL 또는 PG_DSN이 없습니다."
        )
    return psycopg.connect(dsn)


def load_status_mapping(conn):
    with conn.cursor() as cur:
        cur.execute("""
            SELECT source_term_id, source_term
            FROM dictionary_v2.wikidata_search_status
        """)
        rows = cur.fetchall()

    exact = defaultdict(set)
    normalized = defaultdict(set)

    for source_id, term in rows:
        exact[term].add(source_id)
        normalized[normalize(term)].add(source_id)

    return exact, normalized


def find_source_id(term, exact, normalized):
    ids = exact.get(term, set())

    if len(ids) == 1:
        return next(iter(ids)), "EXACT"

    if len(ids) > 1:
        return None, "AMBIGUOUS"

    ids = normalized.get(normalize(term), set())

    if len(ids) == 1:
        return next(iter(ids)), "NORMALIZED"

    if len(ids) > 1:
        return None, "AMBIGUOUS"

    return None, "UNMATCHED"


def get_match_source(value):
    value = (value or "").lower()

    if value == "label":
        return "LABEL"

    if value == "alias":
        return "ALIAS"

    return "OTHER"


def get_match_method(term, matched_text):
    if not matched_text:
        return None

    if term == matched_text:
        return "RAW"

    if term.casefold() == matched_text.casefold():
        return "CASEFOLD"

    def remove_spaces(text):
        return re.sub(r"\s+", "", normalize(text))

    if remove_spaces(term) == remove_spaces(matched_text):
        return "SPACE"

    return "OTHER"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--csv", required=True, type=Path
    )
    args = parser.parse_args()

    if not args.csv.is_file():
        raise FileNotFoundError(args.csv)

    conn = get_connection()

    stats = Counter()
    records = []
    skipped = []

    with conn:
        exact, normalized = load_status_mapping(conn)

        with args.csv.open(
            encoding="utf-8-sig", newline=""
        ) as f:
            reader = csv.DictReader(f)

            required = {
                "term", "qid", "label", "description",
                "matched_text", "match_type",
                "match_language", "search_language",
                "search_rank", "evidence",
            }
            if not required.issubset(reader.fieldnames or []):
                raise ValueError(
                    f"CSV 컬럼 부족: {required - set(reader.fieldnames or [])}"
                )

            for row in reader:
                term = row["term"].strip()
                qid = row["qid"].strip()

                source_id, match_status = find_source_id(
                    term, exact, normalized
                )

                if source_id is None:
                    stats[match_status] += 1
                    skipped.append({
                        **row,
                        "skip_reason": match_status,
                    })
                    continue

                if not re.fullmatch(r"Q[0-9]+", qid):
                    stats["INVALID_QID"] += 1
                    skipped.append({
                        **row,
                        "skip_reason": "INVALID_QID",
                    })
                    continue

                try:
                    rank = int(row["search_rank"])
                    if rank < 1:
                        raise ValueError()
                except (ValueError, TypeError):
                    stats["INVALID_RANK"] += 1
                    skipped.append({
                        **row,
                        "skip_reason": "INVALID_RANK",
                    })
                    continue

                search_language = (
                    row["search_language"].strip()
                )

                if not search_language:
                    stats["MISSING_LANGUAGE"] += 1
                    skipped.append({
                        **row,
                        "skip_reason": "MISSING_LANGUAGE",
                    })
                    continue

                stats[match_status] += 1

                matched_text = (
                    row["matched_text"] or ""
                ).strip()

                records.append((
                    source_id,
                    term,
                    search_language,
                    "RAW",
                    qid,
                    row["label"] or None,
                    row["description"] or None,
                    matched_text or None,
                    row["match_language"] or None,
                    get_match_source(row["match_type"]),
                    get_match_method(term, matched_text),
                    rank,
                    row["evidence"] or "WIKIDATA_SEARCH",
                ))

        sql = """
            INSERT INTO dictionary_v2.wikidata_search_candidate (
                source_term_id,
                query_text,
                search_language,
                query_variant,
                qid,
                wikidata_label,
                description,
                matched_text,
                match_language,
                match_source,
                match_method,
                search_rank,
                evidence_type
            )
            VALUES (
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s
            )
            ON CONFLICT (
                source_term_id,
                query_text,
                search_language,
                query_variant,
                search_rank,
                qid
            )
            DO UPDATE SET
                wikidata_label = EXCLUDED.wikidata_label,
                description = EXCLUDED.description,
                matched_text = EXCLUDED.matched_text,
                match_language = EXCLUDED.match_language,
                match_source = EXCLUDED.match_source,
                match_method = EXCLUDED.match_method,
                evidence_type = EXCLUDED.evidence_type
        """

        with conn.cursor() as cur:
            cur.executemany(sql, records)

    conn.close()

    report_path = ROOT / "07_2_skipped_candidates.csv"

    if skipped:
        fields = list(skipped[0].keys())
    else:
        fields = ["term", "qid", "skip_reason"]

    with report_path.open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        writer = csv.DictWriter(
            f, fieldnames=fields, extrasaction="ignore"
        )
        writer.writeheader()
        writer.writerows(skipped)

    print("\n=== Wikidata 후보 적재 완료 ===")
    print(f"적재 대상: {len(records):,}")
    print(f"제외된 행: {len(skipped):,}")

    for key in (
        "EXACT", "NORMALIZED", "AMBIGUOUS",
        "UNMATCHED", "INVALID_QID",
        "INVALID_RANK", "MISSING_LANGUAGE",
    ):
        print(f"{key}: {stats[key]:,}")

    print(f"제외 보고서: {report_path}")


if __name__ == "__main__":
    main()
