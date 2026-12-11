"""Single-request LLM transport and strict JSON helpers."""
import os
import sqlite3
from pathlib import Path
from contextlib import closing
from service.rag.config import API_URL, MODEL_NAME, API_TIMEOUT_SECONDS


class CallBudgetError(RuntimeError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def reserve_api_call():
    """Persist a reservation before sending; never refund uncertain calls."""
    raw = os.getenv("RAG_MAX_API_CALLS")
    if raw is None:
        return  # Existing local development behavior.
    try:
        limit = int(raw)
        if limit < 0:
            raise ValueError
        path = Path(os.environ["RAG_CALL_BUDGET_DB"])
        if not path.is_absolute():
            raise ValueError
        with closing(sqlite3.connect(path, timeout=5)) as conn:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("CREATE TABLE IF NOT EXISTS budget (id INTEGER PRIMARY KEY CHECK(id=1), used INTEGER NOT NULL CHECK(used>=0))")
                conn.execute("INSERT OR IGNORE INTO budget VALUES (1, 0)")
                changed = conn.execute("UPDATE budget SET used=used+1 WHERE id=1 AND used < ?", (limit,)).rowcount
                if changed != 1:
                    raise CallBudgetError("generation_budget_exhausted")
    except (OSError, sqlite3.Error, ValueError, KeyError, OverflowError) as exc:
        raise CallBudgetError("generation_budget_unavailable") from exc


class ResponseValidationError(ValueError):

    pass


def reject_duplicate_keys(pairs):

    result = {}

    for key, value in pairs:

        if key in result:

            raise ResponseValidationError(
                "Duplicate JSON object key"
            )

        result[key] = value

    return result


def reject_json_constant(value):

    raise ResponseValidationError(
        f"Invalid JSON constant: {value}"
    )


def request_model(
    client,
    prompt,
    api_key,
):

    reserve_api_call()

    response = client.post(
        API_URL,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json={
            "model": MODEL_NAME,
            "messages": [
                {
                    "role": "user",
                    "content": prompt,
                }
            ],
            "stream": False,
        },
        timeout=API_TIMEOUT_SECONDS,
        follow_redirects=False,
    )

    response.raise_for_status()

    try:

        result = response.json()

        answer = result[
            "choices"
        ][0]["message"]["content"]

    except (
        ValueError,
        KeyError,
        IndexError,
        TypeError,
    ) as exc:

        raise ResponseValidationError(
            "Invalid API response structure"
        ) from exc

    model = result.get("model")

    if not isinstance(model, str) or not model.strip():

        model = MODEL_NAME

    usage = result.get("usage")

    if not isinstance(usage, dict):

        usage = {}

    normalized_usage = {}

    for key in (
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
    ):

        value = usage.get(key)

        normalized_usage[key] = (
            value
            if (
                isinstance(value, int)
                and not isinstance(value, bool)
                and value >= 0
            )
            else None
        )

    return answer, model, normalized_usage
