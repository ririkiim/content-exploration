
"""
Korean rule-based explanation generation.

- Korean topic particle handling
- Multiple relation aggregation
- Grounded explanation templates
- Stable fact and evidence references
- No LLM calls
- No database access
"""

CONTENT_TYPE_LABELS = {
    "movie": "영화",
    "tv": "드라마",
    "book": "도서",
}


PERSON_ROLE_LABELS = {
    "cast": "출연 배우",
    "director": "감독",
    "screenwriter": "각본가",
    "author": "저자",
    "original_author": "원작자",
}


# =========================================================
# 2. Korean text handling
# =========================================================

def clean_label(value):

    text = " ".join(str(value).split())


    return text.strip()


def topic_particle(text):

    """
    Return 은 or 는 according to the last pronounced
    character.

    Ignore trailing punctuation and quotation marks.

    For unknown foreign-language pronunciations,
    return the neutral fallback 은(는).
    """

    text = str(text).strip()

    for char in reversed(text):

        code = ord(char)

        # Hangul syllables
        if 0xAC00 <= code <= 0xD7A3:

            has_batchim = (
                (code - 0xAC00) % 28 != 0
            )

            return "은" if has_batchim else "는"

        # Korean pronunciation of Arabic numerals
        if char in "0123456789":

            return (
                "은"
                if char in "013678"
                else "는"
            )

        # Do not infer pronunciation of foreign names.
        if char.isalnum():

            return "은(는)"

        # Skip quotation marks, spaces and punctuation.

    return "은(는)"


def with_topic_particle(text):

    return text + topic_particle(text)


def format_content(node):

    content_type = CONTENT_TYPE_LABELS.get(
        node.get("content_type"),
        "콘텐츠",
    )

    label = clean_label(
        node["label"]
    )

    return f"{content_type} 《{label}》"


# =========================================================
# 3. Single relation description
# =========================================================

def describe_fact(fact, nodes):

    content = nodes[
        fact["content"]
    ]

    entity = nodes[
        fact["entity"]
    ]

    content_label = format_content(
        content
    )

    entity_label = clean_label(
        entity["label"]
    )

    content_subject = with_topic_particle(
        content_label
    )

    entity_subject = with_topic_particle(
        entity_label
    )

    role = fact["role"]

    if role == "cast":

        return (
            f"{entity_subject} "
            f"{content_label}에 출연한 배우입니다."
        )

    if role in PERSON_ROLE_LABELS:

        return (
            f"{entity_subject} "
            f"{content_label}의 "
            f"{PERSON_ROLE_LABELS[role]}입니다."
        )

    if role == "original_story":

        work_subject = with_topic_particle(
            f"《{entity_label}》"
        )

        original_type = fact.get("original_type") or "작품"
        return f"{work_subject} {content_label}의 원작 {original_type}입니다."

    if role == "represents_work":

        return (
            f"{content_subject} "
            f"작품 《{entity_label}》에 해당합니다."
        )

    if role == "genre":

        return (
            f"{content_subject} "
            f"{entity_label} 장르에 속합니다."
        )

    raise ValueError(
        f"Unsupported relation role: {role}"
    )
