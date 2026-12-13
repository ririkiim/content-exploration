"""도서 토픽 v2 검증기 (book-topic-v4).

토픽마다 status 를 정한다.
- PASSED: 구조와 근거가 유효하다.
- PASSED_SUPPORT_ONLY: keyword_supported 토픽으로 규칙을 지켰다 (관계 구축 시 EXPANSION 까지만).
- HELD: 근거나 규칙 위반으로 보류한다 (reasons 기록).
응답 전체가 형식에 맞지 않으면 ValueError 를 낸다.
"""

from __future__ import annotations

import re
import unicodedata

from .input_builder import source_texts

VALIDATOR_VERSION = "book-topic-validator-v4.1"

FACETS = {"core_theme", "motif", "event", "setting", "extrinsic"}
KINDS = {"theme", "social_issue", "human_experience"}
SALIENCE = {"central", "major", "minor"}
LEVELS = {"explicit", "inferred", "keyword_supported"}
CONFIDENCE = {"high", "medium"}
EXTRINSIC_KINDS = {"adaptation", "award", "series", "author", "format", "other"}
TOPIC_FIELDS = {
    "name", "facet", "kind", "salience", "context", "direct_evidence",
    "keyword_support", "concept_support", "anchor_concepts", "evidence_level", "confidence",
}
MAX_TOPICS = {"FICTION": 8, "ORIGINAL": 8, "POETRY": 5, "ESSAY": 6, "CRITICISM": 5, "NONFICTION": 8}
NO_EVENT = {"POETRY", "CRITICISM"}
BROAD_NAMES = {"사랑", "인생", "성장", "인간", "삶", "운명", "죽음", "가족", "행복", "자유"}


def norm(text: str) -> str:
    text = unicodedata.normalize("NFC", str(text or ""))
    return " ".join(text.casefold().split())


def proper_noun_tokens(payload: dict) -> set[str]:
    """이름에 들어가면 안 되는 고유 표현: 제목 핵심부 전체, 기여자명.

    v4.0 은 제목의 개별 단어(예: 노예, 동화, 게임)까지 막아 일반 명사를 오탐했다.
    v4.1 은 제목 핵심부 전체 문자열(공백 제거 3자 이상)만 막는다.
    """
    tokens = set()
    title = re.split(r"[=:/(\[]", payload.get("title") or "")[0]
    core = norm(re.sub(r"\s+", "", title))
    if len(core) >= 3:
        tokens.add(core)
    for c in payload.get("contributors") or []:
        name = norm(c.get("name"))
        if len(name) >= 2:
            tokens.add(name)
    return tokens


def check_quote(sources: dict, source: str, quote: str) -> str | None:
    if source not in sources:
        return "unknown_evidence_source"
    if not isinstance(quote, str) or len(quote.strip()) < 2:
        return "quote_too_short"
    if quote in sources[source]:
        return None
    if norm(quote) in norm(sources[source]):
        return "normalized_match_only"
    return "quote_not_found"


