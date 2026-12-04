
import os
import re
import json
import runpy
import uuid
import hashlib
import argparse
import unicodedata

from pathlib import Path
from datetime import datetime, timezone
from collections import Counter, defaultdict

import psycopg

from psycopg.types.json import Jsonb
from dotenv import load_dotenv


BASE = Path(__file__).resolve().parent
ROOT = BASE.parents[1]
RESULTS = BASE / "results"
RUNS = BASE / "runs"

INPUT = RESULTS / "book_editions_v1_screened.jsonl"

YES24 = RESULTS / "yes24_books_merged.jsonl"
DETAIL = RESULTS / "data4library_book_details.jsonl"
KEYWORDS = RESULTS / "data4library_book_keywords.jsonl"

load_dotenv(ROOT / ".env")

group_module = runpy.run_path(
    str(BASE / "06_group_book_editions.py")
)

screen_module = runpy.run_path(
    str(BASE / "06_1_screen_book_editions.py")
)

representative_rank = group_module["representative_rank"]
contributor_signature = group_module["contributor_signature"]
primary_signature = group_module["primary_signature"]
evidence_key = screen_module["evidence_key"]


# =========================================================
# 1. 공통 함수
# =========================================================

def utc_now():
    return datetime.now(timezone.utc).isoformat()


def digest(value):

    payload = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )

    return hashlib.sha256(
        payload.encode("utf-8")
    ).hexdigest()


def file_hash(path):

    h = hashlib.sha256()

    with path.open("rb") as f:

        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)

    return h.hexdigest()


def atomic_json(path, value):

    temp = path.with_suffix(".tmp")

    with temp.open("w", encoding="utf-8") as f:

        json.dump(
            value,
            f,
            ensure_ascii=False,
            indent=2,
        )

        f.flush()
        os.fsync(f.fileno())

    os.replace(temp, path)


def read_jsonl(path):

    with path.open(encoding="utf-8") as f:

        for line_no, line in enumerate(f, 1):

            if not line.strip():
                continue

            try:
                yield json.loads(line)

            except json.JSONDecodeError as exc:

                raise ValueError(
                    f"{path.name}:{line_no} JSON 오류"
                ) from exc


def normalize_title_db(value):

    # 기존 book_repository 방식
    value = unicodedata.normalize(
        "NFKC", str(value or "")
    ).lower()

    return re.sub(r"[\W_]+", "", value)


def load_raw(path, wanted):

    result = defaultdict(list)

    for row in read_jsonl(path):

        isbn = str(row.get("isbn13") or "")

        if isbn in wanted:
            result[isbn].append(row)

    return result


# =========================================================
# 2. 판본 연결 근거
# =========================================================

def matching_keys(row):

    contributors = row.get(
        "contributors_parsed", []
    )

    primary = primary_signature(contributors)

    if not primary:
        return None, None

    weak_key = digest([
        row["normalized_title"],
        primary,
    ])

    original_reason = row.get(
        "previous_group_reason",
        row.get("group_reason"),
    )

    # 불명확한 저자, 특수 판본, 권수 충돌 제외
    if original_reason != "EXACT_MATCH":
        return weak_key, None

    evidence = evidence_key(row)

    if evidence is None:
        return weak_key, None

    strong_key = digest([
        row["normalized_title"],
        contributor_signature(contributors),
        row["normalized_volume"],
        evidence,
    ])

    return weak_key, strong_key



# 06_2에서 검증한 기여자 파서 재사용
parse_book_authors_v2 = runpy.run_path(
    str(BASE / "06_2_resolve_book_works.py")
)["parse_authors"]


