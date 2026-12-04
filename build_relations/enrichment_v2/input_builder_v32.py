"""V3.1 입력 생성.

- 작품 원본 term 기준으로 후보 생성
- LLM에는 임시 정수 번호만 전달
- 실제 term_id와 concept_id 대응표 보존
- 기존 원문 검증 함수 재사용
- DB 읽기 전용
"""

import argparse
import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from . import input_builder as base

import unicodedata

from .prompt_v32 import INPUT_SCHEMA_VERSION

KEYWORD_POLICY_VERSION = "term-facet-v2"
ROLE_VERSION = "v2"
INPUT_PREPARATION_VERSION = "input-preparation-v32"

DEFAULT_INPUT_DIR = base.DEFAULT_INPUT_DIR

DEFAULT_OUTPUT_DIR = base.DEFAULT_OUTPUT_DIR


# 명확한 분위기·감상·평가 표현만 우선 제외
# 서사적 의미가 있는 감정 키워드는
# 일괄 제거하지 않는다.

TONE_EXCLUSIONS = {
    "heartfelt",
    "inspiring",
    "heartwarming",
    "uplifting",
    "feel good",
    "feel-good",
    "touching",
    "emotional",
    "감동적",
    "감동적인",
}


# ==========================================
# 01. 작품 및 원본 키워드 조회
# ==========================================

def load_content_and_terms(content_id):

    database_url = os.environ.get("DATABASE_URL")

    if not database_url:
        raise ValueError("DATABASE_URL 없음")

    with psycopg.connect(
        database_url,
        row_factory=dict_row,
    ) as conn:

        conn.read_only = True

        with conn.cursor() as cur:

            cur.execute(
                """
                SELECT content_id, content_type, title
                FROM public.content
                WHERE content_id = %s
                """,
                (content_id,),
            )

            content = cur.fetchone()

            if content is None:
                raise ValueError(
                    f"작품 없음: {content_id}"
                )

            cur.execute(
                """
                SELECT
                    ct.term_id,
                    ct.source_name,
                    ct.raw_occurrence,
                    t.normalized_term,
                    tc.concept_id,
                    tc.mapping_status,
                    r.search_role

                FROM dictionary_v2.content_term ct

                JOIN dictionary_v2.term t
                    ON ct.term_id = t.term_id

                LEFT JOIN dictionary_v2.term_concept tc
                    ON t.term_id = tc.term_id

                LEFT JOIN dictionary_v2.concept_role_v2 r
                    ON tc.concept_id = r.concept_id

                WHERE ct.content_id = %s

                ORDER BY
                    ct.term_id,
                    ct.source_name,
                    tc.concept_id,
                    tc.mapping_status,
                    r.search_role
                """,
                (content_id,),
            )

            rows = cur.fetchall()

    return dict(content), [
        dict(row) for row in rows
    ]


# ==========================================
# 02. 키워드 후보 및 번호 매핑 생성
# ==========================================

def select_keyword_candidates(rows):

    grouped = {}

    for row in rows:

        term_id = row["term_id"]
        label = row["normalized_term"]

        if term_id not in grouped:

            grouped[term_id] = {

                "term_id": term_id,

                "normalized_term": label,

                "sources": set(),

                "concept_ids": set(),

                "search_roles": set(),

                "mapping_rows": [],
            }

        item = grouped[term_id]

        if item["normalized_term"] != label:
            raise ValueError(
                f"term 명칭 충돌: {term_id}"
            )

        if row["source_name"]:
            item["sources"].add(
                row["source_name"]
            )

        if row["concept_id"]:
            item["concept_ids"].add(
                row["concept_id"]
            )

        if row["search_role"]:
            item["search_roles"].add(
                row["search_role"]
            )

        item["mapping_rows"].append(row)

    candidates = []
    keyword_map = {}
    decisions = []

    ordered = sorted(
        grouped.values(),
        key=lambda x: (
            x["normalized_term"].casefold(),
            x["term_id"],
        ),
    )

    for item in ordered:

        label = item["normalized_term"]

        roles = item["search_roles"]

        snapshot = {

            "term_id": item["term_id"],

            "label": label,

            "sources": sorted(
                item["sources"]
            ),

            "concept_ids_at_extraction": sorted(
                item["concept_ids"]
            ),

            "search_roles_at_extraction": sorted(
                roles
            ),

            "mapping_rows": (
                item["mapping_rows"]
            ),
        }

        reason = None

        if not label.strip():

            reason = "empty_keyword"

        elif (
            label.strip().casefold()
            in TONE_EXCLUSIONS
        ):

            reason = "tone_or_evaluation"

        elif roles and "TOPIC" not in roles:

            reason = "excluded_search_role"

        elif "TOPIC" in roles and len(roles) > 1:

            reason = "conflicting_search_roles"

        if reason:

            decisions.append({
                **snapshot,
                "selected": False,
                "reason": reason,
            })

            continue

        # 매핑이 아직 없는 원본 term도 보존한다.
        # 단, 현재 매핑 상태는 별도로 기록한다.

        keyword_id = len(candidates) + 1

        candidates.append({

            "keyword_id": keyword_id,

            "label": label,
        })

        keyword_map[str(keyword_id)] = {

            "keyword_id": keyword_id,

            **snapshot,
        }

        decisions.append({

            **snapshot,

            "keyword_id": keyword_id,

            "selected": True,

            "reason": (
                "topic_keyword"
                if roles
                else "unmapped_term_preserved"
            ),
        })

    audit = {

        "policy_version": KEYWORD_POLICY_VERSION,

        "role_version": ROLE_VERSION,

        "role_table": "dictionary_v2.concept_role_v2",

        "tone_exclusions": sorted(
            TONE_EXCLUSIONS
        ),

        "total_terms": len(grouped),

        "selected_count": len(candidates),

        "excluded_count": (
            len(grouped) - len(candidates)
        ),

        "keyword_map": keyword_map,

        "decisions": decisions,
    }

    return candidates, audit

