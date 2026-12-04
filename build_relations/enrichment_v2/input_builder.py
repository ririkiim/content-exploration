"""기존 의미 확장 입력과 키워드 사전을 결합한다.

- 기존 exploration_v2 캐시 재사용
- dictionary_v2의 작품별 개념 조회
- TOPIC 역할의 개념만 그룹 후보에 포함
- 직접 근거와 참고 자료 구분
- 실제 입력 스냅샷 및 SHA-256 해시 생성
- DB 읽기만 수행
- LLM API 호출 없음
"""

import argparse
import hashlib
import json
import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from dotenv import load_dotenv

from .prompt_v3 import (
    prepare_input as prepare_v3_input,
    prepare_v1_input,
    INPUT_SCHEMA_VERSION,
)


load_dotenv()


DEFAULT_INPUT_DIR = Path(
    "data/enrichment/exploration_v2"
)

DEFAULT_OUTPUT_DIR = Path(
    "data/enrichment/enrichment_v2/inputs"
)

KEYWORD_POLICY_VERSION = "facet-topic-v1"

ALLOWED_SEARCH_ROLES = {"TOPIC"}


# ============================================================
# 01. JSON 및 해시
# ============================================================

def canonical_json(value):
    """원문 문자열을 변경하지 않고 결정적으로 직렬화한다."""

    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def sha256_json(value):

    return hashlib.sha256(
        canonical_json(value).encode("utf-8")
    ).hexdigest()


def read_json(path):

    with path.open(
        "r",
        encoding="utf-8",
    ) as f:
        return json.load(f)


def write_json(path, value):

    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    temporary_path = path.with_suffix(
        path.suffix + ".tmp"
    )

    temporary_path.write_text(
        json.dumps(
            value,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        ) + "\n",
        encoding="utf-8",
    )

    temporary_path.replace(path)


# ============================================================
# 02. 기존 작품 및 키워드 조회
# ============================================================

def load_content_and_concepts(content_id):

    database_url = os.environ.get("DATABASE_URL")

    if not database_url:
        raise ValueError(
            "DATABASE_URL이 설정되지 않았습니다."
        )

    with psycopg.connect(
        database_url,
        row_factory=dict_row,
    ) as conn:

        conn.read_only = True

        with conn.cursor() as cur:

            # 공통 작품 마스터 조회
            cur.execute(
                """
                SELECT
                    content_id,
                    content_type,
                    title
                FROM public.content
                WHERE content_id = %s
                """,
                (content_id,),
            )

            content = cur.fetchone()

            if content is None:
                raise ValueError(
                    f"존재하지 않는 작품: {content_id}"
                )

            # 해당 작품에 실제 연결된 개념만 조회
            cur.execute(
                """
                SELECT DISTINCT
                    c.concept_id,
                    c.concept_label AS label,
                    c.concept_type,
                    c.concept_status,

                    r.search_role,
                    r.role_basis,
                    r.matched_rule,
                    r.rule_version,
                    r.short_term_risk

                FROM dictionary_v2.content_concept_v1 cc

                JOIN dictionary_v2.concept c
                    ON c.concept_id = cc.concept_id

                LEFT JOIN dictionary_v2.concept_role_v1 r
                    ON r.concept_id = c.concept_id

                WHERE cc.content_id = %s

                ORDER BY c.concept_id
                """,
                (content_id,),
            )

            concepts = cur.fetchall()

    return dict(content), [
        dict(row) for row in concepts
    ]


# ============================================================
# 03. 작품별 키워드 후보 선별
# ============================================================