def prepare_metadata(row):

    result = {
        "title": row["title"].strip(),

        "normalized_title": normalize_title_db(
            row["title"]
        ),

        "yes24_product_id": (
            str(row["yes24_product_id"])
            if row.get("yes24_product_id")
            else None
        ),

        "publisher": row.get("publisher"),
        "pub_year": row.get("pub_year"),

        "contributors": row.get(
            "contributors_parsed"
        ),

        "contributor_parse_status": row.get(
            "contributor_parse_status"
        ),

        "authors_raw": row.get("authors_raw"),
        "volume": row.get("normalized_volume"),
        "description": row.get("description"),

        "table_of_contents": row.get(
            "table_of_contents"
        ),

        "categories": row.get("categories"),
        "kdc_code": row.get("kdc_code"),
        "kdc_name": row.get("kdc_name"),
        "image_url": row.get("image_url"),
        "publication_date": row.get("publication_date"),
        "addition_symbol": row.get("addition_symbol"),
    }

    # 누락값으로 기존 성공 데이터를 덮지 않음
    metadata = {
        key: value
        for key, value in result.items()
        if value not in (None, "", [], {})
    }


    # 개선된 기여자 파싱 적용
    raw_authors = row.get("authors_raw")

    if str(raw_authors or "").strip():

        parsed = parse_book_authors_v2(
            raw_authors
        )

        metadata["contributors"] = (
            parsed["contributors"]
        )

        metadata["contributor_parse_status"] = (
            parsed["parse_status"]
        )

        metadata["contributors_unresolved"] = (
            parsed["unresolved"]
        )

        metadata["author_matching_ready"] = (
            parsed["matching_ready"]
        )

    else:
        # 신규 입력에 저자 정보가 없다면
        # 기존의 성공 데이터를 덮어쓰지 않는다.

        for key in (
            "contributors",
            "contributor_parse_status",
            "contributors_unresolved",
            "author_matching_ready",
        ):
            metadata.pop(key, None)

    return metadata


def prepare_keywords(row):

    result = []

    for item in row.get("keywords") or []:

        word = str(
            item.get("word") or ""
        ).strip()

        if not word:
            continue

        weight = item.get("weight")

        try:
            weight = int(weight)
        except (ValueError, TypeError):
            weight = None

        result.append({
            "word": word,
            "weight": weight,
        })

    return result


# =========================================================
# 3. 로컬 운영 관리 스키마
# =========================================================

INIT_SQL = """
CREATE SCHEMA IF NOT EXISTS book_ingestion;

CREATE TABLE IF NOT EXISTS book_ingestion.edition_state (
    isbn13 varchar(13) PRIMARY KEY,

    book_edition_id bigint NOT NULL UNIQUE
        REFERENCES public.book_edition(book_edition_id)
        ON DELETE CASCADE,

    weak_key text,
    strong_key text,

    metadata jsonb NOT NULL,
    metadata_hash text NOT NULL,

    last_run_id text NOT NULL,

    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_book_ingestion_weak
    ON book_ingestion.edition_state(weak_key);

CREATE INDEX IF NOT EXISTS idx_book_ingestion_strong
    ON book_ingestion.edition_state(strong_key);

CREATE TABLE IF NOT EXISTS book_ingestion.change_event (
    run_id text NOT NULL,
    batch_no integer NOT NULL,
    content_id bigint NOT NULL,
    change_types text[] NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),

    PRIMARY KEY(run_id, batch_no, content_id)
);

CREATE OR REPLACE VIEW
    book_ingestion.v_possible_same_work AS

SELECT
    s.weak_key,
    count(DISTINCT e.content_id) AS work_count,
    array_agg(DISTINCT e.content_id) AS content_ids
FROM book_ingestion.edition_state s
JOIN public.book_edition e
    ON e.book_edition_id = s.book_edition_id
WHERE s.weak_key IS NOT NULL
GROUP BY s.weak_key
HAVING count(DISTINCT e.content_id) > 1;
"""


# =========================================================
# 4. COPY용 임시 테이블
# =========================================================

