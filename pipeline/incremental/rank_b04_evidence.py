# B04 ranking policy: score pairs from evidence, demote common-anchor hubs (gt50_keep2_core) and assign serving tiers.

import math
import re
from collections import Counter, defaultdict

POLICY = "b04-evidence-ranking-v1"
SERVING_POLICY = "b04-primary-expansion-v1"

WEAK_PATTERN = re.compile(
    r"제시되지 않|제시되어 있지 않|확인되지 않|"
    r"확인할 수 없|설명되지 않|서술되지 않|"
    r"나타나지 않|정보가 부족|판단하기 어렵|"
    r"알 수 없|(제목|부제|목차)만으로|개별 시의? 내용"
)

# Common-anchor demotion (gt50_keep2_core). A PRIMARY pair with a negative
# cross-encoder score whose shared evidence is only common (used by more than
# MAX_DF works) moves to EXPLORATION. Kept: two or more independent pieces of
# shared evidence, or both topics central to their works. Off until
# configure_hub_demotion() is called.
HUB_POLICY = "b04-common-anchor-demotion-v1:gt50_keep2_core"
HUB = None


def _compact(s):
    return re.sub(r"\s+", "", s or "").casefold()


def configure_hub_demotion(population, concept_labels, central_topics, max_df=50):
    global HUB
    HUB = {
        "population": population,
        "labels": dict(concept_labels),
        "central": set(map(int, central_topics)),
        "max_df": max_df,
    }


def hub_keeps(candidate, idf):
    a, b = pair_key(candidate)
    if a in HUB["central"] and b in HUB["central"]:
        return True
    anchors = [x for x in candidate["shared_anchors"] if x != "시 필사"]
    names = {_compact(x) for x in anchors}
    weights = [idf["anchors"].get(x, 0) for x in anchors]
    for c in candidate["shared_b03_concepts"]:
        if _compact(HUB["labels"].get(c)) in names:
            continue
        weights.append(idf["concepts"].get(c, 0))
    if len(weights) >= 2:
        return True
    n = HUB["population"]
    return any((n + 1) ** (1 - w) - 1 <= HUB["max_df"] for w in weights)


def pair_key(r):
    return int(r["topic_a"]), int(r["topic_b"])

def normalized_idf(population, df):
    return math.log(
        (population + 1) / (df + 1)
    ) / math.log(population + 1)

def build_features(candidate, score, idf):
    a, b = pair_key(candidate)

    anchors = candidate["shared_anchors"]
    concepts = candidate["shared_b03_concepts"]

    anchor_idf = max(
        (idf["anchors"].get(x, 0)
         for x in anchors if x != "시 필사"),
        default=0
    )

    concept_idf = max(
        (idf["concepts"].get(x, 0) for x in concepts),
        default=0
    )

    weak_a = bool(WEAK_PATTERN.search(candidate["context_a"]))
    weak_b = bool(WEAK_PATTERN.search(candidate["context_b"]))

    weak = weak_a or weak_b
    ce = float(score["cross_encoder_score"])
    gap = float(score["directional_difference"])

    assert math.isfinite(ce) and ce > -3
    assert math.isfinite(gap) and gap >= 0

    if weak_a and weak_b:
        tier = "HOLD"
    elif not weak and gap < 3 and (
        ce >= 0 or anchors or concepts
    ):
        tier = "PRIMARY"
    else:
        tier = "EXPLORATION"

    if (
        HUB is not None and tier == "PRIMARY" and ce < 0
        and not hub_keeps(candidate, idf)
    ):
        tier = "EXPLORATION"

    return {
        "topic_a": a,
        "topic_b": b,
        "tier": tier,
        "ce_score": ce,
        "directional_difference": gap,
        "anchor_idf": anchor_idf,
        "concept_idf": concept_idf,
        "evidence_idf": max(anchor_idf, concept_idf),
        "weak_context": weak
    }

def rank_edges(eligible, idf):
    # eligible: (candidate, score)
    eligible = list(eligible)
    degree = Counter(
        t for candidate, _ in eligible
        for t in pair_key(candidate)
    )
    max_degree = max(degree.values(), default=1)

    groups = defaultdict(list)
    features = {}

    for candidate, score in eligible:
        f = build_features(candidate, score, idf)
        key = pair_key(candidate)
        assert key not in features
        features[key] = f

        if f["tier"] == "HOLD":
            continue

        for a, b in (("a", "b"), ("b", "a")):
            source = int(candidate[f"topic_{a}"])
            target = int(candidate[f"topic_{b}"])

            hub = (
                0.75 * math.log1p(degree[target])
                / math.log1p(max_degree)
            )

            ranking = (
                f["ce_score"]
                + 1.5 * f["evidence_idf"]
                - 0.25 * f["directional_difference"]
                - hub
                - 0.75 * int(f["weak_context"])
            )

            row = {
                "ce_score": f["ce_score"],
                "evidence_idf": f["evidence_idf"],
                "hub_penalty": hub,
                "directional_difference": f["directional_difference"],
                "ranking_score": ranking,
                "tier": f["tier"],
                "candidate_origin": candidate.get(
                    "candidate_origin", "CURRENT"
                ),
                "relation_accepted": False,
                "service_activated": False
            }

            for label, side in (("source", a), ("target", b)):
                for dst, src in (
                    ("topic_id", "topic"),
                    ("content_id", "content"),
                    ("title", "title"),
                    ("context", "context"),
                    ("content_type", "content_type")
                ):
                    row[f"{label}_{dst}"] = candidate[f"{src}_{side}"]

            groups[source].append(row)

    selected = []

    for source in sorted(groups):
        ordered = sorted(groups[source], key=lambda r: (
            r["tier"] != "PRIMARY",
            -r["ranking_score"],
            r["target_content_id"],
            r["target_topic_id"]
        ))

        used = set()

        for row in ordered:
            target = row["target_content_id"]
            if target in used:
                continue
            used.add(target)
            row["source_topic_rank"] = len(used)
            selected.append(row)
            if len(used) == 5:
                break

    return features, selected

def apply_serving_policy(selected, features):
    result = []

    for row in selected:
        key = tuple(sorted((
            row["source_topic_id"],
            row["target_topic_id"]
        )))
        f = features[key]

        if row["tier"] == "PRIMARY":
            tier = "PRIMARY"
        elif (
            row["ce_score"] >= -2.5
            and row["directional_difference"] < 3
            and not f["weak_context"]
            and row["ranking_score"] >= -3
        ):
            tier = "EXPANSION"
        else:
            tier = "INACTIVE"

        result.append({
            **row,
            "proposed_serving_tier": tier,
            "serving_policy_version": SERVING_POLICY,
            "quality_gate_passed": False
        })

    return result
