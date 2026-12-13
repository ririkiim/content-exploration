"""도서 토픽 v2 입력 생성 (읽기 전용).

기존 v3.2 입력과의 차이:
- 정보나루 키워드(content_keyword, 판본별 최대 가중치)를 정수 ID와 함께 넣는다.
- 정제 개념(book_content_concept_v3)을 정수 ID와 함께 넣는다.
- KDC, YES24 카테고리, 유형(genre_group), 저자를 참고 정보로 넣는다.
- 목차는 대표판본 edition_state 를 우선 사용한다 (기존 입력의 목차 누락 보정).
- 소개글, 위키 문단, known_items 는 기존 현재 입력을 재사용한다.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
from pathlib import Path

INPUT_SCHEMA_VERSION = "book-input-v4.1"  # v4.1: 작품 그룹 판본 소개글·키워드 통합

MAX_KEYWORDS = 30
MAX_CONCEPTS = 12
MAX_TOC_CHARS = 2500
MAX_OTHER_EDITIONS = 6
MAX_OTHER_EDITION_CHARS = 2500


def sha256_json(value) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()


def load_dsn(env_file: Path, env_var: str = "DATABASE_URL") -> str:
    if os.environ.get(env_var):
        return os.environ[env_var]
    for line in Path(env_file).read_text(encoding="utf-8").splitlines():
        if line.startswith(env_var + "="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise KeyError(env_var)


def genre_group(kdc: str | None, categories: str | None, has_original: bool | None) -> str:
    """sample/01_build_stratified_sample.sql 의 CASE 와 같은 규칙."""
    kdc = kdc or ""
    cats = categories or ""
    if re.match(r"^8[0-9]1", kdc):
        return "POETRY"
    if re.match(r"^80[1-79]|^8[1-9]9", kdc):
        return "CRITICISM"
    if re.match(r"^8[1-9][48]", kdc):
        return "ESSAY"
    if re.match(r"^[0-79]", kdc):
        return "NONFICTION"
    if not kdc or kdc.startswith("808"):
        if "시/희곡" in cats:
            return "POETRY"
        if "에세이" in cats:
            return "ESSAY"
        if re.search(r"비평/창작/이론|글쓰기", cats):
            return "CRITICISM"
    if has_original:
        return "ORIGINAL"
    return "FICTION"


def clean_text(value) -> str:
    text = html.unescape(str(value or ""))
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.strip()


def fetch_one(cur, sql, params):
    cur.execute(sql, params)
    return cur.fetchone()


def build_input(conn, content_id: int) -> tuple[dict, dict]:
    """(LLM 입력, 감사 정보) 를 반환한다."""
    with conn.cursor() as cur:
        content = fetch_one(cur, """
            SELECT content_id, content_type, title, original_title, release_year
            FROM public.content WHERE content_id = %s
        """, (content_id,))
        if not content or content["content_type"] != "book":
            raise ValueError(f"도서가 아님: {content_id}")

        rep = fetch_one(cur, """
            SELECT be.book_edition_id, be.isbn13, be.description, be.contributors,
                   be.publisher, be.pub_year, es.metadata
            FROM public.book_edition be
            LEFT JOIN book_ingestion.edition_state es USING (book_edition_id)
            WHERE be.content_id = %s AND be.is_representative
        """, (content_id,)) or {}
        meta = rep.get("metadata") or {}

        scope = fetch_one(cur, """
            SELECT classification, has_original, categories
            FROM public.book_service_scope_v1 WHERE content_id = %s
        """, (content_id,)) or {}

        legacy = fetch_one(cur, """
            SELECT i.input_id, i.input_payload, i.toc_chars
            FROM enrichment.content_release cr
            JOIN enrichment.content_input i ON i.input_id = cr.input_id
            WHERE cr.content_id = %s AND cr.is_current
        """, (content_id,))

        # 작품 그룹 v2: 같은 작품의 다른 판본(content) 목록
        cur.execute("""
            SELECT g2.content_id FROM book_ingestion.work_group_v2 g1
            JOIN book_ingestion.work_group_v2 g2 ON g2.work_group_id = g1.work_group_id
            WHERE g1.content_id = %s AND g2.content_id <> %s
        """, (content_id, content_id))
        sibling_ids = [r["content_id"] for r in cur.fetchall()]
        group_ids = [content_id] + sibling_ids

        cur.execute("""
            SELECT DISTINCT ON (md5(btrim(r.raw_payload->'book'->>'description'))) be.content_id,
                   btrim(r.raw_payload->'book'->>'description') AS description
            FROM public.book_edition be
            JOIN public.raw_data4library_book r ON r.isbn13 = be.isbn13 AND r.api_endpoint = 'srchDtlList'
            WHERE be.content_id = ANY(%s) AND length(btrim(r.raw_payload->'book'->>'description')) >= 50
            ORDER BY md5(btrim(r.raw_payload->'book'->>'description')), be.content_id
        """, (sibling_ids,))
        sibling_desc_rows = cur.fetchall()

        cur.execute("""
            SELECT keyword_normalized, min(keyword_name) AS keyword_name,
                   max(coalesce((v->>'weight')::int, 0)) AS weight
            FROM public.content_keyword k
            LEFT JOIN LATERAL jsonb_each(k.source_location->'by_isbn') e(isbn, v) ON TRUE
            WHERE k.content_id = ANY(%s) AND k.source_name = 'data4library'
              AND btrim(k.keyword_normalized) <> ''
            GROUP BY keyword_normalized
            ORDER BY weight DESC, keyword_normalized
        """, (group_ids,))
        keyword_rows = cur.fetchall()

        cur.execute("""
            SELECT x.concept_id, c.concept_label, x.topic_rank, x.source_weight, x.df_ratio
            FROM dictionary_v2.book_content_concept_v3 x
            JOIN dictionary_v2.concept c USING (concept_id)
            WHERE x.content_id = %s AND x.general_traversal_eligible
            ORDER BY x.topic_rank NULLS LAST, x.source_weight DESC NULLS LAST, x.concept_id
        """, (content_id,))
        concept_rows = cur.fetchall()

    legacy_payload = (legacy or {}).get("input_payload") or {}

    description = clean_text(legacy_payload.get("description") or rep.get("description"))
    toc_db = clean_text(meta.get("table_of_contents"))
    toc_legacy = clean_text(legacy_payload.get("table_of_contents"))
    toc = toc_db or toc_legacy
    toc_truncated = len(toc) > MAX_TOC_CHARS
    if toc_truncated:
        cut = toc.rfind("\n", 0, MAX_TOC_CHARS)
        toc = toc[: cut if cut > 0 else MAX_TOC_CHARS]

    wiki = {k: legacy_payload.get(k) or [] for k in ("wiki_paragraphs", "wiki_reference_paragraphs", "known_items")}
    wiki_source = "legacy_input" if wiki["wiki_paragraphs"] or wiki["wiki_reference_paragraphs"] else None
    if wiki_source is None:
        try:
            cached = wiki_from_cache(content_id)
        except Exception:  # 위키 보강 실패는 입력 생성을 막지 않는다
            cached = None
        if cached and (cached["wiki_paragraphs"] or cached["wiki_reference_paragraphs"]):
            wiki, wiki_source = cached, "wiki_cache"

    # 다른 판본 소개글: 대표 소개글과 겹치지 않는 것, 긴 것부터, 최대 MAX_OTHER_EDITIONS 개·MAX_OTHER_EDITION_CHARS 자
    def _norm(t):
        return re.sub(r"[^가-힣a-zA-Z0-9]", "", t)
    main_norm = _norm(description)
    others, used = [], 0
    for r in sorted(sibling_desc_rows, key=lambda r: -len(r["description"])):
        text = clean_text(r["description"])
        n = _norm(text)
        if not n or n in main_norm or main_norm in n or any(n in _norm(o["text"]) for o in others):
            continue
        if len(others) >= MAX_OTHER_EDITIONS or used + len(text) > MAX_OTHER_EDITION_CHARS:
            continue
        others.append({"source_id": f"edition:{r['content_id']}", "text": text})
        used += len(text)

    contributors = []
    for row in rep.get("contributors") or []:
        if isinstance(row, dict) and row.get("name"):
            contributors.append({"name": row["name"], "role": row.get("role") or "unknown"})

    keywords = [
        {"id": i + 1, "keyword": r["keyword_name"] or r["keyword_normalized"], "weight": r["weight"]}
        for i, r in enumerate(keyword_rows[:MAX_KEYWORDS])
    ]
    concepts = [
        {"id": i + 1, "concept": r["concept_label"]}
        for i, r in enumerate(concept_rows[:MAX_CONCEPTS])
    ]

    kdc_code = meta.get("kdc_code")
    kdc_name = clean_text(meta.get("kdc_name")).strip(" >") or None
    categories = scope.get("categories") or None
    group = genre_group(kdc_code, categories, scope.get("has_original"))

    payload = {
        "task": "book_topic_v4",
        "input_schema_version": INPUT_SCHEMA_VERSION,
        "content_id": content_id,
        "title": content["title"],
        "contributors": contributors[:6],
        "genre_group": group,
        "classification": {
            "kdc_code": kdc_code,
            "kdc_name": kdc_name,
            "yes24_categories": categories,
            "is_adaptation_source": bool(scope.get("has_original")),
        },
        "description": description,
        "table_of_contents": toc,
        "wiki_paragraphs": wiki["wiki_paragraphs"],
        "wiki_reference_paragraphs": wiki["wiki_reference_paragraphs"],
        "known_items": wiki["known_items"],
        "other_edition_descriptions": others,
        "source_keywords": keywords,
        "dictionary_concepts": concepts,
    }

    audit = {
        "content_id": content_id,
        "input_hash": sha256_json(payload),
        "legacy_input_id": (legacy or {}).get("input_id"),
        "legacy_toc_chars": (legacy or {}).get("toc_chars"),
        "toc_source": "edition_state" if toc_db else ("legacy_input" if toc_legacy else None),
        "toc_chars": len(toc),
        "wiki_source": wiki_source,
        "work_group_size": len(group_ids),
        "other_edition_descriptions": len(others),
        "other_edition_chars": used,
        "toc_truncated": toc_truncated,
        "description_chars": len(description),
        "keywords_available": len(keyword_rows),
        "keywords_used": len(keywords),
        "concepts_available": len(concept_rows),
        "concepts_used": len(concepts),
        "genre_group": group,
        "classification": scope.get("classification"),
    }
    return payload, audit


# ---------------------------------------------------------------------------
# 위키 보강: 기존 입력에 위키가 없고, v3.2 와 같은 캐시(data/enrichment/wikipedia)에
# 확인된(success) 문서가 있으면 v3.2 와 똑같은 전처리(01_prepare → prepare_wiki_paragraphs)로 붙인다.
WIKI_CACHE = Path(__file__).resolve().parents[2] / "data/enrichment/wikipedia"


def wiki_from_cache(content_id: int) -> dict | None:
    import importlib
    import json as _json
    import tempfile
    from types import SimpleNamespace

    path = WIKI_CACHE / f"context_{content_id}.json"
    if not path.exists():
        return None
    try:
        ctx = _json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None
    if (ctx.get("wikipedia") or {}).get("status") != "success":
        return None
    prepare_module = importlib.import_module("build_relations.exploration.01_prepare")
    from build_relations.enrichment_v2.input_builder_v32 import prepare_wiki_paragraphs
    with tempfile.TemporaryDirectory() as tmp:
        opts = SimpleNamespace(context_dir=WIKI_CACHE, output_dir=Path(tmp), refresh_links=True,
                               allow_unlinked=[], wiki_max_chars=None)
        prepare_module.prepare_one(content_id, opts)
        legacy = _json.loads((Path(tmp) / f"input_{content_id}.json").read_text(encoding="utf-8"))
    seen: set = set()
    return {
        "wiki_paragraphs": prepare_wiki_paragraphs(legacy.get("wiki_paragraphs", []), seen, direct=True),
        "wiki_reference_paragraphs": prepare_wiki_paragraphs(legacy.get("wiki_reference_paragraphs", []), seen, direct=False),
        "known_items": legacy.get("known_items") or [],
    }


def source_texts(payload: dict) -> dict[str, str]:
    """직접 근거로 허용되는 원문: source id -> text."""
    sources = {}
    if payload.get("description"):
        sources["description"] = payload["description"]
    if payload.get("table_of_contents"):
        sources["table_of_contents"] = payload["table_of_contents"]
    for p in (payload.get("wiki_paragraphs") or []) + (payload.get("other_edition_descriptions") or []):
        if p.get("source_id") and p.get("text"):
            sources[p["source_id"]] = p["text"]
    return sources