STAGE_SQL = """
CREATE TEMP TABLE stage_book (
    isbn13 varchar(13) PRIMARY KEY,
    weak_key text,
    strong_key text,
    metadata jsonb NOT NULL,
    keywords jsonb NOT NULL,
    raw_yes24 jsonb,
    raw_detail jsonb NOT NULL,
    raw_keywords jsonb NOT NULL,
    representative_rank integer NOT NULL
) ON COMMIT DROP;
"""


def copy_batch(
    conn,
    rows,
    raw_yes24,
    raw_detail,
    raw_keywords,
):

    conn.execute(STAGE_SQL)

    with conn.cursor() as cur:

        with cur.copy("""
            COPY stage_book (
                isbn13,
                weak_key,
                strong_key,
                metadata,
                keywords,
                raw_yes24,
                raw_detail,
                raw_keywords,
                representative_rank
            ) FROM STDIN
        """) as copy:

            ordered = sorted(
                rows,
                key=representative_rank,
            )

            for rank, row in enumerate(ordered):

                isbn = row["isbn13"]

                weak, strong = matching_keys(row)

                yes_rows = raw_yes24.get(isbn, [])

                yes_payload = (
                    Jsonb(yes_rows[-1])
                    if yes_rows else None
                )

                copy.write_row((
                    isbn,
                    weak,
                    strong,
                    Jsonb(prepare_metadata(row)),
                    Jsonb(prepare_keywords(row)),
                    yes_payload,
                    Jsonb(raw_detail.get(isbn, [])),
                    Jsonb(raw_keywords.get(isbn, [])),
                    rank,
                ))


# =========================================================
# 5. 기존 ISBN 및 기존 작품 확인
# =========================================================

PLAN_SQL = """
CREATE TEMP TABLE work_book
ON COMMIT DROP AS

SELECT
    s.*,

    e.book_edition_id AS old_edition_id,
    e.content_id AS old_content_id,

    st.metadata AS old_metadata,

    coalesce(st.metadata, '{}'::jsonb)
        || s.metadata AS effective_metadata,

    coalesce(
        e.content_id,
        CASE
            WHEN m.work_count = 1
            THEN m.content_id
        END
    ) AS target_id,

    CASE
        WHEN s.strong_key IS NOT NULL
             AND coalesce(m.work_count, 0) = 0
        THEN 'strong:' || s.strong_key
        ELSE 'isbn:' || s.isbn13
    END AS new_key

FROM stage_book s

LEFT JOIN public.book_edition e
    ON e.isbn13 = s.isbn13

LEFT JOIN book_ingestion.edition_state st
    ON st.isbn13 = s.isbn13

LEFT JOIN LATERAL (

    SELECT
        count(DISTINCT be.content_id) AS work_count,
        min(be.content_id) AS content_id

    FROM book_ingestion.edition_state es

    JOIN public.book_edition be
        ON be.book_edition_id = es.book_edition_id

    WHERE es.strong_key = s.strong_key

      AND NOT EXISTS (
          SELECT 1
          FROM stage_book incoming
          WHERE incoming.isbn13 = es.isbn13
            AND incoming.strong_key
                IS DISTINCT FROM es.strong_key
      )

) m ON true;


CREATE TEMP TABLE new_book_groups
ON COMMIT DROP AS

SELECT
    new_key,

    nextval(
        pg_get_serial_sequence(
            'public.content',
            'content_id'
        )::regclass
    ) AS content_id

FROM (
    SELECT DISTINCT new_key
    FROM work_book
    WHERE target_id IS NULL
) pending;


UPDATE work_book w
SET target_id = g.content_id
FROM new_book_groups g
WHERE w.target_id IS NULL
  AND w.new_key = g.new_key;


CREATE TEMP TABLE changed_book (
    content_id bigint NOT NULL,
    change_type text NOT NULL
) ON COMMIT DROP;
"""


# =========================================================
# 6. 콘텐츠 및 판본 적재
# =========================================================