def select_source_keywords(concepts):

    selected = []
    decisions = []

    seen = {}

    for row in concepts:

        concept_id = row["concept_id"]

        # 역할 정보가 중복 또는 충돌하는 경우 확인
        if concept_id in seen:

            if seen[concept_id] != row:
                raise ValueError(
                    f"개념 역할 정보 충돌: {concept_id}"
                )

            continue

        seen[concept_id] = row

        role = row.get("search_role")

        if role is None:

            decisions.append({
                **row,
                "selected": False,
                "reason": "missing_search_role",
            })

            continue

        if role not in ALLOWED_SEARCH_ROLES:

            decisions.append({
                **row,
                "selected": False,
                "reason": "excluded_search_role",
            })

            continue

        selected.append({
            "concept_id": concept_id,
            "label": row["label"],
        })

        decisions.append({
            **row,
            "selected": True,
            "reason": "topic_search_role",
        })

    selected.sort(
        key=lambda row: row["concept_id"]
    )

    audit = {
        "policy_version": KEYWORD_POLICY_VERSION,
        "allowed_search_roles": sorted(
            ALLOWED_SEARCH_ROLES
        ),
        "total_concepts": len(seen),
        "selected_count": len(selected),
        "excluded_count": len(seen) - len(selected),
        "decisions": decisions,
    }

    return selected, audit


# ============================================================
# 04. 기존 입력 캐시 로드
# ============================================================

def load_cached_input(content_id, input_dir):

    input_path = (
        input_dir / f"input_{content_id}.json"
    )

    audit_path = (
        input_dir / f"audit_{content_id}.json"
    )

    if not input_path.exists():
        raise FileNotFoundError(input_path)

    if not audit_path.exists():
        raise FileNotFoundError(audit_path)

    payload = read_json(input_path)

    audit = read_json(audit_path)

    if payload.get("content_id") != content_id:
        raise ValueError(
            "입력 캐시의 content_id 불일치"
        )

    if audit.get("content_id") != content_id:
        raise ValueError(
            "audit의 content_id 불일치"
        )

    if payload.get("task") != "semantic_expansion_only":
        raise ValueError(
            "지원하지 않는 기존 입력 형식"
        )

    if not isinstance(
        payload.get("known_items"), list
    ):
        raise ValueError(
            "known_items 형식 오류"
        )

    return payload, audit


# ============================================================
# 05. Wikipedia 출처 검사
# ============================================================

def validate_wiki_sources(payload, audit):

    direct = payload.get(
        "wiki_paragraphs", []
    )

    reference = payload.get(
        "wiki_reference_paragraphs", []
    )

    if not direct and not reference:
        return

    identity = audit.get(
        "identity_decision", {}
    )

    if identity.get("accepted") is not True:
        raise ValueError(
            "Wikipedia 작품 식별이 확인되지 않았습니다."
        )

    if audit.get("maintenance_flags"):
        raise ValueError(
            "Wikipedia 검토 보류 자료가 포함되어 있습니다."
        )

    audit_direct = {
        row["source_id"]: row
        for row in audit.get("sources", [])
        if row.get("source_id")
    }

    audit_reference = {
        row["source_id"]: row
        for row in audit.get(
            "reference_paragraphs", []
        )
        if row.get("source_id")
    }

    seen = set()

    for paragraphs, source_map in (
        (direct, audit_direct),
        (reference, audit_reference),
    ):

        for row in paragraphs:

            source_id = row["source_id"]

            if source_id in seen:
                raise ValueError(
                    f"중복 source_id: {source_id}"
                )

            seen.add(source_id)

            original = source_map.get(source_id)

            if original is None:
                raise ValueError(
                    f"audit 출처 없음: {source_id}"
                )

            if original.get("text") != row.get("text"):
                raise ValueError(
                    f"audit 원문 불일치: {source_id}"
                )

            for field in (
                "source_url",
                "revision_id",
            ):

                if row.get(field) != original.get(field):
                    raise ValueError(
                        f"출처 정보 불일치: "
                        f"{source_id}, {field}"
                    )


# ============================================================
# 06. 실제 입력 출처 스냅샷 생성
# ============================================================

