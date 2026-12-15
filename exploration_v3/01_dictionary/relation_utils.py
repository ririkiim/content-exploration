def normalize_relation(a, b, label):
    if label == "BROADER":
        return b, a, "BROADER"

    if label == "NARROWER":
        return a, b, "BROADER"

    if label == "PART_OF":
        return a, b, "PART_OF"

    if label == "HAS_PART":
        return b, a, "PART_OF"

    if label in {"SAME", "SIMILAR", "RELATED"}:
        return None, None, label

    raise ValueError(f"Unknown label: {label}")