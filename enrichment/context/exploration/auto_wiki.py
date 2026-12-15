# Match a work to Wikidata/Wikipedia and cache its context; ambiguous matches are left unlinked.

import json
import re
from ..wikidata.repository import load_content
from ..wikidata.matching import match_content
from ..wikidata.enrichment import collect_wikidata
from ..wikipedia.wikipedia_client import fetch_wikipedia, WIKIPEDIA_API
from ..wikidata.client import request_json
from .identity import normalize


MATCH_POLICY_VERSION = "wiki-match-v2"


def screen_title_forms(value):
    """제목과 명시적으로 구분된 부제 표현을 비교한다."""

    raw = str(value or "").strip()

    if not raw:
        return set()

    forms = {raw}

    # 제목 끝의 괄호 표현 제거
    core = re.sub(
        r"\s*[（(][^()（）]*[）)]$",
        "",
        raw,
    ).strip()

    if core:
        forms.add(core)

    # 공백이 제거되기 전에 부제 분리
    for item in list(forms):

        parts = re.split(
            r"\s*[:：]\s*|\s+[-–—]\s+",
            item,
            maxsplit=1,
        )

        if len(parts) > 1 and parts[0].strip():
            forms.add(parts[0].strip())

    # 마지막에 정규화
    return {
        normalized
        for item in forms
        if (normalized := normalize(item))
    }


def has_subtitle_match(content, row):
    """제목의 앞부분이 정확히 일치하는지 확인한다."""

    expected = set()

    for value in (
        content.get("title"),
        content.get("original_title"),
    ):
        expected.update(screen_title_forms(value))

    actual = set()

    for value in [
        row.get("title"),
        *row.get("title_names", []),
    ]:
        actual.update(screen_title_forms(value))

    return bool(expected & actual)


def select_qid(content, result):

    result["match_policy_version"] = MATCH_POLICY_VERSION
    result["selection_rule"] = None

    qid = result.get("candidate_qid")

    if not qid:
        return None

    # 복수 후보 자동 승인 금지
    if set(result.get("eligible_qids", [])) != {qid}:
        return None

    rows = [
        c for c in result.get("candidates", [])
        if c["qid"] == qid
    ]

    kind = content["content_type"]
    method = result.get("method")

    allowed_types = {
        "movie": {"Q11424"},
        "tv": {"Q5398426"},
        "book": {"Q571", "Q7725634", "Q8261"},
    }

    for row in rows:

        types = {
            t["qid"]
            for t in row.get("types", [])
        }

        # 작품 유형 검증
        type_ok = bool(
            types & allowed_types.get(kind, set())
        )

        if not type_ok:
            continue

        title_ok = bool(row.get("title_match"))

        author_ok = (
            bool(row.get("author_match"))
            if kind == "book"
            else True
        )

        years = {
            int(m.group(1))
            for v in row.get("publication_dates", [])
            if (m := re.match(r"\+(\d{4})-", v))
        }

        release_year = content.get("release_year")

        year_ok = (
            kind == "book"
            or not years
            or not release_year
            or release_year in years
        )

        # TMDb 외부 ID 실제 일치 확인
        external_id_match = False

        if kind in {"movie", "tv"} and method == "tmdb":

            source = {
                "movie": "tmdb_movie",
                "tv": "tmdb_tv",
            }[kind]

            db_ids = {
                str(v)
                for v in content.get(
                    "sources", {}
                ).get(source, [])
            }

            wd_ids = {
                str(v)
                for v in row.get(
                    "external_ids", {}
                ).get(source, [])
            }

            external_id_match = (
                len(db_ids) == 1
                and db_ids == wd_ids
            )

            # 실제 ID 불일치 또는 복수 ID는 보류
            if not external_id_match:
                continue

        # M1: 기존 엄격한 매칭 규칙
        if title_ok and author_ok and year_ok:

            result["selection_rule"] = "M1_STRICT"

            return qid

        # M2/M3는 외부 ID가 실제로 일치할 때만 허용
        if not external_id_match:
            continue

        # M2: 부제 차이 허용
        if (
            not title_ok
            and year_ok
            and has_subtitle_match(content, row)
        ):

            result["selection_rule"] = "M2_SUBTITLE"

            return qid

        # M3: 연도 차이 최대 1년 허용
        if (
            title_ok
            and release_year
            and years
            and min(
                abs(release_year - year)
                for year in years
            ) <= 1
        ):

            result["selection_rule"] = "M3_YEAR_TOLERANCE"

            return qid

    return None


