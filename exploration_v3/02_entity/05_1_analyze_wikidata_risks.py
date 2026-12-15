
import csv
import hashlib
import json
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STAGING = ROOT / "staging" / "entity"

SOURCE = STAGING / "04_wikidata_candidates_sample300.csv"
CACHE = STAGING / "05_wikidata_cache.jsonl"
CONFIG = Path(__file__).with_name("risk_rules_v1.json")

OUTPUT = STAGING / "05_1_wikidata_risks_v3_1_sample300.csv"
REPORT = STAGING / "05_1_wikidata_risks_v3_1_report_sample300.json"

PROPERTIES = ("P31", "P279", "P361", "P527")

COLUMNS = [
    "term", "qid", "status", "term_len", "n_tokens", "script",
    "ko_single_syllable", "match_source", "match_method",
    "matched_languages", "match_details", "entity_types", "type_status",
    "type_source", "candidate_route", "route_reason",
    "n_exact_term", "n_exact_after_type_filter", "n_alias_only_term",
    "n_selected_term", "selected_for_topic_view", "flags",
    "label_ko", "label_en", "label_mul", "description_ko", "description_en",
    "aliases_ko", "aliases_en", "aliases_mul", "P31", "P279", "P361",
    "P527", "best_search_rank", "search_languages", "rule_version"
]


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_config():
    with CONFIG.open("r", encoding="utf-8") as f:
        return json.load(f)


def load_candidates():
    grouped = defaultdict(list)

    with SOURCE.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)

        if not {"term", "qid"}.issubset(reader.fieldnames or []):
            raise ValueError("입력 CSV에 term, qid 컬럼이 필요합니다.")

        for row in reader:
            term = (row.get("term") or "").strip()
            qid = (row.get("qid") or "").strip()

            if term and re.fullmatch(r"Q[1-9]\d*", qid):
                grouped[(term, qid)].append(row)

    return grouped


def load_cache():
    cache = {}

    with CACHE.open("r", encoding="utf-8") as f:
        for line_no, line in enumerate(f, 1):
            if not line.strip():
                continue

            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    f"캐시 {line_no}행 JSON 오류: {exc}"
                ) from exc

            if record.get("status") != "success":
                continue

            qid = record.get("qid")
            entity = record.get("entity")

            if qid and isinstance(entity, dict):
                cache[qid] = entity

    return cache


def get_value(entity, field, language):
    data = entity.get(field, {})

    if field == "aliases":
        return [
            item["value"]
            for item in data.get(language, [])
            if item.get("value")
        ]

    value = data.get(language, {})
    return value.get("value", "") if isinstance(value, dict) else ""


def get_claim_qids(entity, property_id):
    result = []

    for claim in entity.get("claims", {}).get(property_id, []):
        snak = claim.get("mainsnak", {})
        value = snak.get("datavalue", {}).get("value")

        if isinstance(value, dict):
            qid = value.get("id")
            if qid and re.fullmatch(r"Q[1-9]\d*", qid):
                result.append(qid)

    return sorted(set(result))


# --------------------------------------------------
# 1. 키워드 특징 추출
# --------------------------------------------------


def get_term_features(term):
    compact = re.sub(r"\s+", "", term)

    has_ko = bool(re.search(r"[가-힣]", term))
    has_en = bool(re.search(r"[A-Za-z]", term))
    has_num = bool(re.search(r"\d", term))

    if re.fullmatch(r"[가-힣]+", compact):
        script = "ko"
    elif re.fullmatch(r"[A-Za-z]+", compact):
        script = "en"
    elif re.fullmatch(r"\d+", compact):
        script = "numeric"
    elif has_ko or has_en or has_num:
        script = "mixed"
    else:
        script = "symbol"

    return {
        "term_len": len(compact),
        "n_tokens": len(term.split()),
        "script": script,
        "ko_single_syllable": int(
            bool(re.fullmatch(r"[가-힣]", term))
        )
    }


def get_keyword_flags(features, config):
    flags = []
    script = features["script"]
    length = features["term_len"]
    thresholds = config["short_thresholds"]

    if script == "ko" and length <= thresholds["ko"]:
        flags.append("SHORT")
    elif (
        script == "en"
        and features["n_tokens"] == 1
        and length <= thresholds["en"]
    ):
        flags.append("SHORT")

    if features["ko_single_syllable"]:
        flags.append("KO_SINGLE_SYLLABLE")

    if script in {"numeric", "symbol"}:
        flags.append("NUMERIC_OR_SYMBOL")

    return flags




# --------------------------------------------------
# 2. 표기 일치 분석
# --------------------------------------------------