CONTENT_SQL = """
INSERT INTO public.content (
    content_id,
    content_type,
    title,
    original_title,
    release_year,
    normalized_title
)

SELECT DISTINCT ON (w.target_id)

    w.target_id,
    'book',
    w.effective_metadata->>'title',
    w.effective_metadata->>'title',
    (w.effective_metadata->>'pub_year')::integer,
    w.effective_metadata->>'normalized_title'

FROM work_book w

JOIN new_book_groups g
    ON g.content_id = w.target_id

ORDER BY
    w.target_id,
    w.representative_rank;


INSERT INTO public.book_edition (
    content_id,
    isbn13,
    yes24_product_id,
    publisher,
    pub_year,
    contributors,
    is_representative,
    description,
    description_source
)

SELECT
    w.target_id,
    w.isbn13,
    w.effective_metadata->>'yes24_product_id',
    w.effective_metadata->>'publisher',
    (w.effective_metadata->>'pub_year')::integer,

    coalesce(
        w.effective_metadata->'contributors',
        '[]'::jsonb
    ),

    (
        row_number() OVER (
            PARTITION BY w.target_id
            ORDER BY w.representative_rank
        ) = 1

        AND NOT EXISTS (
            SELECT 1
            FROM public.book_edition existing
            WHERE existing.content_id = w.target_id
              AND existing.is_representative
        )
    ),

    w.effective_metadata->>'description',

    CASE
        WHEN w.effective_metadata->>'description'
             IS NOT NULL
        THEN 'data4library'
    END

FROM work_book w

WHERE w.old_edition_id IS NULL;


UPDATE public.book_edition e

SET
    yes24_product_id = coalesce(
        w.effective_metadata->>'yes24_product_id',
        e.yes24_product_id
    ),

    publisher = coalesce(
        w.effective_metadata->>'publisher',
        e.publisher
    ),

    pub_year = coalesce(
        (w.effective_metadata->>'pub_year')::integer,
        e.pub_year
    ),

    contributors = coalesce(
        w.effective_metadata->'contributors',
        e.contributors
    ),

    description = coalesce(
        w.effective_metadata->>'description',
        e.description
    ),

    description_source = CASE

        WHEN w.effective_metadata->>'description'
             IS NOT NULL

        THEN 'data4library'

        ELSE e.description_source

    END,

    updated_at = now()

FROM work_book w

WHERE e.book_edition_id = w.old_edition_id

  AND w.old_metadata
      IS DISTINCT FROM w.effective_metadata;


UPDATE public.content c

SET
    title = w.effective_metadata->>'title',

    original_title = w.effective_metadata->>'title',

    normalized_title =
        w.effective_metadata->>'normalized_title',

    release_year = coalesce(
        (w.effective_metadata->>'pub_year')::integer,
        c.release_year
    ),

    updated_at = now()

FROM work_book w

JOIN public.book_edition e
    ON e.isbn13 = w.isbn13
   AND e.is_representative

WHERE c.content_id = e.content_id
  AND c.content_type = 'book'

  AND (
      c.title,
      c.original_title,
      c.normalized_title,
      c.release_year
  )

  IS DISTINCT FROM (

      w.effective_metadata->>'title',
      w.effective_metadata->>'title',
      w.effective_metadata->>'normalized_title',

      coalesce(
          (w.effective_metadata->>'pub_year')::integer,
          c.release_year
      )
  );


INSERT INTO public.content_source_map (
    content_id,
    source_name,
    source_id,
    match_method,
    match_confidence
)

SELECT
    target_id,
    'data4library_book',
    isbn13,
    'source_import',
    1.000

FROM work_book

ON CONFLICT (
    source_name,
    source_id
) DO NOTHING;


INSERT INTO changed_book

SELECT DISTINCT
    target_id,
    'CATALOGUE'

FROM work_book

WHERE old_edition_id IS NULL

   OR old_metadata
       IS DISTINCT FROM effective_metadata;
"""


