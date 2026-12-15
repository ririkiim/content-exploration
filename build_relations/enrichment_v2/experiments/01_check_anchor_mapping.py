"""V3 파일럿 Anchor의 기존 사전 매핑 가능성 검사.

검사 범위:
    1. term.normalized_term 정확 일치
    2. concept.concept_label 정확 일치
    3. 공백 및 대소문자 정규화 비교

DB 읽기 전용.
LLM 및 임베딩 API 호출 없음.
"""

import argparse
import json
import os
import re
import unicodedata

from collections import Counter
from pathlib import Path

import psycopg

from psycopg.rows import dict_row
from dotenv import load_dotenv


load_dotenv()


PILOT_DIR = Path(
    "data/enrichment/enrichment_v2/pilots"
)

OUTPUT_DIR = Path(
    "data/enrichment/enrichment_v2/experiments"
    "/anchor_mapping"
)


# ==================================================
# 01. 비교용 정규화
# ==================================================

def normalize(value):

    value = unicodedata.normalize(
        "NFKC", value
    )

    return re.sub(
        r"\s+", "", value
    ).casefold()


# ==================================================
# 02. 기존 파일럿 결과 로드
# ==================================================

def load_pilot(content_id):

    folder = (
        PILOT_DIR
        / str(content_id)
        / "v3"
    )

    results = []

    for path in folder.glob("*/result.json"):

        data = json.loads(
            path.read_text(encoding="utf-8")
        )

        if data.get("status") == "SUCCESS":
            results.append(data)

    if not results:
        raise ValueError(
            f"성공한 V3 파일럿 없음: {content_id}"
        )

    return max(
        results,
        key=lambda row: row["started_at"],
    )


# ==================================================
# 03. 기존 사전 조회
# ==================================================

def load_dictionary():

    database_url = os.environ.get(
        "DATABASE_URL"
    )

    if not database_url:
        raise ValueError("DATABASE_URL 없음")

    with psycopg.connect(
        database_url,
        row_factory=dict_row,
    ) as conn:

        conn.read_only = True

        with conn.cursor() as cur:

            cur.execute("""
                SELECT
                    t.term_id,
                    t.normalized_term,

                    tc.concept_id,
                    tc.mapping_method,
                    tc.mapping_status,

                    c.concept_label,
                    c.concept_status

                FROM dictionary_v2.term t

                LEFT JOIN dictionary_v2.term_concept tc
                    ON tc.term_id = t.term_id

                LEFT JOIN dictionary_v2.concept c
                    ON c.concept_id = tc.concept_id
            """)

            terms = [
                dict(row)
                for row in cur.fetchall()
            ]

            cur.execute("""
                SELECT
                    concept_id,
                    concept_label,
                    concept_type,
                    concept_status
                FROM dictionary_v2.concept
            """)

            concepts = [
                dict(row)
                for row in cur.fetchall()
            ]

    return terms, concepts


# ==================================================
# 04. 검색용 인덱스 구성
# ==================================================

def build_lookup(rows, field):

    exact = {}
    normalized = {}

    for row in rows:

        value = row.get(field)

        if not value:
            continue

        exact.setdefault(
            value, []
        ).append(row)

        key = normalize(value)

        if key:

            normalized.setdefault(
                key, []
            ).append(row)

    return exact, normalized


# ==================================================
# 05. 개별 표현 검사
# ==================================================

def check_mapping(
    value,
    term_lookup,
    concept_lookup,
):

    term_exact, term_normalized = term_lookup

    concept_exact, concept_normalized = (
        concept_lookup
    )

    term_hits = term_exact.get(
        value, []
    )

    concept_hits = concept_exact.get(
        value, []
    )

    key = normalize(value)

    normalized_term_hits = (
        term_normalized.get(key, [])
    )

    normalized_concept_hits = (
        concept_normalized.get(key, [])
    )

    if term_hits or concept_hits:

        status = "EXACT"

    elif (
        normalized_term_hits
        or normalized_concept_hits
    ):

        status = "NORMALIZED"

    else:

        status = "UNMATCHED"

    return {
        "text": value,

        "status": status,

        "exact_term_matches": term_hits,

        "exact_concept_matches": concept_hits,

        "normalized_term_matches": (
            normalized_term_hits
        ),

        "normalized_concept_matches": (
            normalized_concept_hits
        ),
    }


# ==================================================
# 06. 전체 토픽 및 Anchor 검사
# ==================================================