# ==========================================
# 03. V3.2 독립 입력 전처리
# ==========================================

DIRECT_WIKI_KINDS = {
    "intro",
    "plot",
    "overview",
    "background",
}

RESERVED_SOURCE_IDS = {
    "description",
    "table_of_contents",
}


def normalize_name(value):

    value = unicodedata.normalize(
        "NFC", value
    )

    return " ".join(
        value.casefold().split()
    )


def prepare_wiki_paragraphs(
    rows,
    seen_source_ids,
    direct,
):

    if not isinstance(rows, list):
        raise ValueError(
            "Wikipedia paragraphs must be a list"
        )

    prepared = []

    for row in rows:

        if not isinstance(row, dict):
            raise ValueError(
                "잘못된 Wikipedia 문단"
            )

        for field in (
            "source_id",
            "source_kind",
            "text",
        ):

            value = row.get(field)

            if (
                not isinstance(value, str)
                or not value.strip()
            ):

                raise ValueError(
                    f"잘못된 Wikipedia 필드: {field}"
                )

        source_id = row["source_id"]

        if source_id in seen_source_ids:

            raise ValueError(
                f"중복 source_id: {source_id}"
            )

        if (
            direct
            and row["source_kind"]
            not in DIRECT_WIKI_KINDS
        ):

            raise ValueError(
                "허용되지 않는 직접 근거 유형: "
                + row["source_kind"]
            )

        seen_source_ids.add(source_id)

        # 원문을 수정하지 않는다.
        prepared.append({
            "source_id": source_id,
            "source_kind": row["source_kind"],
            "text": row["text"],
        })

    return prepared


