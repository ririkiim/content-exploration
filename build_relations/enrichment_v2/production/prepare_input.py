import importlib
import json
import subprocess
import sys

from pathlib import Path
from types import SimpleNamespace


# ============================================================
# 01. 기존 모듈
# ============================================================

prepare_module = importlib.import_module(
    "build_relations.exploration.01_prepare"
)

from build_relations.exploration.auto_wiki import (
    ensure_context,
)

from build_relations.enrichment_v2.validator_v32 import (
    load_keyword_map,
)

from build_relations.enrichment_v2.input_builder import (
    sha256_json,
)


# ============================================================
# 02. 경로 설정
# ============================================================

ROOT = Path(__file__).resolve().parents[3]

PRODUCTION_DIR = (
    ROOT / "data/enrichment/production"
)

WIKI_CACHE = (
    ROOT / "data/enrichment/wikipedia"
)


class InsufficientSourceError(Exception):
    pass


def read_json(path):

    return json.loads(
        path.read_text(encoding="utf-8")
    )


# ============================================================
# 03. 작품별 입력 준비
# ============================================================

def prepare_content(
    content_id,
    preparation_id,
    attempt_no,
    wiki_policy="AUTO",
):

    # 작업 및 시도별로 파일 분리
    # 기존 파일럿과 다른 Worker의 파일 보호

    work_dir = (
        PRODUCTION_DIR
        / "preparation"
        / str(preparation_id)
        / str(attempt_no)
    )

    legacy_dir = work_dir / "legacy"
    output_dir = work_dir / "inputs"

    legacy_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    output_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    wiki_result = None

    # --------------------------------------------------------
    # Wikipedia 수집
    # --------------------------------------------------------

    if wiki_policy == "DB_ONLY":

        # DB 단독 처리 시 기존 위키 캐시와 분리
        context_dir = work_dir / "empty_context"

        context_dir.mkdir(
            parents=True,
            exist_ok=True,
        )

        wiki_status = "NOT_APPLICABLE"

    else:

        if wiki_policy == "REFRESH":

            raise NotImplementedError(
                "REFRESH 정책은 후속 갱신 단계에서 구현"
            )

        context_dir = WIKI_CACHE

        context_dir.mkdir(
            parents=True,
            exist_ok=True,
        )

        wiki_result = ensure_context(
            content_id,
            context_dir,
        )

        raw_status = str(
            wiki_result["status"]
        ).lower()

        status_map = {
            "success": "SUCCESS",
            "cached": "SUCCESS",
            "unmatched": "UNMATCHED",
            "match_unconfirmed": "MATCH_UNCONFIRMED",
            "not_found": "UNMATCHED",
            "missing_tmdb_id": "NOT_APPLICABLE",
        }

        wiki_status = status_map.get(
            raw_status,
            "LOOKUP_FAILED",
        )

    # --------------------------------------------------------
    # 기존 자료 통합 모듈 실행
    # --------------------------------------------------------

    options = SimpleNamespace(
        context_dir=context_dir,
        output_dir=legacy_dir,

        refresh_links=(
            wiki_status == "SUCCESS"
        ),

        allow_unlinked=[],
        wiki_max_chars=None,
    )

    prepare_module.prepare_one(
        content_id,
        options,
    )

    legacy_input = read_json(
        legacy_dir
        / f"input_{content_id}.json"
    )

    # --------------------------------------------------------
    # 직접 근거 확인
    # --------------------------------------------------------

    has_description = bool(
        str(
            legacy_input.get("description") or ""
        ).strip()
    )

    has_wiki = any(
        str(
            p.get("text") or ""
        ).strip()

        for p in legacy_input.get(
            "wiki_paragraphs", []
        )
    )

    has_toc = bool(
        str(
            legacy_input.get(
                "table_of_contents"
            ) or ""
        ).strip()
    )

    if not (
        has_description
        or has_wiki
        or has_toc
    ):

        if wiki_status == "LOOKUP_FAILED":
            raise RuntimeError(
                "위키 조회 실패 및 DB 직접 근거 없음"
            )

        raise InsufficientSourceError(
            "사용 가능한 직접 근거 없음"
        )

    # --------------------------------------------------------
    # V3.2 최종 입력 생성
    # --------------------------------------------------------

    command = [
        sys.executable,
        "-u",
        "-m",
        "build_relations.enrichment_v2.input_builder_v32",

        "--content-id",
        str(content_id),

        "--input-dir",
        str(legacy_dir),

        "--output-dir",
        str(output_dir),
    ]

    subprocess.run(
        command,
        cwd=ROOT,
        check=True,
        timeout=180,
    )

    paths = sorted(
        output_dir.glob("v32_*.json")
    )

    # 하위 폴더 저장 방식도 확인
    if not paths:

        paths = sorted(
            output_dir.rglob("v32_*.json")
        )

    if len(paths) != 1:

        raise RuntimeError(
            f"최종 입력 파일 수 이상: {len(paths)}"
        )

    input_path = paths[0]

    record = read_json(input_path)

    # --------------------------------------------------------
    # 최종 입력 무결성 검증
    # --------------------------------------------------------

    if record["content_id"] != content_id:

        raise ValueError(
            "최종 입력 Content ID 불일치"
        )

    computed_hash = sha256_json({
        "input_schema_version": (
            record["input_schema_version"]
        ),
        "input_payload": (
            record["input_payload"]
        ),
        "source_snapshot": (
            record["source_snapshot"]
        ),
    })

    if computed_hash != record["input_hash"]:

        raise ValueError(
            "최종 입력 해시 불일치"
        )

    load_keyword_map(record)

    return {
        "content_id": content_id,
        "record": record,
        "input_path": str(input_path),
        "wiki_status": wiki_status,
        "wiki_result": wiki_result,
    }