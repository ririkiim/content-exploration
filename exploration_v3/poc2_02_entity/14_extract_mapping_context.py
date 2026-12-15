
import argparse
import csv
import hashlib
import html
import json
import os
import re
from collections import defaultdict
from pathlib import Path

import psycopg
from dotenv import load_dotenv


load_dotenv()

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / "exploration_v3/staging/entity"

INPUT = BASE / "23_mapping_review.csv"
OUTPUT = BASE / "27_mapping_context.csv"

FIELDS = [
    "staging_id",
    "qid",
    "normalized_term",
    "content_df",
    "sample_count",
    "sampling_method",
    "sampling_seed",
    "content_id",
    "content_type",
    "title",
    "source_name",
    "keyword_name",
    "source_location",
    "description",
    "keyword_mention_count",
    "mention_snippets",
]


SQL = """
WITH matched AS (
    SELECT
        ck.content_id,
        STRING_AGG(
            DISTINCT ck.source_name::text, '|'
        ) AS source_name,
        STRING_AGG(
            DISTINCT ck.keyword_name::text, '|'
        ) AS keyword_name,
        STRING_AGG(
            DISTINCT ck.source_location::text, '|'
        ) AS source_location
    FROM public.content_keyword ck
    WHERE ck.keyword_normalized = %(term)s
    GROUP BY ck.content_id
)
SELECT
    m.content_id,
    c.content_type,
    c.title,
    m.source_name,
    m.keyword_name,
    m.source_location,
    COALESCE(
        NULLIF(md.overview, ''),
        NULLIF(td.overview, ''),
        be.description
    ) AS description
FROM matched m
JOIN public.content c
    ON c.content_id = m.content_id
LEFT JOIN public.movie_detail md
    ON md.content_id = c.content_id
LEFT JOIN public.tv_detail td
    ON td.content_id = c.content_id
LEFT JOIN LATERAL (
    SELECT NULLIF(description, '') AS description
    FROM public.book_edition
    WHERE content_id = c.content_id
    ORDER BY
        is_representative DESC NULLS LAST,
        book_edition_id
    LIMIT 1
) be ON TRUE
ORDER BY m.content_id
"""


def read_csv(path):
    with path.open(
        encoding="utf-8-sig",
        newline=""
    ) as f:
        return list(csv.DictReader(f))


def stable_rank(seed, term, content_id):
    raw = f"{seed}:{term}:{content_id}"

    return hashlib.sha256(
        raw.encode("utf-8")
    ).hexdigest()


def clean_description(description):
    if not description:
        return ""

    text = html.unescape(description)
    text = re.sub(r"\s+", " ", text)

    return text.strip()


def extract_mentions(
    term,
    description,
    window=80,
    max_snippets=3
):
    """
    키워드 부분 문자열 등장 횟수와 주변 문맥 추출.

    주의:
    '병'은 '와인병', '병원'에도 등장한 것으로 계산됨.
    의미 일치 여부는 판단하지 않음.
    """

    if not term or not description:
        return 0, "[]"

    matches = list(
        re.finditer(
            re.escape(term),
            description,
            flags=re.IGNORECASE
        )
    )

    snippets = []

    for match in matches[:max_snippets]:
        start = max(0, match.start() - window)
        end = min(
            len(description),
            match.end() + window
        )

        snippets.append(description[start:end])

    return (
        len(matches),
        json.dumps(
            snippets,
            ensure_ascii=False
        )
    )


