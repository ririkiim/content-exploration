"""Shared text normalization and deterministic JSON serialization."""
import html
import json

def clean_text(value, max_chars=None):

    if value is None:
        return None

    text = " ".join(
        html.unescape(str(value)).split()
    )

    if not text:
        return None

    if max_chars is not None:

        if max_chars <= 0:
            return None

        if len(text) > max_chars:
            text = (
                text[:max_chars - 1].rstrip()
                + "…"
            )

    return text


def serialize_context(context):

    return json.dumps(
        context,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    )