def casefold_text(value):
    return str(value or "").casefold()


def remove_spaces(value):
    return re.sub(r"\s+", "", value)


def match_method(term, value):
    if term == value:
        return "RAW"

    if casefold_text(term) == casefold_text(value):
        return "CASEFOLD"

    if remove_spaces(casefold_text(term)) == remove_spaces(
        casefold_text(value)
    ):
        return "SPACE"

    term_nfkc = unicodedata.normalize("NFKC", term)
    value_nfkc = unicodedata.normalize("NFKC", value)

    if remove_spaces(casefold_text(term_nfkc)) == remove_spaces(
        casefold_text(value_nfkc)
    ):
        return "NFKC"

    return None


METHOD_ORDER = {
    "RAW": 0,
    "CASEFOLD": 1,
    "SPACE": 2,
    "NFKC": 3
}

SOURCE_ORDER = {
    "LABEL": 0,
    "ALIAS": 1
}


def analyze_match(term, entity):
    matches = []

    for language in ("ko", "en", "mul"):
        label = get_value(entity, "labels", language)

        values = []
        if label:
            values.append(("LABEL", label))

        for alias in get_value(entity, "aliases", language):
            values.append(("ALIAS", alias))

        for source, value in values:
            method = match_method(term, value)

            if method:
                matches.append({
                    "source": source,
                    "method": method,
                    "language": language,
                    "value": value
                })

    if not matches:
        return {
            "matched": False,
            "match_source": "NONE",
            "match_method": "NONE",
            "matched_languages": [],
            "match_details": []
        }

    # 라벨 우선, 같은 출처에서는 표기 차이가 적은 것 우선
    best = min(
        matches,
        key=lambda m: (
            SOURCE_ORDER[m["source"]],
            METHOD_ORDER[m["method"]]
        )
    )

    return {
        "matched": True,
        "match_source": best["source"],
        "match_method": best["method"],
        "matched_languages": sorted({
            m["language"] for m in matches
        }),
        "match_details": matches
    }


# --------------------------------------------------
# 3. Wikidata 유형 분류
# --------------------------------------------------


def classify_types(p31, p279, config):
    excluded = set(config["excluded_p31"])
    type_map = config["type_map"]
    fallback = config.get("p279_fallback", {})

    if set(p31) & excluded:
        return ["WIKIMEDIA_ADMIN"], "EXCLUDED_TYPE", "P31"

    if p31:
        types = set()
        for qid in p31:
            types.update(type_map.get(qid, []))
        if types:
            return sorted(types), "MAPPED", "P31"
        return [], "UNMAPPED_P31", "P31"

    if p279:
        if fallback.get("enabled", False):
            assigned = fallback.get("assigned_type", "CLASS_LIKE")
            return [assigned], "CLASS_LIKE_INFERRED", "P279_FALLBACK"
        return [], "HAS_P279_UNCLASSIFIED", "P279_FALLBACK"

    return [], "NO_P31", "NONE"


def classify_candidate_route(types, type_status, config):
    types = set(types)
    if type_status == "EXCLUDED_TYPE":
        return "EXCLUDED", "wikimedia_admin"

    if type_status == "CLASS_LIKE_INFERRED":
        route = config.get("p279_fallback", {}).get("route", "DEFERRED")
        return route, "p279_unverified_class_like"

    if not types:
        return "DEFERRED", type_status.lower()

    routes = set()
    route_rules = {
        "TOPIC": "topic_types",
        "ENTITY": "entity_types",
        "WORK": "work_types",
        "DOCUMENT": "document_types",
        "NAME": "name_types",
        "TIME_PERIOD": "time_period_types",
    }
    for route, key in route_rules.items():
        defaults = ["NAME"] if key == "name_types" else []
        if types & set(config.get(key, defaults)):
            routes.add(route)

    if not routes:
        routes.add("DEFERRED")
    return "|".join(sorted(routes)), ""


# --------------------------------------------------
# 4. 후보별 분석
# --------------------------------------------------