def validate_response(response: dict, payload: dict) -> dict:
    if not isinstance(response, dict):
        raise ValueError("응답이 객체가 아님")
    for key in ("topics", "historical_settings", "extrinsic_info"):
        if not isinstance(response.get(key), list):
            raise ValueError(f"{key} 배열 없음")
    if response.get("content_id") != payload["content_id"]:
        raise ValueError("content_id 불일치")

    sources = source_texts(payload)
    n_keywords = len(payload.get("source_keywords") or [])
    n_concepts = len(payload.get("dictionary_concepts") or [])
    banned = proper_noun_tokens(payload)
    group = payload.get("genre_group")

    topics, response_flags = [], []
    names_seen = set()
    central = support_only = 0

    for index, t in enumerate(response["topics"]):
        reasons, flags = [], []
        if not isinstance(t, dict):
            topics.append({"index": index, "status": "HELD", "reasons": ["invalid_topic"], "raw": t})
            continue
        extra = set(t) - TOPIC_FIELDS
        missing = TOPIC_FIELDS - set(t)
        if missing:
            reasons.append("missing_fields:" + ",".join(sorted(missing)))
        if extra:
            flags.append("extra_fields:" + ",".join(sorted(extra)))

        name = str(t.get("name") or "").strip()
        if not name:
            reasons.append("empty_name")
        if norm(name) in names_seen:
            reasons.append("duplicate_name")
        names_seen.add(norm(name))
        if norm(name) in BROAD_NAMES:
            reasons.append("too_broad_name")
        compact = norm(re.sub(r"\s+", "", name))
        hit = [b for b in banned if b and b in compact]
        if hit:
            reasons.append("proper_noun_in_name:" + ",".join(sorted(hit)))

        facet, kind, sal = t.get("facet"), t.get("kind"), t.get("salience")
        level, conf = t.get("evidence_level"), t.get("confidence")
        if facet not in FACETS:
            reasons.append("invalid_facet")
        if facet == "extrinsic":
            reasons.append("extrinsic_in_topics")
        if facet == "event" and group in NO_EVENT:
            reasons.append("event_not_allowed_for_group")
        if kind not in KINDS:
            reasons.append("invalid_kind")
        if sal not in SALIENCE:
            reasons.append("invalid_salience")
        if facet == "event" and sal == "central":
            reasons.append("central_event")
        if level not in LEVELS:
            reasons.append("invalid_evidence_level")
        if conf not in CONFIDENCE:
            reasons.append("invalid_confidence")
        if not str(t.get("context") or "").strip():
            reasons.append("empty_context")

        ks = t.get("keyword_support") or []
        cs = t.get("concept_support") or []
        if not all(isinstance(x, int) and 1 <= x <= n_keywords for x in ks):
            reasons.append("invalid_keyword_id")
        if not all(isinstance(x, int) and 1 <= x <= n_concepts for x in cs):
            reasons.append("invalid_concept_id")
        anchors = t.get("anchor_concepts") or []
        if not isinstance(anchors, list) or len(anchors) > 4:
            reasons.append("invalid_anchor_concepts")

        evidence = t.get("direct_evidence") or []
        valid_evidence = 0
        for e in evidence if isinstance(evidence, list) else []:
            if not isinstance(e, dict):
                reasons.append("invalid_evidence_format")
                continue
            problem = check_quote(sources, e.get("source"), e.get("quote"))
            if problem is None:
                valid_evidence += 1
                if e.get("source") == "table_of_contents":
                    flags.append("toc_evidence")
            elif problem == "normalized_match_only":
                flags.append(problem)
                reasons.append("exact_quote_required")
            else:
                reasons.append(problem)

        status = "PASSED"
        if level == "keyword_supported":
            if evidence:
                reasons.append("support_only_with_direct_evidence")
            if len(ks) + len(cs) < 2:
                reasons.append("support_only_needs_two_supports")
            if sal == "central":
                reasons.append("support_only_central")
            if conf != "medium":
                reasons.append("support_only_confidence")
            status = "PASSED_SUPPORT_ONLY"
            support_only += 1
        elif valid_evidence == 0:
            reasons.append("no_valid_direct_evidence")
        if sal == "central":
            central += 1

        if reasons:
            status = "HELD"
        topics.append({
            "index": index, "status": status, "reasons": reasons, "flags": flags,
            "valid_direct_evidence": valid_evidence, "topic": t,
        })

    if central > 3:
        response_flags.append("too_many_central")
    if support_only > 2:
        response_flags.append("too_many_support_only")
    if len(response["topics"]) > MAX_TOPICS.get(group, 8):
        response_flags.append("too_many_topics")

    settings = []
    for s in response["historical_settings"]:
        problem = None
        if not isinstance(s, dict):
            problem = "invalid_setting"
        else:
            problem = check_quote(sources, s.get("evidence_source"), s.get("evidence_quote"))
            if problem is None and str(s.get("label") or "") not in s.get("evidence_quote", ""):
                problem = "label_not_in_quote"
            if problem is None and s.get("role") not in ("setting", "subject"):
                problem = "invalid_role"
            if (problem is None and s.get("evidence_source") == "table_of_contents"
                    and s.get("role") != "subject"):
                problem = "toc_setting_role"
        settings.append({"setting": s, "status": "PASSED" if problem is None else "HELD", "reason": problem})

    extrinsic = [
        {"info": x, "status": "PASSED" if isinstance(x, dict) and x.get("kind") in EXTRINSIC_KINDS else "HELD"}
        for x in response["extrinsic_info"]
    ]

    passed = [t for t in topics if t["status"] != "HELD"]
    return {
        "validator_version": VALIDATOR_VERSION,
        "content_id": payload["content_id"],
        "n_topics": len(topics),
        "n_passed": sum(t["status"] == "PASSED" for t in topics),
        "n_support_only": sum(t["status"] == "PASSED_SUPPORT_ONLY" for t in topics),
        "n_held": len(topics) - len(passed),
        "response_flags": response_flags,
        "topics": topics,
        "historical_settings": settings,
        "extrinsic_info": extrinsic,
    }