def prepare_input(
    content,
    keyword_candidates,
):

    if content.get("task") != (
        "semantic_expansion_only"
    ):

        raise ValueError(
            "지원하지 않는 원본 입력 task"
        )

    content_id = content.get("content_id")

    if type(content_id) is not int:

        raise ValueError(
            "잘못된 content_id"
        )

    content_type = str(
        content.get("content_type", "")
    ).strip().lower()

    if content_type not in {
        "movie", "tv", "book"
    }:

        raise ValueError(
            f"지원하지 않는 유형: {content_type}"
        )

    title = content.get("title")

    if (
        not isinstance(title, str)
        or not title.strip()
    ):

        raise ValueError("잘못된 작품 제목")

    description = (
        content.get("description") or ""
    )

    toc = (
        content.get("table_of_contents") or ""
    )

    if not isinstance(description, str):

        raise ValueError(
            "description must be a string"
        )

    if not isinstance(toc, str):

        raise ValueError(
            "table_of_contents must be a string"
        )

    if content_type != "book":
        toc = ""

    # --------------------------------------
    # A. 키워드 번호 및 라벨 검증
    # --------------------------------------

    if not isinstance(
        keyword_candidates, list
    ):

        raise ValueError(
            "잘못된 keyword_candidates"
        )

    selected_labels = set()
    seen_keyword_ids = set()

    prepared_candidates = []

    for row in keyword_candidates:

        keyword_id = row.get("keyword_id")
        label = row.get("label")

        if (
            type(keyword_id) is not int
            or keyword_id < 1
        ):

            raise ValueError(
                "잘못된 keyword_id"
            )

        if keyword_id in seen_keyword_ids:

            raise ValueError(
                f"중복 keyword_id: {keyword_id}"
            )

        if (
            not isinstance(label, str)
            or not label.strip()
        ):

            raise ValueError(
                "잘못된 keyword label"
            )

        seen_keyword_ids.add(keyword_id)

        selected_labels.add(
            normalize_name(label)
        )

        prepared_candidates.append({
            "keyword_id": keyword_id,
            "label": label,
        })

    if seen_keyword_ids != set(
        range(
            1,
            len(prepared_candidates) + 1,
        )
    ):

        raise ValueError(
            "연속되지 않은 keyword_id"
        )

    # --------------------------------------
    # B. known_items 중복 제거
    # --------------------------------------

    known_items = content.get("known_items")

    if not isinstance(known_items, list):

        raise ValueError(
            "known_items must be a list"
        )

    prepared_known = []
    removed_known = []
    seen_known = set()

    for row in known_items:

        if not isinstance(row, dict):

            raise ValueError(
                "잘못된 known_item"
            )

        name = row.get("name")
        kind = row.get("kind")

        if (
            not isinstance(name, str)
            or not name.strip()
            or not isinstance(kind, str)
            or not kind.strip()
        ):

            raise ValueError(
                "잘못된 known_item 명칭 또는 유형"
            )

        normalized = normalize_name(name)
        normalized_kind = normalize_name(kind)

        key = (
            normalized,
            normalized_kind,
        )

        # 동일한 이름의 원본 키워드가
        # 선택용 후보에 이미 있는 경우만 제거.
        # 인물, 장소, 사건 등 다른 유형은 보존.

        if (
            normalized_kind == "source_keyword"
            and normalized in selected_labels
        ):

            removed_known.append({
                **row,
                "reason": "in_keyword_candidates",
            })

            continue

        if key in seen_known:

            removed_known.append({
                **row,
                "reason": "duplicate_known_item",
            })

            continue

        seen_known.add(key)

        prepared_known.append({
            "name": name,
            "kind": kind,
        })

    # --------------------------------------
    # C. Wikipedia 원문 검증
    # --------------------------------------

    seen_source_ids = set(
        RESERVED_SOURCE_IDS
    )

    wiki_paragraphs = (
        prepare_wiki_paragraphs(
            content.get("wiki_paragraphs", []),
            seen_source_ids,
            direct=True,
        )
    )

    reference_paragraphs = (
        prepare_wiki_paragraphs(
            content.get(
                "wiki_reference_paragraphs", []
            ),
            seen_source_ids,
            direct=False,
        )
    )

    # --------------------------------------
    # D. 최종 LLM 입력
    # --------------------------------------

    prepared = {

        "task": "semantic_expansion_v32",

        "input_schema_version": (
            INPUT_SCHEMA_VERSION
        ),

        "content_id": content_id,

        "content_type": content_type,

        "title": title,

        "description": description,

        "wiki_paragraphs": wiki_paragraphs,

        "wiki_reference_paragraphs": (
            reference_paragraphs
        ),

        "table_of_contents": toc,

        "known_items": prepared_known,

        "source_keyword_candidates": (
            prepared_candidates
        ),
    }

    preparation_audit = {

        "policy_version": (
            INPUT_PREPARATION_VERSION
        ),

        "known_items_before": len(
            known_items
        ),

        "known_items_after": len(
            prepared_known
        ),

        "known_items_removed": len(
            removed_known
        ),

        "removed_items": removed_known,
    }

    return prepared, preparation_audit


# ==========================================
# 03. V3.1 입력 생성
# ==========================================

