
"""
Korean rule-based explanation generation.

- Korean topic particle handling
- Multiple relation aggregation
- Grounded explanation templates
- Stable fact and evidence references
- No LLM calls
- No database access
"""

from service.rag.config import MAX_EXPLANATION_CHARS


RULE_BASED_VERSION = "rule-based-v3"


# =========================================================
# 1. Configuration
# =========================================================

ROLE_PRIORITY = {
    "original_story": 0,
    "represents_work": 1,
    "original_author": 2,
    "author": 3,
    "director": 4,
    "screenwriter": 5,
    "cast": 6,
    "genre": 7,
}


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
        f"Unsupported fallback role: {role}"
    )


# =========================================================
# 4. Multiple relation description
# =========================================================

def describe_combined_facts(facts, nodes):

    if len(facts) != 2:

        return None

    first, second = facts

    # Combine only relations involving the same
    # content and the same entity.
    if (
        first["content"] != second["content"]
        or first["entity"] != second["entity"]
    ):

        return None

    roles = [
        first["role"],
        second["role"],
    ]

    if not all(
        role in PERSON_ROLE_LABELS
        for role in roles
    ):

        return None

    if roles[0] == roles[1]:

        return None

    content_label = format_content(
        nodes[first["content"]]
    )

    entity_label = clean_label(
        nodes[first["entity"]]["label"]
    )

    entity_subject = with_topic_particle(
        entity_label
    )

    first_role = PERSON_ROLE_LABELS[
        roles[0]
    ]

    second_role = PERSON_ROLE_LABELS[
        roles[1]
    ]

    return (
        f"{entity_subject} "
        f"{content_label}의 "
        f"{first_role}이자 "
        f"{second_role}입니다."
    )


# =========================================================
# 5. Candidate explanation
# =========================================================

def build_candidate_explanation(
    candidate,
    nodes,
    path_relations=(),
):

    facts = sorted(
        candidate["relation"]["facts"],
        key=lambda fact: (
            ROLE_PRIORITY.get(
                fact["role"],
                999,
            ),
            fact["ref"],
        ),
    )

    if not facts:

        raise ValueError(
            "Candidate has no relation facts"
        )

    selected_facts = facts[:2]

    combined = describe_combined_facts(
        selected_facts,
        nodes,
    )

    if (
        combined
        and len(combined) <= MAX_EXPLANATION_CHARS
    ):

        explanation = combined

        used_facts = selected_facts

    else:

        sentences = []

        used_facts = []

        for fact in selected_facts:

            sentence = describe_fact(
                fact,
                nodes,
            )

            proposed = " ".join(
                sentences + [sentence]
            )

            if len(proposed) > MAX_EXPLANATION_CHARS:

                continue

            sentences.append(sentence)

            used_facts.append(fact)

        if sentences:

            explanation = " ".join(
                sentences
            )

        else:

            fact = facts[0]

            explanation = (
                "현재 노드와 후보는 "
                f"{fact['role_label']} "
                "관계로 연결됩니다."
            )

            used_facts = [fact]

    # Add the immediately preceding grounded relation when it fits.
    if path_relations:
        previous = sorted(path_relations[-1]["facts"], key=lambda f: (ROLE_PRIORITY.get(f["role"], 999), f["ref"]))[0]
        prefix = describe_fact(previous, nodes)
        direct_fact = used_facts[0]
        # The same WORK links a screen adaptation and its original book.
        if {previous["role"], direct_fact["role"]} == {"original_story", "represents_work"} and previous["entity"] == direct_fact["entity"]:
            original = previous if previous["role"] == "original_story" else direct_fact
            book = direct_fact if direct_fact["role"] == "represents_work" else previous
            screen_label = format_content(nodes[original["content"]])
            book_label = format_content(nodes[book["content"]])
            combined_path = f"{book_label}: {screen_label}의 원작입니다."
            if len(combined_path) <= MAX_EXPLANATION_CHARS:
                explanation = combined_path
                used_facts = [previous, direct_fact]
                prefix = None
        # Keep at most two sentences and always retain the direct fact.
        direct = describe_fact(used_facts[0], nodes)
        if prefix and len(used_facts) == 1 and len(prefix + " " + direct) <= MAX_EXPLANATION_CHARS:
            explanation = prefix + " " + direct
            used_facts = [previous, used_facts[0]]

    fact_refs = [
        fact["ref"]
        for fact in used_facts
    ]

    evidence_refs = list(
        dict.fromkeys(
            evidence["ref"]
            for fact in used_facts
            for evidence in fact.get(
                "evidence",
                [],
            )
        )
    )

    return {
        "candidate_ref": candidate["candidate_ref"],
        "explanation": explanation,
        "fact_refs": fact_refs,
        "evidence_refs": evidence_refs,
    }


# =========================================================
# 6. Batch generation
# =========================================================

def build_rule_based_explanations(
    context_bundle,
):

    context = context_bundle["context"]

    nodes = {
        node["ref"]: node
        for node in context["nodes"]
    }

    return [
        build_candidate_explanation(
            candidate,
            nodes,
            context.get("path_relations", []),
        )
        for candidate in context["candidates"]
    ]