def validate_page(content, wd, page):
    """기존/신규 문서 모두 동일 기준으로 확인한다. 실패 시 사용을 보류한다."""
    if page.get("status") != "success":
        return {"accepted": False, "reason": page.get("status", "not_collected")}
    qid = wd.get("qid")
    page_qid = page.get("page_qid")
    if page_qid and page_qid != qid:
        return {"accepted": False, "reason": "qid_mismatch"}
    title = page.get("title", "")
    core = re.sub(r"\s*\([^)]*\)$", "", title)
    if page_qid and qid == page_qid:
        return {"accepted": True, "reason": "qid_match"}
    if qid and title == wd.get("kowiki_title") and normalize(wd.get("label", "")) == normalize(content["title"]):
        return {"accepted": True, "reason": "wikidata_sitelink_match"}
    if normalize(core) != normalize(content["title"]):
        return {"accepted": False, "reason": "title_mismatch"}
    intro = page.get("text", "").split("\n\n")[0]
    if content["content_type"] == "book" and not page_qid:
        authors = content.get("authors", [])
        if (authors and any(author in intro for author in authors)
                and any(word in intro for word in ("소설", "시집", "수필집", "저서", "책이다"))
                and not re.search(r"(?:영화|드라마)(?:이다|다)", intro)):
            return {"accepted": True, "reason": "title_author_book_kind_match",
                    "review_note": "문서 QID는 없으며 제목·저자·도서 유형을 코드로 대조함"}
    return {"accepted": False, "reason": "insufficient_identity_evidence"}


def find_unlinked_book(content, qid):
    search = request_json(WIKIPEDIA_API, {"action": "query", "format": "json", "list": "search",
        "srsearch": content["title"], "srlimit": 5, "srnamespace": 0})
    matches = []
    for candidate in search.get("query", {}).get("search", []):
        title = candidate["title"]
        core = re.sub(r"\s*\([^)]*\)$", "", title)
        if normalize(core) != normalize(content["title"]):
            continue
        page = fetch_wikipedia(title, expected_qid=qid)
        decision = validate_page(content, {"qid": qid}, page)
        if decision["accepted"]:
            page.update(selection_method="search_identity_rules", identity_selection_basis=decision["reason"])
            matches.append(page)
    return matches[0] if len(matches) == 1 else {"status": "ambiguous" if matches else "not_found", "reason": "한국어 문서의 제목·저자·유형 확인 실패 또는 복수 후보"}


def ensure_context(cid, context_dir):
    path = context_dir / f"context_{cid}.json"
    content = load_content(cid)
    if path.exists():
        cached = json.loads(path.read_text(encoding="utf-8"))
        if cached.get("content", {}).get("content_id") == cid and cached.get("wikipedia", {}).get("status") == "success":
            decision = validate_page(content, cached.get("wikidata", {}), cached["wikipedia"])
            if decision["accepted"]:
                return {"status": "cached", "path": str(path), "identity_decision": decision}
    payload = {"content": content, "wikidata": {}, "wikipedia": {"status": "not_collected"}}
    try:
        result = match_content(content)
        payload["matching_result"] = result
        qid = select_qid(content, result)
        if not qid:
            payload["wikipedia"] = {"status": "match_unconfirmed", "match_status": result["status"], "reason": "단일 작품의 제목·유형·저자·연도를 확인하지 못함"}
        else:
            payload["wikidata"] = collect_wikidata(qid)
            payload["match"] = {
                "qid": qid,
                "method": result["method"],
                "selection": "code_checked",
                "selection_rule": result.get("selection_rule"),
                "match_policy_version": MATCH_POLICY_VERSION,
            }
            title = payload["wikidata"].get("kowiki_title")
            page = fetch_wikipedia(title, expected_qid=qid)
            page["selection_method"] = "wikidata_sitelink"
            if not title and content["content_type"] == "book":
                page = find_unlinked_book(content, qid)
            decision = validate_page(content, payload["wikidata"], page)
            page["identity_decision"] = decision
            if page.get("status") == "success" and not decision["accepted"]:
                page["collection_status"] = "success"
                page["status"] = "identity_unconfirmed"
            payload["wikipedia"] = page
    except Exception as error:
        payload["wikipedia"] = {"status": "lookup_failed", "error": f"{type(error).__name__}: {error}"}
    context_dir.mkdir(parents=True, exist_ok=True)
    from uuid import uuid4

    temp_path = path.with_name(
        f".{path.name}.{uuid4().hex}.tmp"
    )

    try:
        temp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)
    return {"status": payload["wikipedia"]["status"], "path": str(path)}