def evaluate(
    pilot,
    term_lookup,
    concept_lookup,
):

    results = []

    for topic in pilot["topics"]:

        if topic["validation_status"] != "PASSED":
            continue

        name = topic["original_name"]

        topic_result = check_mapping(
            name,
            term_lookup,
            concept_lookup,
        )

        anchors = []

        for anchor in topic["anchor_concepts"]:

            result = check_mapping(
                anchor["original_name"],
                term_lookup,
                concept_lookup,
            )

            anchors.append(result)

        results.append({
            "topic_index": topic["topic_index"],
            "topic": name,
            "topic_mapping": topic_result,
            "source_keywords": topic["source_keywords"],
            "anchors": anchors,
        })

    return results


# ==================================================
# 07. 통계
# ==================================================

def summarize(results):

    anchors = [
        anchor
        for topic in results
        for anchor in topic["anchors"]
    ]

    topic_mappings = [
        topic["topic_mapping"]
        for topic in results
    ]

    anchor_counts = Counter(
        row["status"]
        for row in anchors
    )

    topic_counts = Counter(
        row["status"]
        for row in topic_mappings
    )

    total = len(anchors)

    exact_term_count = sum(
        bool(row["exact_term_matches"])
        for row in anchors
    )

    exact_concept_count = sum(
        bool(row["exact_concept_matches"])
        for row in anchors
    )

    normalized_term_count = sum(
        bool(row["normalized_term_matches"])
        for row in anchors
    )

    unique_anchors = {
        normalize(row["text"])
        for row in anchors
    }

    return {
        "total_topics": len(results),

        "total_anchors": total,

        "unique_anchors": len(unique_anchors),

        "anchor_exact_term_count": exact_term_count,

        "anchor_exact_concept_count": (
            exact_concept_count
        ),

        "anchor_normalized_term_count": (
            normalized_term_count
        ),

        "anchor_exact_count": (
            anchor_counts["EXACT"]
        ),

        "anchor_normalized_only_count": (
            anchor_counts["NORMALIZED"]
        ),

        "anchor_unmatched_count": (
            anchor_counts["UNMATCHED"]
        ),

        "anchor_exact_rate": (
            round(
                anchor_counts["EXACT"] / total,
                4,
            )
            if total else 0
        ),

        "topic_mapping_counts": dict(
            topic_counts
        ),
    }


# ==================================================
# 08. CLI
# ==================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--content-id",
        type=int,
        required=True,
    )

    args = parser.parse_args()

    pilot = load_pilot(args.content_id)

    terms, concepts = load_dictionary()

    print("사전 term 조회 행:", len(terms))
    print("사전 concept 조회 행:", len(concepts))

    term_lookup = build_lookup(
        terms,
        "normalized_term",
    )

    concept_lookup = build_lookup(
        concepts,
        "concept_label",
    )

    results = evaluate(
        pilot,
        term_lookup,
        concept_lookup,
    )

    summary = summarize(results)

    for topic in results:

        print(f"\n=== {topic['topic']} ===")

        print(
            "토픽 직접 매핑:",
            topic["topic_mapping"]["status"],
        )

        for anchor in topic["anchors"]:

            print(
                f"  [{anchor['status']}] "
                f"{anchor['text']}"
            )

            matches = (
                anchor["exact_term_matches"]
                + anchor["exact_concept_matches"]
                + anchor["normalized_term_matches"]
                + anchor["normalized_concept_matches"]
            )

            seen = set()

            for match in matches:

                key = (
                    match.get("term_id"),
                    match.get("concept_id"),
                )

                if key in seen:
                    continue

                seen.add(key)

                print(
                    "    ->",
                    match.get("concept_label"),
                    match.get("concept_id"),
                    match.get("mapping_status"),
                    match.get("concept_status"),
                )

    print("\n=== 최종 통계 ===")

    for key, value in summary.items():
        print(f"{key}: {value}")

    OUTPUT_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    output_path = (
        OUTPUT_DIR
        / f"{args.content_id}_{pilot['run_id']}.json"
    )

    output_path.write_text(
        json.dumps(
            {
                "content_id": args.content_id,
                "pilot_run_id": pilot["run_id"],
                "summary": summary,
                "results": results,
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )

    print("\n저장 위치:", output_path)
    print("DB 변경 없음")
    print("API 호출 없음")


if __name__ == "__main__":
    main()