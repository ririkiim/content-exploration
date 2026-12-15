import json
import re
import runpy
import unicodedata

from pathlib import Path
from collections import Counter, defaultdict
from datetime import datetime, timezone


BASE = Path("data/enrichment/era_enrichment")

OLD = BASE / "22_event_review_v1"
NEW = BASE / "25_setting_backfill_v1/review"
SCOPE = BASE / "21_event_review_scope_v1"

OUT = BASE / "26_final_event_relations_v1"

NEGATIVE_TAGS = {
    "WRONG_EVENT",
    "POLYSEMY",
    "BIBLIOGRAPHIC_NOISE",
}


def read_jsonl(path):
    return [
        json.loads(line)
        for line in path.read_text(
            encoding="utf-8"
        ).splitlines()
        if line.strip()
    ]


def write_json(name, data):
    path = OUT / name

    path.write_text(
        json.dumps(
            data,
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )


def write_jsonl(name, rows):
    path = OUT / name

    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(
                json.dumps(
                    row, ensure_ascii=False
                ) + "\n"
            )


def key(row):
    return (
        row["content_key"],
        row["proposed_code"],
    )


def pair_key(row):
    return (
        row["source_key"],
        row["era_code"],
    )


def unique_map(rows, key_fn):
    result = {}

    for row in rows:
        k = key_fn(row)

        assert k not in result, (
            "중복 키", k
        )

        result[k] = row

    return result


def load_reviews(root):
    index = unique_map(
        read_jsonl(root / "review_index.jsonl"),
        lambda r: r["review_id"]
    )

    judgments = []

    for path in sorted(
        (root / "luna/judgments").glob(
            "batch_*.json"
        )
    ):
        judgments.extend(
            json.loads(path.read_text())
        )

    judgments = unique_map(
        judgments,
        lambda r: r["review_id"]
    )

    assert set(index) == set(judgments)

    return {
        rid: {**meta, **judgments[rid]}
        for rid, meta in index.items()
    }


# ==================================================
# 1. 기존 DB 기준점
# ==================================================

module = runpy.run_path(
    "build_relations/era_enrichment/"
    "19_expand_event_context_candidates.py"
)

query = module["query"]


baseline_rows = query("""
SELECT row_to_json(p)::text
FROM serving_integration_v1.content_era_pair_v2 p
ORDER BY source_key, era_code;
""")

baseline = unique_map(
    baseline_rows,
    pair_key
)

eras = {
    row["era_code"]: row
    for row in query("""
        SELECT row_to_json(e)::text
        FROM serving_integration_v1.era_v2 e;
    """)
}

print("=== 기존 DB 기준점 ===")

print("전체:", len(baseline))

print("연관성 활성:", sum(
    bool(r["era_association_filter_eligible"])
    for r in baseline.values()
))

print("배경 활성:", sum(
    bool(r["setting_filter_eligible"])
    for r in baseline.values()
))

assert len(baseline) == 5500

assert sum(
    bool(r["era_association_filter_eligible"])
    for r in baseline.values()
) == 3758

assert sum(
    bool(r["setting_filter_eligible"])
    for r in baseline.values()
) == 209


# ==================================================
# 2. 기존 비활성 상위 시대 근거
# ==================================================

inactive_parent_evidence = query("""
SELECT row_to_json(c)::text
FROM serving_integration_v1.content_era_candidate_v2 c
WHERE content_id = 78585
  AND era_code = 'JOSEON';
""")

print("\n=== 순수의 시대 / 조선시대 기존 근거 ===")

for row in inactive_parent_evidence:
    print(json.dumps(
        row, ensure_ascii=False
    ))


# ==================================================
# 3. 평가 및 재사용 데이터 로드
# ==================================================

old_reviews = load_reviews(OLD)
new_reviews = load_reviews(NEW)

assert len(old_reviews) == 1145
assert len(new_reviews) == 3160

old_candidates = unique_map(
    read_jsonl(
        SCOPE / "all_candidates.jsonl"
    ),
    key
)

reused = unique_map(
    read_jsonl(
        SCOPE / "reused_decisions.jsonl"
    ),
    key
)

old_by_key = unique_map(
    old_reviews.values(),
    key
)

new_by_key = unique_map(
    new_reviews.values(),
    key
)

assert not (
    set(old_by_key) & set(new_by_key)
)

all_keys = (
    set(old_candidates)
    | set(new_by_key)
)

assert len(all_keys) == 4316

assert len(reused) == 416

assert len(
    set(reused) & set(new_by_key)
) == 405


# ==================================================
# 4. 교차 모델 판정
# ==================================================

cross = {}

for model in ["gpt", "claude"]:

    cross[model] = unique_map(
        json.loads(
            (OLD / "cross_review" /
             f"{model}.json").read_text()
        ),
        lambda r: r["review_id"]
    )

    assert len(cross[model]) == 218

assert (
    set(cross["gpt"])
    == set(cross["claude"])
)

assert set(cross["gpt"]) <= set(old_reviews)


def resolve_consensus(row):

    rid = row["review_id"]

    result = dict(row)

    result["raw_association"] = (
        row["association"]
    )

    result["raw_historical_setting"] = (
        row["historical_setting"]
    )

    result["raw_relation_tags"] = (
        row["relation_tags"]
    )

    result["consensus_fields"] = []
    result["consensus_positive"] = False

    if rid not in cross["gpt"]:
        return result

    g = cross["gpt"][rid]
    c = cross["claude"][rid]

    for field in [
        "association",
        "historical_setting",
    ]:

        if (
            g[field] == c[field]
            and g[field] in {"YES", "NO"}
        ):

            result[field] = g[field]

            result["consensus_fields"].append(
                field
            )

    result["consensus_positive"] = (
        g["association"]
        == c["association"]
        == "YES"
    )

    # 합의된 연관성 판정을 지지하는
    # 모델들의 태그 사용
    if "association" in result[
        "consensus_fields"
    ]:

        tags = set()

        for judgment in [row, g, c]:

            if (
                judgment["association"]
                == result["association"]
            ):
                tags.update(
                    judgment["relation_tags"]
                )

        result["relation_tags"] = sorted(tags)

    result["cross_review"] = {
        "gpt": g,
        "claude": c,
    }

    return result


# ==================================================
# 5. 시리즈 노이즈 및 제목 별칭 예외
# ==================================================

def normalize(value):

    value = unicodedata.normalize(
        "NFKC", str(value or "")
    ).casefold()

    return re.sub(
        r"[\W_]+", "", value
    )


contexts = {}

for path in [
    BASE / "19_event_context_extension_v1"
    / "content_review_context.jsonl",

    BASE / "25_setting_backfill_v1"
    / "content_review_context.jsonl",
]:

    for row in read_jsonl(path):

        ck = row["content_key"]

        previous = contexts.get(ck, {})

        contexts[ck] = {
            **previous,
            **{
                k: v
                for k, v in row.items()
                if v is not None and v != ""
            }
        }


aliases = defaultdict(set)

for row in read_jsonl(
    BASE / "25_setting_backfill_v1"
    / "era_aliases.jsonl"
):

    if row.get("searchable_candidate"):

        alias = normalize(
            row["normalized_alias"]
        )

        if alias:
            aliases[row["era_code"]].add(alias)


event_codes_by_book = defaultdict(set)

for row in [
    *old_candidates.values(),
    *new_by_key.values(),
]:

    code = row["proposed_code"]

    label = normalize(
        row.get("event_label")
        or row.get("canonical_label")
    )

    if label:
        aliases[code].add(label)

    kind = (
        row.get("era_kind")
        or eras.get(code, {}).get("era_kind")
        or row.get("target_type")
    )

    # 기존 후보에는 target_type이 없을 수 있음
    if not kind:

        review = old_by_key.get(key(row), {})

        kind = review.get("target_type")

    if (
        row["content_type"] == "book"
        and kind == "EVENT"
    ):
        event_codes_by_book[
            row["content_key"]
        ].add(code)


def series_check(row, kind):

    result = {
        "series_candidate": False,
        "alias_exception": False,
        "consensus_exception": False,
        "series_rule_applied": False,
    }

    if (
        row["content_type"] != "book"
        or kind != "EVENT"
    ):
        return result

    ck = row["content_key"]
    code = row["proposed_code"]

    if len(event_codes_by_book[ck]) < 2:
        return result

    context = contexts.get(ck, {})

    overview = str(
        context.get("overview") or ""
    )

    if not re.search(
        r"시리즈|권|편", overview
    ):
        return result

    result["series_candidate"] = True

    title = normalize(
        row.get("title")
        or context.get("title")
    )

    matched = sorted(
        a for a in aliases[code]
        if a and a in title
    )

    result["alias_exception"] = bool(matched)
    result["matched_aliases"] = matched

    result["consensus_exception"] = bool(
        row.get("consensus_positive")
    )

    result["series_rule_applied"] = (
        row.get("association") == "YES"
        and not result["alias_exception"]
        and not result["consensus_exception"]
    )

    return result


# ==================================================
# 6. 최종 관계 등급
# ==================================================

def calculate_tier(
    association,
    historical_setting,
    tags,
    active,
    excluded,
    series_applied=False,
):

    if excluded:
        return "EXCLUDED"

    if not active:
        return "HOLD"

    if (
        association == "YES"
        and (
            historical_setting == "YES"
            or "DIRECT_SUBJECT" in tags
        )
        and not series_applied
    ):
        return "PRIMARY"

    return "SECONDARY"


# ==================================================
# 7. 관계별 최종 정책 적용
# ==================================================

decisions = []

for k in sorted(all_keys):

    ck, code = k

    before = baseline.get(k)

    before_a = bool(
        before
        and before[
            "era_association_filter_eligible"
        ]
    )

    before_h = bool(
        before
        and before["setting_filter_eligible"]
    )

    old_candidate = old_candidates.get(k, {})
    reused_row = reused.get(k, {})

    reuse = reused_row.get(
        "reused_decision", {}
    )

    reuse_type = reuse.get("decision")

    reviewed = False

    if reuse_type == (
        "EXCLUDE_WRONG_EVENT_CANDIDATE"
    ):

        row = reused_row
        source = "REUSED_EXCLUDE"

    elif k in new_by_key:

        row = dict(new_by_key[k])
        reviewed = True

        source = (
            "PARENT_DERIVED"
            if row.get("backfill_origin")
            == "DERIVED_PARENT"
            else "LUNA_BACKFILL"
        )

    elif k in old_by_key:

        row = resolve_consensus({
            **old_candidate,
            **old_by_key[k],
        })

        reviewed = True

        source = (
            "CONSENSUS"
            if row["consensus_fields"]
            else "LUNA_EVENT"
        )

    else:

        assert reuse_type == (
            "PRESERVE_EXISTING_POLICY"
        )

        row = reused_row
        source = "REUSED_PRESERVE"

    kind = (
        row.get("era_kind")
        or eras.get(code, {}).get("era_kind")
        or row.get("target_type")
        or (
            "EVENT"
            if source == "REUSED_EXCLUDE"
            else "UNKNOWN"
        )
    )

    ct = row["content_type"]

    a = row.get("association")
    h = row.get("historical_setting")

    tags = set(
        row.get("relation_tags", [])
    )

    reasons = []

    active = before_a
    setting = before_h

    excluded = False
    suppressed = False
    setting_hold = False

    axis_conflict = (
        h == "YES" and a != "YES"
    )

    negative = (
        a == "NO"
        and bool(tags & NEGATIVE_TAGS)
    )

    parent = (
        source == "PARENT_DERIVED"
    )

    resolved_parent = (
        parent
        and k == ("content:78585", "JOSEON")
        and before is not None
        and not before_a
        and a == "YES"
        and h == "YES"
        and bool(inactive_parent_evidence)
        and all(
            evidence["mapping_status"]
            == "PROVISIONAL_SCOPE_RELATED"
            and not evidence["bibliographic_noise_risk"]
            for evidence in inactive_parent_evidence
        )
    )

    protected_parent = (
        parent
        and before is not None
        and not before_a
        and not resolved_parent
    )

    non_event_book = (
        kind != "EVENT"
        and ct == "book"
    )

    series = series_check(row, kind)

    if source == "REUSED_EXCLUDE":

        active = False
        setting = False
        excluded = True

        reasons.append(
            "SCOPED_WRONG_EVENT_EXCLUSION"
        )

    elif source == "REUSED_PRESERVE":

        assert before is not None

        reasons.append(
            "PRESERVE_EXISTING_POLICY"
        )

    elif protected_parent:

        active = before_a
        setting = before_h

        reasons.append(
            "PRESERVE_INACTIVE_PARENT"
        )

    elif before_a:

        # 기존 관계는 명확한 반증이 있을 때만 억제
        if negative:

            active = False
            setting = False
            excluded = True
            suppressed = True

            reasons.append(
                "ASSOCIATION_NO_WITH_NEGATIVE_TAG"
            )

        else:

            active = True

            reasons.append(
                "PRESERVE_EXISTING_ASSOCIATION"
            )

    else:

        # 신규 관계
        if a == "NO":

            active = False
            excluded = True

            reasons.append(
                "NEW_ASSOCIATION_NO"
            )

        elif a != "YES":

            active = False

            reasons.append(
                "NEW_ASSOCIATION_UNCERTAIN"
            )

        elif non_event_book:

            active = False
            setting_hold = True

            reasons.append(
                "NEW_NON_EVENT_BOOK_HOLD"
            )

        elif (
            not parent
            and kind != "EVENT"
            and h != "YES"
        ):

            # 기존 사건 확장의 신규 PERIOD 정책
            active = False
            setting_hold = True

            reasons.append(
                "NEW_PERIOD_SETTING_NOT_CONFIRMED"
            )

        else:

            active = True

            reasons.append(
                "ACTIVATE_NEW_ASSOCIATION"
            )

    # ----------------------------------------------
    # 역사 배경: 연관성 및 등급과 독립적으로 관리
    # ----------------------------------------------

    if resolved_parent:
        reasons.append(
            "PROVISIONAL_RESOLVED_BY_REVIEW"
        )

    cold_t1 = False
    cold_t2 = False

    if reviewed and not protected_parent:

        if not active:

            setting = False

        elif non_event_book:

            setting_hold = True

            # 기존 활성 배경은 보존
            setting = before_h

            reasons.append(
                "NON_EVENT_BOOK_SETTING_HOLD"
            )

        else:

            setting = (
                a == "YES"
                and h == "YES"
            )

            if code == "COLD_WAR":

                cold_t1 = (
                    active
                    and h == "YES"
                    and a != "NO"
                )

                cold_t2 = (
                    active
                    and h == "YES"
                    and a == "YES"
                )

                setting = cold_t2

                reasons.append("COLD_WAR_T2")

            if axis_conflict:

                setting = False

                reasons.append(
                    "SETTING_ASSOCIATION_CONFLICT"
                )

    if series["series_rule_applied"]:

        setting = False

        reasons.append(
            "SERIES_NOISE_SECONDARY_ONLY"
        )

    if not active:
        setting = False

    if source == "REUSED_PRESERVE":

        # 재사용 관계는 기존 유효 상태로 등급 계산
        tier_a = "YES" if active else None
        tier_h = "YES" if setting else None

    else:

        tier_a = a
        tier_h = h

    tier = calculate_tier(
        tier_a,
        tier_h,
        tags,
        active,
        excluded,
        series["series_rule_applied"],
    )

    if (
        non_event_book
        and active
        and tier == "PRIMARY"
    ):
        tier = "SECONDARY"

        reasons.append(
            "NON_EVENT_BOOK_UNCALIBRATED_TIER_CAP"
        )

    if setting:
        setting_status = "ACTIVE"

    elif setting_hold:
        setting_status = "HOLD"

    elif h == "UNCERTAIN" or axis_conflict:
        setting_status = "HOLD"

    else:
        setting_status = "INACTIVE"

    if source == "REUSED_PRESERVE":
        graph = bool(
            before["graph_export_eligible"]
        )

        rag = bool(
            before["rag_text_eligible"]
        )

    elif active:

        graph = (
            bool(before["graph_export_eligible"])
            if before_a
            else True
        )

        rag = (
            bool(before["rag_text_eligible"])
            if before_a
            else True
        )

    else:

        graph = False
        rag = False

    traversal = bool(
        before
        and active
        and before["traversal_eligible"]
    )

    if tier in {"HOLD", "EXCLUDED"}:

        graph = False
        rag = False
        traversal = False

    decisions.append({
        "review_id": row.get("review_id"),

        "source_key": ck,
        "target_key": f"era:{code}",
        "era_code": code,

        "title": row.get("title"),
        "event_label": (
            row.get("event_label")
            or row.get("canonical_label")
            or eras.get(code, {}).get(
                "display_label_ko"
            )
        ),

        "content_type": ct,
        "era_kind": kind,
        "decision_source": source,

        "association": a,
        "historical_setting": h,

        "raw_association": row.get(
            "raw_association", a
        ),

        "raw_historical_setting": row.get(
            "raw_historical_setting", h
        ),

        "relation_tags": sorted(tags),

        "raw_relation_tags": row.get(
            "raw_relation_tags", sorted(tags)
        ),

        "reason": row.get("reason"),

        "consensus_fields": row.get(
            "consensus_fields", []
        ),

        "cross_review": row.get(
            "cross_review"
        ),

        "consensus_status": (
            "DECISIVE_CONSENSUS"
            if row.get("consensus_fields")
            else (
                "NO_DECISIVE_CONSENSUS"
                if row.get("cross_review")
                else "NOT_CROSS_REVIEWED"
            )
        ),

        "existing_pair": before is not None,

        "before_association": before_a,
        "before_setting": before_h,

        "tier": tier,
        "setting_status": setting_status,

        "era_association_filter_eligible": active,
        "setting_filter_eligible": setting,

        "graph_export_eligible": graph,
        "rag_text_eligible": rag,
        "traversal_eligible": traversal,

        "soft_suppressed": suppressed,

        "axis_conflict": axis_conflict,

        "cold_war_t1": cold_t1,
        "cold_war_t2": cold_t2,

        "protected_parent": protected_parent,

        "source_child_codes": row.get(
            "source_child_codes", []
        ),

        "series_audit": series,
        "policy_reasons": reasons,

        "existing_evidence_sources": (
            before.get("evidence_sources", [])
            if before else []
        ),
    })


assert len(decisions) == 4316

decision_map = unique_map(
    decisions,
    pair_key
)


# ==================================================
# 8. 최종 관계 View 시뮬레이션
# ==================================================

FLAGS = [
    "era_association_filter_eligible",
    "setting_filter_eligible",
    "graph_export_eligible",
    "rag_text_eligible",
    "traversal_eligible",
]

final_pairs = {}

# 기존 관계는 삭제하지 않고 플래그만 갱신
for k, before in baseline.items():

    row = dict(before)

    decision = decision_map.get(k)

    if decision:

        for field in FLAGS:
            row[field] = decision[field]

        row["tier"] = decision["tier"]

        row["setting_status"] = (
            decision["setting_status"]
        )

        row["decision_source"] = (
            decision["decision_source"]
        )

    final_pairs[k] = row


# 기존 DB에 없는 관계만 추가
for k, row in decision_map.items():

    if k in baseline:
        continue

    if not row[
        "era_association_filter_eligible"
    ]:
        continue

    final_pairs[k] = dict(row)


# ==================================================
# 9. Before / After 집계
# ==================================================

def summarize(rows):

    rows = list(rows)

    return {
        "total_pairs": len(rows),

        "association_active": sum(
            bool(r[
                "era_association_filter_eligible"
            ])
            for r in rows
        ),

        "setting_active": sum(
            bool(r["setting_filter_eligible"])
            for r in rows
        ),

        "graph_export_active": sum(
            bool(r["graph_export_eligible"])
            for r in rows
        ),
    }


before_metrics = summarize(
    baseline.values()
)

after_metrics = summarize(
    final_pairs.values()
)

added = set(final_pairs) - set(baseline)

restored = [
    k for k in baseline
    if not baseline[k][
        "setting_filter_eligible"
    ]
    and final_pairs[k][
        "setting_filter_eligible"
    ]
]

suppressed = [
    r for r in decisions
    if r["soft_suppressed"]
]

reactivated = [
    k for k in baseline
    if not baseline[k][
        "era_association_filter_eligible"
    ]
    and final_pairs[k][
        "era_association_filter_eligible"
    ]
]

setting_lost = [
    k for k in baseline
    if baseline[k]["setting_filter_eligible"]
    and not final_pairs[k][
        "setting_filter_eligible"
    ]
]

association_lost = [
    k for k in baseline
    if baseline[k][
        "era_association_filter_eligible"
    ]
    and not final_pairs[k][
        "era_association_filter_eligible"
    ]
]

new_setting = sum(
    bool(final_pairs[k][
        "setting_filter_eligible"
    ])
    for k in added
)

series_rows = [
    r for r in decisions
    if r["series_audit"]["series_candidate"]
]

parents = [
    r for r in decisions
    if r["decision_source"] == "PARENT_DERIVED"
]

metrics = {
    "before": before_metrics,
    "after_simulated": after_metrics,

    "delta": {
        field: (
            after_metrics[field]
            - before_metrics[field]
        )
        for field in before_metrics
    },

    "new_pairs": len(added),

    "restored_existing_settings": len(
        restored
    ),

    "new_pair_settings": new_setting,

    "lost_existing_settings": len(
        setting_lost
    ),

    "reactivated_existing_associations": len(
        reactivated
    ),

    "lost_existing_associations": len(
        association_lost
    ),

    "soft_suppressed": len(suppressed),

    "setting_growth_multiple": round(
        after_metrics["setting_active"]
        / before_metrics["setting_active"],
        4
    ),

    "before_setting_coverage": round(
        before_metrics["setting_active"]
        / before_metrics["association_active"],
        6
    ),

    "after_setting_coverage": round(
        after_metrics["setting_active"]
        / after_metrics["association_active"],
        6
    ),

    "decision_sources": dict(Counter(
        r["decision_source"]
        for r in decisions
    )),

    "tiers": dict(Counter(
        r["tier"] for r in decisions
    )),

    "non_event_book_tier_downgrades": sum(
        "NON_EVENT_BOOK_UNCALIBRATED_TIER_CAP"
        in r["policy_reasons"]
        for r in decisions
    ),

    "consensus_statuses": dict(Counter(
        r["consensus_status"]
        for r in decisions
    )),

    "series_candidates": len(series_rows),

    "series_rule_applied": sum(
        r["series_audit"][
            "series_rule_applied"
        ]
        for r in series_rows
    ),

    "series_alias_exceptions": sum(
        r["series_audit"]["alias_exception"]
        for r in series_rows
    ),

    "series_consensus_exceptions": sum(
        r["series_audit"][
            "consensus_exception"
        ]
        for r in series_rows
    ),

    "parent_candidates": len(parents),

    "parent_created": sum(
        pair_key(r) in added
        for r in parents
    ),

    "parent_preserved_inactive": sum(
        r["protected_parent"]
        for r in parents
    ),

    "axis_conflicts": sum(
        r["axis_conflict"]
        for r in decisions
    ),
}


# ==================================================
# 10. 검증
# ==================================================

violations = {
    "duplicate_pairs": (
        len(final_pairs)
        - len(set(final_pairs))
    ),

    "setting_without_association": sum(
        r["setting_filter_eligible"]
        and not r[
            "era_association_filter_eligible"
        ]
        for r in final_pairs.values()
    ),

    "hold_excluded_graph_export": sum(
        r["tier"] in {"HOLD", "EXCLUDED"}
        and r["graph_export_eligible"]
        for r in decisions
    ),

    "suppressed_graph_export": sum(
        r["soft_suppressed"]
        and r["graph_export_eligible"]
        for r in decisions
    ),

    "axis_conflict_setting_active": sum(
        r["axis_conflict"]
        and r["setting_filter_eligible"]
        for r in decisions
    ),

    "primary_without_calibrated_basis": sum(
        r["tier"] == "PRIMARY"
        and (
            (
                r["content_type"] == "book"
                and r["era_kind"] != "EVENT"
            )
            or not (
                r["setting_filter_eligible"]
                or (
                    r["association"] == "YES"
                    and "DIRECT_SUBJECT"
                    in r["relation_tags"]
                )
            )
        )
        for r in decisions
    ),

    "parent_child_propagation": sum(
        baseline.get(
            (r["source_key"], child),
            {}
        ).get("setting_filter_eligible", False)
        != final_pairs.get(
            (r["source_key"], child),
            {}
        ).get("setting_filter_eligible", False)

        for r in parents
        for child in r["source_child_codes"]

        if (
            r["source_key"], child
        ) not in decision_map
    ),
}

assert len(final_pairs) == (
    len(baseline) + len(added)
)

assert after_metrics[
    "setting_active"
] == (
    before_metrics["setting_active"]
    + len(restored)
    + new_setting
    - len(setting_lost)
)

assert after_metrics[
    "association_active"
] == (
    before_metrics["association_active"]
    + len(added)
    + len(reactivated)
    - len(association_lost)
)


# ==================================================
# 11. 상세 결과 출력
# ==================================================

print("\n=== BEFORE / AFTER ===")

print(json.dumps(
    metrics,
    ensure_ascii=False,
    indent=2
))

print("\n=== 출처별 등급 ===")

for k, n in sorted(Counter(
    (r["decision_source"], r["tier"])
    for r in decisions
).items()):
    print(k, n)


print("\n=== 배경 활성 / 시대 종류 × 콘텐츠 유형 ===")

for k, n in sorted(Counter(
    (
        eras.get(
            r["era_code"], {}
        ).get(
            "era_kind",
            r.get("era_kind", "UNKNOWN")
        ),
        r["content_type"]
    )
    for r in final_pairs.values()
    if r["setting_filter_eligible"]
).items()):
    print(k, n)


print("\n=== COLD_WAR T1 / T2 ===")

print("T1:", sum(
    r["cold_war_t1"]
    for r in decisions
))

print("T2:", sum(
    r["cold_war_t2"]
    for r in decisions
))


print("\n=== Soft Suppression 출처별 ===")

print(Counter(
    r["decision_source"]
    for r in suppressed
))


print("\n=== Soft Suppression 반증 태그별 ===")

print(Counter(
    tag
    for r in suppressed
    for tag in (
        set(r["relation_tags"])
        & NEGATIVE_TAGS
    )
))


print("\n=== Soft Suppression 유형별 ===")

print(Counter(
    (r["era_kind"], r["content_type"])
    for r in suppressed
))


print("\n=== 상위 시대 파생 관계 ===")

print(Counter(
    (
        r["content_type"],
        r["tier"],
        r["setting_status"]
    )
    for r in parents
))


print("\n=== 기존 비활성 상위 시대 보존 ===")

for r in parents:
    if r["protected_parent"]:
        print(json.dumps(
            r, ensure_ascii=False
        ))


print("\n=== 대표 작품 최종 상태 ===")

verification = []

for r in read_jsonl(
    NEW / "verification_targets.jsonl"
):

    d = decision_map[key(r)]

    result = {
        "title": d["title"],
        "era_code": d["era_code"],
        "tier": d["tier"],
        "association_active": d[
            "era_association_filter_eligible"
        ],
        "setting_active": d[
            "setting_filter_eligible"
        ],
    }

    verification.append(result)

    print(json.dumps(
        result, ensure_ascii=False
    ))


print("\n=== 무결성 검증 ===")

print(json.dumps(
    violations,
    ensure_ascii=False,
    indent=2
))

assert all(
    n == 0
    for n in violations.values()
), violations


# ==================================================
# 12. 결과 저장
# ==================================================

OUT.mkdir(
    parents=True,
    exist_ok=True
)

write_jsonl(
    "baseline_era_pairs.jsonl",
    baseline_rows
)

write_jsonl(
    "final_decisions.jsonl",
    decisions
)

write_jsonl(
    "final_era_pairs.jsonl",
    final_pairs.values()
)

write_jsonl(
    "suppressed_relations.jsonl",
    suppressed
)

write_jsonl(
    "series_noise_audit.jsonl",
    series_rows
)

write_jsonl(
    "parent_derivation_audit.jsonl",
    parents
)

write_jsonl(
    "axis_conflicts.jsonl",
    [
        r for r in decisions
        if r["axis_conflict"]
    ]
)

write_json(
    "inactive_parent_evidence.json",
    inactive_parent_evidence
)

write_json(
    "before_after_metrics.json",
    metrics
)

write_json(
    "verification_results.json",
    {
        "representative_works": verification,
        "violations": violations,
    }
)

write_json(
    "manifest.json",
    {
        "created_at": datetime.now(
            timezone.utc
        ).isoformat(),

        "status": "DRY_RUN_VALIDATED",

        "old_reviews": len(old_reviews),
        "backfill_reviews": len(new_reviews),

        "unique_reviewed_relations": (
            len(old_reviews)
            + len(new_reviews)
        ),

        "final_decision_count": len(decisions),

        "cold_war_policy": "T2",

        "parent_propagation": False,

        "db_changed": False,
        "additional_llm_calls": 0,

        "metrics": metrics,
        "violations": violations,
    }
)

print("\n=== 최종 통합 시뮬레이션 완료 ===")
print("저장:", OUT)
print("추가 LLM 호출 없음")
print("DB 변경 없음")
