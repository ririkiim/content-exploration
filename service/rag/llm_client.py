"""Single-request LLM transport and strict JSON helpers."""
from service.rag.config import API_URL, MODEL_NAME, API_TIMEOUT_SECONDS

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