def build_input(
    content_id,
    input_dir=DEFAULT_INPUT_DIR,
):

    input_dir = Path(input_dir)

    content, rows = load_content_and_terms(
        content_id
    )

    raw_payload, old_audit = (
        base.load_cached_input(
            content_id,
            input_dir,
        )
    )

    if (
        content["title"]
        != raw_payload.get("title")
    ):

        raise ValueError("작품 제목 불일치")

    if (
        content["content_type"].lower()
        != str(
            raw_payload.get("content_type", "")
        ).lower()
    ):

        raise ValueError("콘텐츠 유형 불일치")

    base.validate_wiki_sources(
        raw_payload,
        old_audit,
    )

    candidates, keyword_audit = (
        select_keyword_candidates(rows)
    )

    prepared, preparation_audit = prepare_input(
        raw_payload,
        candidates,
    )

    sources = base.build_source_snapshot(
        prepared,
        raw_payload,
        old_audit,
    )

    if not any(

        row["source_role"] == "direct"

        and row["text"].strip()

        for row in sources.values()

    ):

        raise ValueError(
            "사용 가능한 직접 근거 없음"
        )

    audit = {

        "content": content,

        "legacy_audit": old_audit,

        "keyword_selection": keyword_audit,

        "input_preparation": preparation_audit,

        "role_version": ROLE_VERSION,

        "cache_files": {

            "input": str(
                input_dir
                / f"input_{content_id}.json"
            ),

            "audit": str(
                input_dir
                / f"audit_{content_id}.json"
            ),
        },
    }

    record = base.make_input_record(

        content_id=content_id,

        schema_version=INPUT_SCHEMA_VERSION,

        prepared=prepared,

        source_snapshot=sources,

        audit=audit,
    )

    # LLM에 전달하는 입력과 별개로
    # 번호 → 원본 term 매핑의 무결성을 기록한다.
    # 현재 concept_id는 매핑 이력으로만 보존한다.

    stable_mapping = {

        number: {

            "term_id": item["term_id"],

            "label": item["label"],

            "sources": item["sources"],
        }

        for number, item in
        keyword_audit["keyword_map"].items()
    }

    record["keyword_mapping_hash"] = (
        base.sha256_json(stable_mapping)
    )

    return record


# ==========================================
# 04. 기존 입력을 덮어쓰지 않고 보존
# ==========================================

def save_record(record, output_dir):

    path = (

        Path(output_dir)

        / str(record["content_id"])

        / f"v32_{record['input_hash']}.json"
    )

    if path.exists():

        existing = base.read_json(path)

        if (

            existing["input_hash"]
            != record["input_hash"]

            or existing["keyword_mapping_hash"]
            != record["keyword_mapping_hash"]

        ):

            raise ValueError(
                "기존 입력의 번호 매핑과 충돌"
            )

        print("기존 입력 스냅샷 유지")

        return path

    base.write_json(
        path,
        record,
    )

    return path


# ==========================================
# 05. 실행
# ==========================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--content-id",
        type=int,
        nargs="+",
        required=True,
    )

    parser.add_argument(
        "--input-dir",
        type=Path,
        default=DEFAULT_INPUT_DIR,
    )

    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
    )

    args = parser.parse_args()

    failed = []

    for cid in args.content_id:

        try:

            record = build_input(
                cid,
                args.input_dir,
            )

            path = save_record(
                record,
                args.output_dir,
            )

            audit = record[
                "audit_payload"
            ]["keyword_selection"]


            preparation = record[
                "audit_payload"
            ]["input_preparation"]

            print("역할 버전:", ROLE_VERSION)

            print(
                "known_items 변경 전:",
                preparation["known_items_before"],
            )

            print(
                "known_items 변경 후:",
                preparation["known_items_after"],
            )

            print(
                "제거된 known_items:",
                preparation["known_items_removed"],
            )

            print(f"\n=== {cid} ===")

            print(
                "전체 원본 term:",
                audit["total_terms"],
            )

            print(
                "선택된 후보:",
                audit["selected_count"],
            )

            print(
                "제외된 후보:",
                audit["excluded_count"],
            )

            for row in audit["decisions"]:

                if not row["selected"]:

                    print(
                        "[제외]",
                        row["label"],
                        row["reason"],
                    )

            print(
                "줄거리:",
                record["description_chars"],
            )

            print(
                "Wikipedia:",
                record["wiki_chars"],
            )

            print(
                "목차:",
                record["toc_chars"],
            )

            print(
                "입력 해시:",
                record["input_hash"],
            )

            print(
                "번호 매핑 해시:",
                record["keyword_mapping_hash"],
            )

            print("저장:", path)

        except Exception as error:

            failed.append(cid)

            print(
                f"[FAILED] {cid}: "
                f"{type(error).__name__}: {error}"
            )

    print("\n=== 입력 생성 완료 ===")

    print(
        "성공:",
        len(args.content_id) - len(failed),
    )

    print("실패:", len(failed))

    print("DB 변경 없음 / API 호출 없음")

    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()