def build_rows(grouped, cache, config):
    rows = []
    missing_qids = set()

    for (term, qid), evidence in grouped.items():
        entity = cache.get(qid)

        if entity is None or entity.get("missing"):
            missing_qids.add(qid)
            continue

        properties = {
            prop: get_claim_qids(entity, prop)
            for prop in PROPERTIES
        }

        types, type_status, type_source = classify_types(
            properties["P31"],
            properties["P279"],
            config
        )

        match = analyze_match(term, entity)
        features = get_term_features(term)

        if type_status == "EXCLUDED_TYPE":
            status = "EXCLUDED_TYPE"
        elif match["matched"]:
            status = "EXACT_MATCH"
        else:
            status = "NO_EXACT_MATCH"

        candidate_route, route_reason = classify_candidate_route(
            types, type_status, config
)

        flags = get_keyword_flags(features, config)

        if match["match_source"] == "ALIAS":
            flags.append("ALIAS_ONLY")

        if match["match_method"] == "NFKC":
            flags.append("NFKC_ONLY")

        if type_status in {"HAS_P279_UNCLASSIFIED", "NO_P31", "UNMAPPED_P31", "CLASS_LIKE_INFERRED"}:
            flags.append(type_status)

        ranks = []
        search_languages = set()

        for item in evidence:
            language = item.get("search_language", "")
            if language:
                search_languages.add(language)

            try:
                ranks.append(int(item["search_rank"]))
            except (ValueError, TypeError, KeyError):
                pass

        row = {
            "term": term,
            "qid": qid,
            "status": status,
            **features,
            "match_source": match["match_source"],
            "match_method": match["match_method"],
            "matched_languages": "|".join(
                match["matched_languages"]
            ),
            "match_details": json.dumps(
                match["match_details"], ensure_ascii=False
            ),
            "entity_types": json.dumps(types),
            "type_status": type_status,
            "type_source": type_source,
            "candidate_route": candidate_route,
            "route_reason": route_reason,   
            "n_exact_term": 0,
            "n_exact_after_type_filter": 0,
            "n_alias_only_term": 0,
            "n_selected_term": 0,
            "selected_for_topic_view": 0,
            "flags": flags,
            "label_ko": get_value(entity, "labels", "ko"),
            "label_en": get_value(entity, "labels", "en"),
            "label_mul": get_value(entity, "labels", "mul"),
            "description_ko": get_value(
                entity, "descriptions", "ko"
            ),
            "description_en": get_value(
                entity, "descriptions", "en"
            ),
            "aliases_ko": json.dumps(
                get_value(entity, "aliases", "ko"),
                ensure_ascii=False
            ),
            "aliases_en": json.dumps(
                get_value(entity, "aliases", "en"),
                ensure_ascii=False
            ),
            "aliases_mul": json.dumps(
                get_value(entity, "aliases", "mul"),
                ensure_ascii=False
            ),
            "best_search_rank": min(ranks) if ranks else "",
            "search_languages": "|".join(
                sorted(search_languages)
            ),
            "rule_version": config["rule_version"]
        }

        for prop in PROPERTIES:
            row[prop] = json.dumps(properties[prop])

        rows.append(row)

    return rows, missing_qids


# --------------------------------------------------
# 5. 키워드 단위 경쟁 분석
# --------------------------------------------------


def add_keyword_statistics(rows):
    by_term = defaultdict(list)
    for row in rows:
        by_term[row["term"]].append(row)

    for term, candidates in by_term.items():
        exact = [r for r in candidates if r["status"] == "EXACT_MATCH"]
        topic = [r for r in exact if "TOPIC" in r["candidate_route"].split("|")]
        # TOPIC 후보가 없으면 모든 표기 일치 후보를 '보존된 보기'로 유지.
        # 보존은 의미적으로 적합하다는 판정이 아니다.
        selected = topic if topic else exact
        selected_ids = {id(r) for r in selected}
        n_exact, n_topic = len(exact), len(topic)
        alias_only = sum(r["match_source"] == "ALIAS" for r in exact)
        only_nontopic = bool(exact) and not topic

        for row in candidates:
            row["n_exact_term"] = n_exact
            row["n_exact_after_type_filter"] = n_topic
            row["n_alias_only_term"] = alias_only
            row["n_selected_term"] = len(selected)
            row["selected_for_topic_view"] = int(id(row) in selected_ids)
            flags = row["flags"] if isinstance(row["flags"], list) else row["flags"].split("|")
            if row["status"] == "EXACT_MATCH":
                if n_exact >= 2:
                    flags.append("COMPETING_ALL")
                if n_topic >= 2 and row in topic:
                    flags.append("COMPETING_TOPIC")
                if only_nontopic:
                    flags.append("ONLY_NONTOPIC")
            row["flags"] = "|".join(sorted(set(flags) - {""}))


# --------------------------------------------------
# 6. 결과 및 보고서
# --------------------------------------------------

def get_term_distribution(rows, field):
    by_term = {}

    for row in rows:
        by_term[row["term"]] = row[field]

    return dict(Counter(
        "zero" if n == 0 else
        "one" if n == 1 else
        "multiple"
        for n in by_term.values()
    ))