# =========================================================
# 7. 수집 원본 저장
# =========================================================

RAW_SQL = """
INSERT INTO public.raw_yes24_book (
    yes24_product_id,
    raw_payload
)

SELECT DISTINCT
    raw_yes24->>'yes24_product_id',
    raw_yes24

FROM work_book w

WHERE raw_yes24 IS NOT NULL

AND NOT EXISTS (

    SELECT 1

    FROM public.raw_yes24_book old

    WHERE old.yes24_product_id
        IS NOT DISTINCT FROM
        w.raw_yes24->>'yes24_product_id'

      AND old.raw_payload = w.raw_yes24
);


WITH incoming AS (

    SELECT DISTINCT
        w.isbn13,
        'srchDtlList' AS endpoint,
        item.payload

    FROM work_book w

    CROSS JOIN LATERAL
        jsonb_array_elements(w.raw_detail)
        AS item(payload)

    UNION

    SELECT DISTINCT
        w.isbn13,
        'keywordList' AS endpoint,
        item.payload

    FROM work_book w

    CROSS JOIN LATERAL
        jsonb_array_elements(w.raw_keywords)
        AS item(payload)
)

INSERT INTO public.raw_data4library_book (
    isbn13,
    api_endpoint,
    raw_payload,
    fetched_at
)

SELECT
    i.isbn13,
    i.endpoint,
    i.payload,

    coalesce(
        nullif(
            i.payload->>'collected_at', ''
        )::timestamptz,
        now()
    )

FROM incoming i

WHERE NOT EXISTS (

    SELECT 1

    FROM public.raw_data4library_book old

    WHERE old.isbn13 = i.isbn13

      AND old.api_endpoint = i.endpoint

      AND old.raw_payload = i.payload
);
"""


# =========================================================
# 8. 키워드 증분 적재
# =========================================================

KEYWORD_SQL = """
WITH normalized AS (

    SELECT
        w.target_id AS content_id,
        w.isbn13,
        item->>'word' AS keyword_name,

        public.normalize_keyword(
            item->>'word'
        ) AS keyword_normalized,

        (item->>'weight')::integer AS weight

    FROM work_book w

    CROSS JOIN LATERAL
        jsonb_array_elements(w.keywords) item

),

per_edition AS (

    SELECT
        content_id,
        isbn13,
        keyword_normalized,
        min(keyword_name) AS keyword_name,
        max(weight) AS weight

    FROM normalized

    WHERE keyword_normalized IS NOT NULL
      AND keyword_normalized <> ''

    GROUP BY
        content_id,
        isbn13,
        keyword_normalized

),

incoming AS (

    SELECT
        content_id,
        keyword_normalized,
        min(keyword_name) AS keyword_name,

        jsonb_build_object(

            'by_isbn',

            jsonb_object_agg(
                isbn13,
                jsonb_build_object(
                    'weight',
                    weight
                )
            )

        ) AS source_location

    FROM per_edition

    GROUP BY
        content_id,
        keyword_normalized

),

changed AS (

    INSERT INTO public.content_keyword AS ck (
        content_id,
        source_name,
        source_keyword_id,
        keyword_name,
        keyword_normalized,
        source_location
    )

    SELECT
        content_id,
        'data4library',
        NULL,
        keyword_name,
        keyword_normalized,
        source_location

    FROM incoming

    ON CONFLICT (
        content_id,
        source_name,
        (coalesce(source_keyword_id, ''::text)),
        keyword_normalized
    )

    DO UPDATE SET

        source_location =

            coalesce(
                ck.source_location,
                '{}'::jsonb
            )

            || jsonb_build_object(

                'by_isbn',

                coalesce(
                    ck.source_location->'by_isbn',
                    '{}'::jsonb
                )

                || (excluded.source_location->'by_isbn')
            )

    WHERE

        coalesce(
            ck.source_location->'by_isbn',
            '{}'::jsonb
        )

        IS DISTINCT FROM (

            coalesce(
                ck.source_location->'by_isbn',
                '{}'::jsonb
            )

            || (excluded.source_location->'by_isbn')
        )

    RETURNING content_id
)

INSERT INTO changed_book

SELECT DISTINCT
    content_id,
    'KEYWORD'

FROM changed;
"""