def build_source_snapshot(
    prepared,
    raw_payload,
    audit,
):

    sources = {}

    def add_source(
        source_id,
        source_type,
        source_role,
        text,
        source_url=None,
        revision_id=None,
        origin=None,
    ):

        if source_id in sources:
            raise ValueError(
                f"중복 입력 출처: {source_id}"
            )

        sources[source_id] = {
            "source_id": source_id,
            "source_type": source_type,
            "source_role": source_role,
            "text": text,
            "source_url": source_url,
            "revision_id": revision_id,
            "origin": origin,
        }

    # 실제 LLM에 전달되는 줄거리
    description = prepared.get(
        "description", ""
    )

    if not isinstance(description, str):
        raise ValueError(
            "description 형식 오류"
        )

    if description.strip():

        catalogue_sources = [
            row
            for row in audit.get("sources", [])
            if row.get("input_field") == "description"
        ]

        # 기존 줄거리 출처가 여러 개이거나 불분명할 때
        # 단일 외부 URL을 임의로 부여하지 않는다.
        catalogue_source = (
            catalogue_sources[0]
            if len(catalogue_sources) == 1
            else {}
        )

        add_source(
            source_id="description",
            source_type="description",
            source_role="direct",
            text=description,
            source_url=catalogue_source.get(
                "source_url"
            ),
            origin=catalogue_source.get(
                "origin",
                "catalogue",
            ),
        )

    # 기존 위키 입력에 포함된 메타데이터
    wiki_metadata = {
        row["source_id"]: row

        for field in (
            "wiki_paragraphs",
            "wiki_reference_paragraphs",
        )

        for row in raw_payload.get(field, [])
    }

    # 직접 근거와 참고 자료 분리
    for field, role in (
        ("wiki_paragraphs", "direct"),
        ("wiki_reference_paragraphs", "reference"),
    ):

        for row in prepared.get(field, []):

            source_id = row["source_id"]

            metadata = wiki_metadata[source_id]

            add_source(
                source_id=source_id,
                source_type="wikipedia",
                source_role=role,
                text=row["text"],
                source_url=metadata.get(
                    "source_url"
                ),
                revision_id=metadata.get(
                    "revision_id"
                ),
                origin="wikipedia",
            )

    # 신규 도서 목차 지원
    toc = prepared.get(
        "table_of_contents", ""
    )

    if toc.strip():

        add_source(
            source_id="table_of_contents",
            source_type="table_of_contents",
            source_role="direct",
            text=toc,
            origin="catalogue_book_toc",
        )

        sources["table_of_contents"][
            "evidence_scope"
        ] = "subject_coverage_only"

    return sources


# ============================================================
# 07. 입력 버전 및 해시 생성
# ============================================================

def make_input_record(
    content_id,
    schema_version,
    prepared,
    source_snapshot,
    audit,
):

    hash_payload = {
        "input_schema_version": schema_version,
        "input_payload": prepared,
        "source_snapshot": source_snapshot,
    }

    return {
        "content_id": content_id,

        "input_schema_version": schema_version,

        "input_hash": sha256_json(hash_payload),

        "input_payload": prepared,

        "source_snapshot": source_snapshot,

        "audit_payload": audit,

        "description_chars": len(
            prepared.get("description", "")
        ),

        "wiki_chars": sum(
            len(row["text"])

            for row in prepared.get(
                "wiki_paragraphs", []
            )
        ),

        "toc_chars": len(
            prepared.get(
                "table_of_contents", ""
            )
        ),
    }


# ============================================================
# 08. V1 / V3 비교 입력 생성
# ============================================================