def save_outputs(grouped, rows, missing_qids, config):
    rows.sort(key=lambda r: (r["term"], r["qid"]))

    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    # 코드 수정 시 CSV 컬럼과 row 필드가 어긋나면 저장 전에 명확히 알림.
    extra = set().union(*(set(r) for r in rows)) - set(COLUMNS) if rows else set()
    if extra:
        raise ValueError(f"COLUMNS에 없는 필드: {sorted(extra)}")
    with OUTPUT.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    p31_unmapped = Counter()

    for row in rows:
        if row["type_status"] == "UNMAPPED_P31":
            p31_unmapped.update(json.loads(row["P31"]))

    matched_terms = {
        row["term"] for row in rows
        if row["status"] == "EXACT_MATCH"
    }

    report = {
        "rule_version": config["rule_version"],
        "source_sha256": sha256_file(SOURCE),
        "cache_sha256": sha256_file(CACHE),
        "config_sha256": sha256_file(CONFIG),
        "candidate_pairs": len(grouped),
        "processed_pairs": len(rows),
        "unique_terms_with_candidates": len({
            term for term, _ in grouped
        }),
        "terms_with_exact_match": len(matched_terms),
        "status_counts": dict(Counter(
            row["status"] for row in rows
        )),
        "type_status_counts": dict(Counter(
            row["type_status"] for row in rows
        )),
        "candidate_route_counts": dict(Counter(
            route
            for row in rows
            for route in row["candidate_route"].split("|")
        )),
        "type_source_counts": dict(Counter(
            row["type_source"] for row in rows
        )),
        "matched_type_status_counts": dict(Counter(
            row["type_status"] for row in rows
            if row["status"] == "EXACT_MATCH"
        )),
        "matched_unclassified_pairs": sum(
            row["status"] == "EXACT_MATCH" and row["type_status"] in {"UNMAPPED_P31", "NO_P31", "HAS_P279_UNCLASSIFIED"}
            for row in rows
        ),
        "matched_p279_inferred_pairs": sum(
            row["status"] == "EXACT_MATCH" and row["type_status"] == "CLASS_LIKE_INFERRED"
            for row in rows
        ),
        "matched_candidate_route_counts": dict(Counter(
            route for row in rows if row["status"] == "EXACT_MATCH"
            for route in row["candidate_route"].split("|")
        )),
        "topic_view_selected_pairs": sum(
            row["selected_for_topic_view"] for row in rows
        ),
        "match_source_counts": dict(Counter(
            row["match_source"] for row in rows
        )),
        "match_method_counts": dict(Counter(
            row["match_method"] for row in rows
        )),
        "match_language_counts": dict(Counter(
            lang
            for row in rows
            for lang in row["matched_languages"].split("|")
            if lang
        )),
        "flag_counts": dict(Counter(
            flag
            for row in rows
            for flag in row["flags"].split("|")
            if flag
        )),
        "exact_distribution_before_filter":
            get_term_distribution(rows, "n_exact_term"),
        "exact_distribution_after_filter":
            get_term_distribution(rows, "n_exact_after_type_filter"),
        "selected_distribution_with_fallback":
            get_term_distribution(rows, "n_selected_term"),
        "top_unmapped_p31": [
            {"qid": qid, "count": count}
            for qid, count in p31_unmapped.most_common(30)
        ],
        "missing_qids": sorted(missing_qids)
    }

    with REPORT.open("w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    return report


def main():
    config = load_config()

    grouped = load_candidates()
    cache = load_cache()

    print(f"후보 쌍: {len(grouped):,}")
    print(f"캐시 QID: {len(cache):,}")

    rows, missing_qids = build_rows(grouped, cache, config)

    add_keyword_statistics(rows)

    report = save_outputs(
        grouped, rows, missing_qids, config
    )

    print("\n=== 05-1 Wikidata 위험 분석 v3.1 ===")
    print(f"후보 쌍: {report['candidate_pairs']:,}")
    print(f"처리 완료: {report['processed_pairs']:,}")
    print(f"표기 일치 키워드: {report['terms_with_exact_match']:,}")
    print(f"상태별: {report['status_counts']}")
    print(f"유형 상태별: {report['type_status_counts']}")
    print(f"필터 전: {report['exact_distribution_before_filter']}")
    print(f"TOPIC만: {report['exact_distribution_after_filter']}")
    print(f"폴백 포함 보기: {report['selected_distribution_with_fallback']}")
    print(f"표기 일치 중 유형 미분류: {report['matched_unclassified_pairs']:,}")
    print(f"누락 QID: {len(missing_qids):,}")
    print(f"CSV: {OUTPUT}")
    print(f"보고서: {REPORT}")


if __name__ == "__main__":
    main()