# =========================================================
# 9. 적재 상태 및 실행 기록
# =========================================================

STATE_SQL = """
INSERT INTO book_ingestion.edition_state AS state (
    isbn13,
    book_edition_id,
    weak_key,
    strong_key,
    metadata,
    metadata_hash,
    last_run_id
)

SELECT
    w.isbn13,
    e.book_edition_id,
    w.weak_key,
    w.strong_key,
    w.effective_metadata,

    encode(
        sha256(
            convert_to(
                w.effective_metadata::text,
                'UTF8'
            )
        ),
        'hex'
    ),

    %s

FROM work_book w

JOIN public.book_edition e
    ON e.isbn13 = w.isbn13

ON CONFLICT (isbn13)

DO UPDATE SET

    weak_key = excluded.weak_key,
    strong_key = excluded.strong_key,

    metadata = excluded.metadata,
    metadata_hash = excluded.metadata_hash,

    last_run_id = excluded.last_run_id,
    updated_at = now()

WHERE (

    state.metadata_hash,
    state.weak_key,
    state.strong_key

) IS DISTINCT FROM (

    excluded.metadata_hash,
    excluded.weak_key,
    excluded.strong_key
);
"""


EVENT_SQL = """
INSERT INTO book_ingestion.change_event (
    run_id,
    batch_no,
    content_id,
    change_types
)

SELECT
    %s,
    %s,
    content_id,
    array_agg(
        DISTINCT change_type
        ORDER BY change_type
    )

FROM changed_book

GROUP BY content_id;
"""


# =========================================================
# 10. 배치 정합성 검사
# =========================================================

def validate_batch(conn):

    bad = conn.execute("""
        SELECT count(*)

        FROM work_book w

        LEFT JOIN public.book_edition e
            ON e.isbn13 = w.isbn13

        LEFT JOIN public.content c
            ON c.content_id = e.content_id

        LEFT JOIN public.content_source_map m
            ON m.source_name = 'data4library_book'
           AND m.source_id = w.isbn13

        WHERE e.book_edition_id IS NULL

           OR c.content_type IS DISTINCT FROM 'book'

           OR e.content_id IS DISTINCT FROM w.target_id

           OR m.content_id IS DISTINCT FROM w.target_id

           OR (
               w.old_content_id IS NOT NULL
               AND w.old_content_id
                   IS DISTINCT FROM e.content_id
           )
    """).fetchone()[0]

    if bad:
        raise RuntimeError(
            f"ISBN 또는 content_id 정합성 오류: {bad}"
        )

    bad_representatives = conn.execute("""
        SELECT count(*)

        FROM (
            SELECT DISTINCT target_id
            FROM work_book
        ) w

        WHERE (

            SELECT count(*)

            FROM public.book_edition e

            WHERE e.content_id = w.target_id
              AND e.is_representative

        ) <> 1
    """).fetchone()[0]

    if bad_representatives:

        raise RuntimeError(
            "대표 판본 정합성 오류: "
            f"{bad_representatives}"
        )


# =========================================================
# 11. 배치 실행
# =========================================================

