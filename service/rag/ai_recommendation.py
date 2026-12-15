# AI discovery: ask the LLM for suggestions, parse strictly and resolve them to catalogue works.

import json
import unicodedata
from dataclasses import dataclass

from service.rag.ai_recommendation_prompt import (
    PROMPT_VERSION,
    RECOMMENDATION_MEDIA_TYPES,
    build_prompt,
)
RECOMMENDATION_YEAR_TOLERANCE = 1
CANDIDATE_THRESHOLD = 6
MAX_SUGGESTIONS = 3
MEDIA_TYPES = frozenset({"movie", "tv", "book"})


@dataclass(frozen=True)
class Suggestion:
    title: str
    content_type: str
    release_year: int
    reason: str


def should_offer(candidate_keys):
    return len(set(candidate_keys)) < CANDIDATE_THRESHOLD


def normalize_title(value):
    return " ".join(
        unicodedata.normalize(
            "NFKC", value or ""
        ).casefold().split()
    )


def reject_duplicate_keys(pairs):
    result = {}

    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value

    return result


def reject_constant(value):
    raise ValueError("Invalid JSON constant")




def parse_suggestions(raw):
    if not isinstance(raw, str):
        raise ValueError("Invalid response type")

    text = raw.strip()

    if len(text) > 12000:
        raise ValueError("Response too large")

    if text.startswith("```") and text.endswith("```"):
        lines = text.splitlines()
        if len(lines) < 3:
            raise ValueError("Invalid code fence")
        text = "\n".join(lines[1:-1])

    data = json.loads(
        text,
        object_pairs_hook=reject_duplicate_keys,
        parse_constant=reject_constant,
    )

    if not isinstance(data, dict):
        raise ValueError("Expected JSON object")

    items = data.get("recommendations")

    if not isinstance(items, list):
        raise ValueError("Expected recommendation list")

    if len(items) > MAX_SUGGESTIONS:
        raise ValueError("Too many recommendations")

    results = []
    seen = set()

    for item in items:
        if not isinstance(item, dict):
            continue

        title = item.get("title")
        media = item.get("content_type")
        year = item.get("release_year")
        reason = item.get("reason")

        if not isinstance(title, str):
            continue
        if not isinstance(media, str):
            continue
        if not isinstance(reason, str):
            continue
        if media not in MEDIA_TYPES:
            continue
        if type(year) is not int:
            continue
        if not 1000 <= year <= 2100:
            continue
        if not 0 < len(title.strip()) <= 100:
            continue
        if not 0 < len(reason.strip()) <= 300:
            continue

        identity = (
            normalize_title(title),
            media,
            year,
        )

        if identity in seen:
            continue

        seen.add(identity)

        results.append(
            Suggestion(
                title=title.strip(),
                content_type=media,
                release_year=year,
                reason=reason.strip(),
            )
        )

    return results


def resolve_recommendation(
    suggestions,
    lookup,
    excluded_keys=(),
):
    """Return one unambiguous catalogue-backed suggestion.

    lookup receives a Suggestion and returns normalized
    catalogue dictionaries. It must query eligible content
    only and must not truncate exact identity matches.
    """

    excluded = set(excluded_keys)

    for suggestion in suggestions:
        title = normalize_title(suggestion.title)
        matches = {}

        for row in lookup(suggestion):
            if row.get("content_type") != suggestion.content_type:
                continue

            if row.get("release_year") != suggestion.release_year:
                continue

            titles = {
                normalize_title(row.get("title")),
                normalize_title(row.get("original_title")),
            }

            if title not in titles:
                continue

            key = row.get("content_key")

            if not isinstance(key, str) or not key.startswith("content:"):
                continue

            matches[key] = row

        if len(matches) != 1:
            continue

        key, content = next(iter(matches.items()))

        if key in excluded:
            continue

        return {
            "source": "ai",
            "content": content,
            "reason": suggestion.reason,
            "start_new_exploration": True,
            "prompt_version": PROMPT_VERSION,
        }

    return None


def generate_suggestions(context, *, profile=None, client=None):
    """Generate suggestions using the existing RAG transport."""

    import httpx

    from service.rag.config import get_api_key
    from service.rag.llm_client import request_model
    from service.rag.personalization_context import (
        build_personalization_context,
    )

    personal = build_personalization_context(profile)
    interests = personal["context"]["interests"]

    prompt = build_prompt(context, interests)
    api_key = get_api_key()

    if client is None:
        with httpx.Client() as owned:
            answer, model, usage = request_model(
                owned, prompt, api_key
            )
    else:
        answer, model, usage = request_model(
            client, prompt, api_key
        )

    return {
        "suggestions": parse_suggestions(answer),
        "model": model,
        "usage": usage,
    }


def lookup_catalogue(conn, suggestion):
    """Reuse serving search; reject incomplete result sets."""

    from service.backend.content import search_contents

    result = search_contents(
        conn,
        q=suggestion.title,
        content_type=suggestion.content_type,
        limit=50,
        offset=0,
    )

    if result.has_more:
        return []

    return [
        item.model_dump()
        for item in result.items
    ]


def resolve_ai_recommendation(
    suggestions,
    lookup,
    excluded_keys=(),
):
    """Resolve one unambiguous work with bounded year tolerance."""

    from dataclasses import replace

    for suggestion in suggestions:

        if suggestion.content_type not in RECOMMENDATION_MEDIA_TYPES:
            continue

        expected_title = normalize_title(suggestion.title)

        matches = []

        for row in lookup(suggestion):

            if row.get("content_type") != suggestion.content_type:
                continue

            if expected_title not in {
                normalize_title(row.get("title")),
                normalize_title(row.get("original_title")),
            }:
                continue

            year = row.get("release_year")

            if type(year) is not int:
                continue

            if abs(
                year - suggestion.release_year
            ) > RECOMMENDATION_YEAR_TOLERANCE:
                continue

            matches.append(row)

        # Reject ambiguity before excluding visited works.
        if len(matches) != 1:
            continue

        row = matches[0]

        adjusted = replace(
            suggestion,
            release_year=row["release_year"],
        )

        result = resolve_recommendation(
            [adjusted],
            lambda _: [row],
            excluded_keys=excluded_keys,
        )

        if result is not None:
            return result

    return None