def build_inputs(
    content_id,
    input_dir=DEFAULT_INPUT_DIR,
):

    input_dir = Path(input_dir)

    content, concepts = (
        load_content_and_concepts(content_id)
    )

    raw_payload, old_audit = (
        load_cached_input(
            content_id,
            input_dir,
        )
    )

    database_type = (
        content["content_type"].lower()
    )

    cached_type = str(
        raw_payload.get("content_type", "")
    ).lower()

    if database_type != cached_type:
        raise ValueError(
            "DB와 캐시의 content_type 불일치"
        )

    if content["title"] != raw_payload.get("title"):
        raise ValueError(
            "DB와 캐시의 작품 제목 불일치"
        )

    validate_wiki_sources(
        raw_payload,
        old_audit,
    )

    candidates, keyword_audit = (
        select_source_keywords(concepts)
    )

    # 기존 토픽 추출 입력을 먼저 생성
    v1_prepared = prepare_v1_input(
        raw_payload
    )

    # 동일한 기존 입력에 신규 후보만 추가
    v3_raw = {
        **raw_payload,

        "source_keyword_candidates": candidates,

        "table_of_contents": (
            raw_payload.get(
                "table_of_contents"
            ) or ""
        ),
    }

    v3_prepared = prepare_v3_input(
        v3_raw
    )

    # 양쪽 프롬프트가 같은 원문을 사용하도록 확인
    for field in (
        "description",
        "wiki_paragraphs",
        "wiki_reference_paragraphs",
        "known_items",
    ):

        if v1_prepared.get(field) != (
            v3_prepared.get(field)
        ):
            raise ValueError(
                f"V1/V3 공통 입력 불일치: {field}"
            )

    v1_sources = build_source_snapshot(
        v1_prepared,
        raw_payload,
        old_audit,
    )

    v3_sources = build_source_snapshot(
        v3_prepared,
        v3_raw,
        old_audit,
    )

    # 직접 근거가 없는 작품은 LLM 호출 대상으로 만들지 않는다.
    if not any(
        row["source_role"] == "direct"
        and row["text"].strip()
        for row in v3_sources.values()
    ):
        raise ValueError(
            "사용 가능한 직접 근거가 없습니다."
        )

    audit = {
        "content": content,
        "legacy_input_schema_version": (
            raw_payload.get(
                "source_schema_version"
            )
        ),
        "legacy_audit": old_audit,
        "keyword_selection": keyword_audit,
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

    v1_record = make_input_record(
        content_id=content_id,
        schema_version="semantic-input-v1",
        prepared=v1_prepared,
        source_snapshot=v1_sources,
        audit=audit,
    )

    v3_record = make_input_record(
        content_id=content_id,
        schema_version=INPUT_SCHEMA_VERSION,
        prepared=v3_prepared,
        source_snapshot=v3_sources,
        audit=audit,
    )

    return {
        "content_id": content_id,
        "content_type": database_type,
        "title": content["title"],
        "v1": v1_record,
        "v3": v3_record,
        "keyword_summary": keyword_audit,
    }


# ============================================================
# 09. 실행 진입점
# ============================================================

def main():

    parser = argparse.ArgumentParser(
        description="V1/V3 비교 입력 생성"
    )

    parser.add_argument(
        "--content-id",
        nargs="+",
        type=int,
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

            bundle = build_inputs(
                content_id=cid,
                input_dir=args.input_dir,
            )

            v1 = bundle["v1"]
            v3 = bundle["v3"]

            write_json(
                args.output_dir
                / str(cid)
                / f"v1_{v1['input_hash']}.json",
                v1,
            )

            write_json(
                args.output_dir
                / str(cid)
                / f"v3_{v3['input_hash']}.json",
                v3,
            )

            summary = bundle["keyword_summary"]

            print(f"\n=== {bundle['title']} ===")

            print(
                f"content_id: {cid}"
            )

            print(
                "전체 기존 개념:",
                summary["total_concepts"],
            )

            print(
                "선택된 TOPIC:",
                summary["selected_count"],
            )

            print(
                "제외된 개념:",
                summary["excluded_count"],
            )

            print(
                "줄거리:",
                v3["description_chars"],
                "자",
            )

            print(
                "Wikipedia 직접 근거:",
                v3["wiki_chars"],
                "자",
            )

            print(
                "목차:",
                v3["toc_chars"],
                "자",
            )

            print(
                "V1 입력 해시:",
                v1["input_hash"],
            )

            print(
                "V3 입력 해시:",
                v3["input_hash"],
            )

            print("V1/V3 입력 생성 완료")

        except Exception as error:

            failed.append(cid)

            print(
                f"[FAILED] {cid}: "
                f"{type(error).__name__}: {error}"
            )

    print("\n=== 최종 결과 ===")

    print("성공:", len(args.content_id) - len(failed))

    print("실패:", len(failed))

    print("DB 쓰기 및 LLM API 호출 없음")

    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()