def apply_batch(
    conn,
    rows,
    raw_yes24,
    raw_detail,
    raw_keywords,
    run_id,
    batch_no,
):

    with conn.transaction():

        copy_batch(
            conn,
            rows,
            raw_yes24,
            raw_detail,
            raw_keywords,
        )

        conn.execute(PLAN_SQL)
        conn.execute(CONTENT_SQL)
        conn.execute(RAW_SQL)
        conn.execute(KEYWORD_SQL)

        conn.execute(
            STATE_SQL,
            (run_id,),
        )

        validate_batch(conn)

        conn.execute(
            EVENT_SQL,
            (run_id, batch_no),
        )

        counts = conn.execute("""
            SELECT

                count(*) AS input_editions,

                count(*) FILTER (
                    WHERE old_edition_id IS NULL
                ) AS new_editions,

                count(*) FILTER (
                    WHERE old_edition_id IS NOT NULL
                ) AS existing_editions,

                (
                    SELECT count(*)
                    FROM new_book_groups
                ) AS new_works,

                (
                    SELECT count(DISTINCT content_id)
                    FROM changed_book
                ) AS changed_works

            FROM work_book
        """).fetchone()

        changed = conn.execute("""
            SELECT
                content_id,
                array_agg(
                    DISTINCT change_type
                    ORDER BY change_type
                )
            FROM changed_book
            GROUP BY content_id
            ORDER BY content_id
        """).fetchall()

        stats = dict(zip(
            [
                "input_editions",
                "new_editions",
                "existing_editions",
                "new_works",
                "changed_works",
            ],
            counts,
        ))

        stats["attached_editions"] = (
            stats["new_editions"]
            - stats["new_works"]
        )

    # 트랜잭션 커밋 성공 후 반환
    return stats, changed


# =========================================================
# 12. Dry-run
# =========================================================

def dry_run(conn, rows):

    isbns = [row["isbn13"] for row in rows]

    existing = conn.execute("""
        SELECT count(*)

        FROM public.book_edition

        WHERE isbn13 = ANY(%s)
    """, (isbns,)).fetchone()[0]

    print("\n=== DRY RUN ===")
    print(f"입력 ISBN: {len(rows):,}")
    print(f"기존 ISBN: {existing:,}")
    print(f"신규 ISBN: {len(rows) - existing:,}")

    print(
        "내용 근거가 있는 판본:",
        sum(
            matching_keys(row)[1] is not None
            for row in rows
        ),
    )

    print("DB 변경 없음")
    print("실제 적재: --commit")