def sample_works(
    works,
    term,
    seed,
    max_samples
):
    """
    df <= 20: 전체 추출
    df > 20: 출처 조합 + 콘텐츠 유형별 균형 표본

    동일한 seed와 동일한 DB 상태에서
    동일한 결과가 나오도록 구성.
    """

    if len(works) <= 20:
        return works, "ALL"

    groups = defaultdict(list)

    for work in works:
        content_type = work[1]
        source_name = work[3]

        key = (
            content_type or "",
            source_name or ""
        )

        groups[key].append(work)

    for group in groups.values():
        group.sort(
            key=lambda w: stable_rank(
                seed,
                term,
                w[0]
            )
        )

    selected = []
    positions = {
        key: 0 for key in groups
    }

    target = min(
        max_samples,
        len(works)
    )

    while len(selected) < target:
        progressed = False

        for key in sorted(groups):
            pos = positions[key]

            if pos >= len(groups[key]):
                continue

            selected.append(
                groups[key][pos]
            )

            positions[key] += 1
            progressed = True

            if len(selected) >= target:
                break

        if not progressed:
            break

    return selected, "STRATIFIED"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--candidates",
        type=Path,
        default=INPUT,
        help="매핑 후보 CSV 경로"
    )

    parser.add_argument(
        "--terms",
        nargs="+",
        help="검증할 정규화 키워드"
    )

    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="후보 수 제한. 0이면 전체"
    )

    parser.add_argument(
        "--max-samples",
        type=int,
        default=20,
        help="df > 20일 때 최대 표본 수"
    )

    parser.add_argument(
        "--seed",
        type=int,
        default=42
    )

    parser.add_argument(
        "--output",
        type=Path,
        default=OUTPUT
    )

    args = parser.parse_args()

    if args.limit < 0:
        parser.error(
            "--limit은 0 이상이어야 합니다."
        )

    if args.max_samples < 1:
        parser.error(
            "--max-samples는 1 이상이어야 합니다."
        )

    candidates = read_csv(args.candidates) 

    if args.terms:
        terms = set(args.terms)

        candidates = [
            row
            for row in candidates
            if row.get("normalized_term") in terms
        ]

    if args.limit:
        candidates = candidates[:args.limit]

    if not candidates:
        print("처리할 후보가 없습니다.")
        return

    term_cache = {}
    output_rows = []

    # DB 읽기 전용
    with psycopg.connect(
        os.environ["DATABASE_URL"]
    ) as conn:

        with conn.transaction():
            conn.execute(
                "SET TRANSACTION READ ONLY"
            )

            unique_terms = dict.fromkeys(
                row["normalized_term"]
                for row in candidates
            )

            for term in unique_terms:

                with conn.cursor() as cur:
                    cur.execute(
                        SQL,
                        {"term": term}
                    )

                    works = cur.fetchall()

                sampled, method = sample_works(
                    works=works,
                    term=term,
                    seed=args.seed,
                    max_samples=args.max_samples
                )

                term_cache[term] = {
                    "content_df": len(works),
                    "sampled": sampled,
                    "method": method
                }

    for candidate in candidates:
        term = candidate["normalized_term"]

        result = term_cache[term]

        content_df = result["content_df"]
        sampled = result["sampled"]
        method = result["method"]

        for work in sampled or [None]:

            if work is None:
                content_id = ""
                content_type = ""
                title = ""
                source_name = ""
                keyword_name = ""
                source_location = ""
                description = ""

            else:
                (
                    content_id,
                    content_type,
                    title,
                    source_name,
                    keyword_name,
                    source_location,
                    description
                ) = work

            description = clean_description(
                description
            )

            mention_count, snippets = extract_mentions(
                term=term,
                description=description
            )

            output_rows.append({
                "staging_id": candidate["staging_id"],
                "qid": candidate["qid"],
                "normalized_term": term,
                "content_df": content_df,
                "sample_count": len(sampled),
                "sampling_method": method,
                "sampling_seed": args.seed,
                "content_id": content_id,
                "content_type": content_type,
                "title": title,
                "source_name": source_name,
                "keyword_name": keyword_name,
                "source_location": source_location,
                "description": description[:1500],
                "keyword_mention_count": mention_count,
                "mention_snippets": snippets,
            })

    args.output.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    with args.output.open(
        "w",
        encoding="utf-8-sig",
        newline=""
    ) as f:

        writer = csv.DictWriter(
            f,
            fieldnames=FIELDS
        )

        writer.writeheader()
        writer.writerows(output_rows)

    print(
        f"후보: {len(candidates)}개"
    )
    print(
        f"문맥: {len(output_rows)}행"
    )
    print(
        f"저장: {args.output}"
    )


if __name__ == "__main__":
    main()