# =========================================================
# 13. MAIN
# =========================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--commit",
        action="store_true",
    )

    parser.add_argument(
        "--limit",
        type=int,
        default=0,
    )

    parser.add_argument(
        "--batch-size",
        type=int,
        default=5000,
    )

    args = parser.parse_args()

    if args.limit < 0 or args.batch_size <= 0:
        parser.error("limit 또는 batch-size 오류")

    database_url = os.getenv("DATABASE_URL")

    if not database_url:
        raise RuntimeError("DATABASE_URL 없음")

    paths = [INPUT, YES24, DETAIL, KEYWORDS]

    for path in paths:

        if not path.is_file():
            raise FileNotFoundError(path)

    # 수집 파일이 읽는 도중 변경되는지 확인
    signatures = {
        path: (
            path.stat().st_size,
            path.stat().st_mtime_ns,
        )
        for path in paths
    }

    hashes = {
        path.name: file_hash(path)
        for path in paths
    }

    rows = []
    seen = set()

    for row in read_jsonl(INPUT):

        isbn = row["isbn13"]

        if not re.fullmatch(r"\d{13}", isbn):
            raise ValueError(f"잘못된 ISBN: {isbn}")

        if isbn in seen:
            raise ValueError(f"중복 ISBN: {isbn}")

        seen.add(isbn)

        if not str(row.get("title") or "").strip():
            continue

        rows.append(row)

        if args.limit and len(rows) >= args.limit:
            break

    if not rows:
        raise RuntimeError("적재할 도서 없음")

    wanted = {
        row["isbn13"]
        for row in rows
    }

    # 원본은 성공/실패 기록을 함께 읽음
    raw_yes24 = load_raw(YES24, wanted)
    raw_detail = load_raw(DETAIL, wanted)
    raw_keywords = load_raw(KEYWORDS, wanted)

    for path in paths:

        current = (
            path.stat().st_size,
            path.stat().st_mtime_ns,
        )

        if current != signatures[path]:

            raise RuntimeError(
                f"입력 파일 변경 감지: {path.name}\n"
                "수집 완료 후 다시 실행하세요."
            )

    run_id = (
        datetime.now(timezone.utc)
        .strftime("%Y%m%dT%H%M%SZ")
        + "_"
        + uuid.uuid4().hex[:8]
    )

    run_dir = RUNS / run_id

    run_dir.mkdir(
        parents=True,
        exist_ok=False,
    )

    manifest = {
        "run_id": run_id,
        "started_at": utc_now(),

        "mode": (
            "COMMIT" if args.commit else "DRY_RUN"
        ),

        "input_editions": len(rows),
        "input_hashes": hashes,

        "loader_hash": file_hash(
            Path(__file__)
        ),

        "group_code_hash": file_hash(
            BASE / "06_group_book_editions.py"
        ),

        "screen_code_hash": file_hash(
            BASE / "06_1_screen_book_editions.py"
        ),

        "batch_size": args.batch_size,
        "limit": args.limit,
        "status": "RUNNING",
    }

    atomic_json(
        run_dir / "manifest.json",
        manifest,
    )

    totals = Counter()

    try:

        with psycopg.connect(
            database_url,
            autocommit=True,
        ) as conn:

            database = conn.execute(
                "SELECT current_database()"
            ).fetchone()[0]

            if database != "content_exploration":

                raise RuntimeError(
                    f"잘못된 대상 DB: {database}"
                )

            if not args.commit:

                dry_run(conn, rows)

                manifest["status"] = "DRY_RUN_DONE"

                return

            locked = conn.execute("""
                SELECT pg_try_advisory_lock(
                    hashtext('book_ingestion.v1')::bigint
                )
            """).fetchone()[0]

            if not locked:

                raise RuntimeError(
                    "다른 도서 적재기가 실행 중입니다."
                )

            with conn.transaction():
                conn.execute(INIT_SQL)

            with (
                run_dir / "changed_content_ids.jsonl"
            ).open("w", encoding="utf-8") as output:

                for start in range(
                    0,
                    len(rows),
                    args.batch_size,
                ):

                    batch_no = (
                        start // args.batch_size + 1
                    )

                    batch = rows[
                        start:start + args.batch_size
                    ]

                    stats, changed = apply_batch(
                        conn,
                        batch,
                        raw_yes24,
                        raw_detail,
                        raw_keywords,
                        run_id,
                        batch_no,
                    )

                    totals.update(stats)

                    for content_id, types in changed:

                        output.write(
                            json.dumps(
                                {
                                    "content_id": content_id,
                                    "batch_no": batch_no,
                                    "change_types": types,
                                },
                                ensure_ascii=False,
                            ) + "\n"
                        )

                    output.flush()
                    os.fsync(output.fileno())

                    atomic_json(
                        run_dir / "summary.json",
                        dict(totals),
                    )

                    print(
                        f"[BATCH {batch_no}] "
                        f"{start + len(batch):,}/{len(rows):,}"
                    )

                    print(stats)

            manifest["status"] = "SUCCESS"

    except Exception as exc:

        manifest["status"] = "FAILED"

        manifest["error_type"] = type(exc).__name__
        manifest["error_message"] = str(exc)

        raise

    finally:

        manifest["finished_at"] = utc_now()

        atomic_json(
            run_dir / "manifest.json",
            manifest,
        )

        atomic_json(
            run_dir / "summary.json",
            dict(totals),
        )

        print("\n=== 실행 결과 ===")
        print(dict(totals))
        print("실행 기록:", run_dir)


if __name__ == "__main__":
    main()
