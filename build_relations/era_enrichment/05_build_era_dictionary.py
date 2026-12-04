
import os
import csv
import re
import json
import uuid
import hashlib
import argparse

from pathlib import Path
from datetime import datetime, timezone
from collections import Counter, defaultdict

import psycopg
from psycopg.rows import dict_row
from dotenv import load_dotenv

from build_relations.era_enrichment import era_rules as R


ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / "data/enrichment/era_enrichment"

INPUT = BASE / "02_v2_era_mapping.csv"
OUTPUT = BASE / "05_era_dictionary_v1"

VERSION = R.VERSION

B03_POLICY_ID = 3
B03_EXPECTED_ACCEPTED = 4350

load_dotenv(ROOT / ".env")

require = R.require
normalize = R.normalize


# ==========================================
# 1. 공통 I/O
# ==========================================

def sha256_file(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def json_hash(value):
    payload = json.dumps(
        value, ensure_ascii=False,
        sort_keys=True, separators=(",", ":"),
        allow_nan=False
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write_json(path, value):
    with path.open("w", encoding="utf-8") as f:
        json.dump(
            value, f, ensure_ascii=False,
            indent=2, allow_nan=False
        )


def write_jsonl(path, rows):
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(
                row, ensure_ascii=False,
                allow_nan=False
            ) + "\n")


def int_or_none(value):
    return int(value) if value else None


def utc_now():
    return datetime.now(timezone.utc)


# ==========================================
# 2. DB 조회
# ==========================================

def load_database(assume_short=False):
    dsn = (
        os.getenv("ENRICHMENT_DB_DSN")
        or os.getenv("DATABASE_URL")
    )

    require(bool(dsn), "DB 연결 환경변수 없음")

    with psycopg.connect(dsn, row_factory=dict_row) as conn:

        conn.execute(
            "SET TRANSACTION ISOLATION LEVEL "
            "REPEATABLE READ READ ONLY"
        )

        db = conn.execute(
            "SELECT current_database() AS name"
        ).fetchone()["name"]

        require(db == "content_exploration", f"잘못된 DB: {db}")

        concepts = conn.execute("""
            SELECT
                c.concept_id,
                c.concept_label,
                r.search_role

            FROM dictionary_v2.concept c

            JOIN dictionary_v2.concept_role_v2 r
                USING (concept_id)

            ORDER BY c.concept_id
        """).fetchall()

        content_concepts = conn.execute("""
            SELECT DISTINCT content_id, concept_id

            FROM dictionary_v2.content_concept_v1

            ORDER BY content_id, concept_id
        """).fetchall()

        settings = conn.execute("""
            SELECT
                content_id,
                release_id,
                setting_id,
                run_id,
                original_label,
                normalized_label,
                role,
                evidence_source,
                evidence_quote,
                source_url,
                revision_id,
                validation_status,
                semantic_review_status,
                quote_valid,
                label_in_quote,
                mapping_status,
                era_code AS existing_era_code

            FROM enrichment.active_settings

            ORDER BY setting_id
        """).fetchall()

        # 두 자리 연대 가정은 현재 영화/TV 실행에 한정한다.
        if assume_short:
            books = conn.execute("""
                SELECT COUNT(*) AS n

                FROM enrichment.active_settings s

                JOIN public.content c USING (content_id)

                WHERE c.content_type = 'book'
            """).fetchone()["n"]

            require(
                books == 0,
                "도서 시대 추출 결과가 포함됨. "
                "두 자리 연대 가정 옵션 없이 실행할 것."
            )

        policy = conn.execute("""
            SELECT policy_id, role_version, selected_parameters

            FROM enrichment.concept_link_policy

            WHERE policy_id = %s
        """, (B03_POLICY_ID,)).fetchone()

        require(policy is not None, "B03 정책 없음")
        require(policy["role_version"] == "v2", "B03 버전 불일치")

        b03_links = conn.execute("""
            SELECT c.candidate_id, c.topic_id, c.concept_id

            FROM enrichment.concept_link_decision d

            JOIN enrichment.topic_concept_candidate c
                ON c.candidate_id = d.candidate_id

            WHERE d.policy_id = %s
              AND d.status = 'ACCEPTED'

            ORDER BY c.candidate_id
        """, (B03_POLICY_ID,)).fetchall()

        require(
            len(b03_links) == B03_EXPECTED_ACCEPTED,
            "B03 기존 채택 수 변경 감지"
        )

    hashes = {
        "concept_roles_v2": json_hash(concepts),
        "content_concepts": json_hash(content_concepts),
        "active_settings": json_hash(settings),
        "b03_policy": json_hash(policy),
        "b03_accepted_links": json_hash(b03_links),
    }

    return concepts, content_concepts, settings, b03_links, hashes


# ==========================================
# 3. 기존 시대 분류 재사용
# ==========================================

def build_dictionary(rows, concepts, content_counts):
    eras = {}
    aliases = defaultdict(set)
    blocked = defaultdict(set)

    links = []
    changes = []
    unresolved = []
    related = []

    concept_map = {
        r["concept_id"]: r for r in concepts
    }

    row_map = {
        r["concept_id"]: r for r in rows
    }

    require(
        len(row_map) == len(rows),
        "중복 개념 ID 발견"
    )

    holds = {
        normalize(k): v for k, v in R.EXPLICIT_HOLDS.items()
    }

    scope_related = {
        normalize(k): v for k, v in R.SCOPE_RELATED.items()
    }

    def add_unresolved(row, reason):
        cid = row["concept_id"]
        label = row["concept_label"]

        blocked[normalize(label)].add(reason)

        unresolved.append({
            "concept_id": cid,
            "concept_label": label,
            "classification": row["classification"],
            "reason": reason,
            "old_role": row["search_role"],
            "content_count": content_counts[cid],
            "original_csv_content_count": int_or_none(
                row.get("content_count")
            ),
        })

    for row in rows:
        cid = row["concept_id"]
        label = row["concept_label"]
        category = row["classification"]
        key = normalize(label)

        current = concept_map.get(cid)

        require(current is not None, f"없는 개념: {cid}")
        require(
            current["concept_label"] == label,
            f"개념명 변경: {cid}"
        )
        require(
            current["search_role"] == row["search_role"],
            f"역할 변경: {cid}"
        )

        reason = holds.get(key)

        if category not in R.ACCEPTED_CLASSES:
            reason = category

        if current["search_role"] not in {"TOPIC", "SETTING"}:
            reason = "NON_TEMPORAL_SEARCH_ROLE"

        if reason:
            add_unresolved(row, reason)
            continue

        code = row["era_code"]
        kind = row["era_kind"]

        require(bool(code), f"시대 코드 누락: {label}")
        require(
            kind in {"PERIOD", "STATE", "EVENT"},
            f"잘못된 시대 유형: {kind}"
        )

        start = int_or_none(row["start_year"])
        end = int_or_none(row["end_year_exclusive"])
        parent = row["parent_era_code"] or None
        canonical = row["search_query"] or label
        precision = "UNRESOLVED"
        basis = row["interval_basis"] or None

        if category in R.NUMERIC_CLASSES:
            parsed = R.numeric_era(label)

            require(parsed is not None, f"숫자 파싱 실패: {label}")

            parsed_code, canonical, a, b, precision = parsed

            require(
                (code, start, end) == (parsed_code, a, b),
                f"기존 숫자 범위 불일치: {label}"
            )

            basis = "NUMERIC_RULE"

        elif category in R.SUBPERIOD_CLASSES:
            require(bool(parent), f"상위 시대 누락: {label}")

            start = end = None
            precision = "PARENT_ONLY"
            basis = "PARENT_RELATION"
            canonical = label

        elif code in R.LEGACY_RANGES:
            start, last = R.LEGACY_RANGES[code]

            end = last + 1
            precision = "CONVENTIONAL_YEAR_ENVELOPE"
            basis = "LEGACY_PROVISIONAL_RANGE"

        else:
            start = end = None
            basis = "EXISTING_ERA_CLASSIFICATION"

        R.register_era(
            eras, code, canonical, kind,
            start, end, precision, parent, basis
        )

        # ==================================
        # 조선왕조 1392–1910 표현 특별 처리
        # ==================================

        scope_mapping = key in scope_related

        if scope_mapping:
            require(
                scope_related[key] == code,
                f"관련 시대 코드 불일치: {label}"
            )

            # 관련 시대 탐색에는 포함.
            # 정확한 별칭 사전에는 포함하지 않는다.
            blocked[key].add("SCOPE_RELATED_NOT_EXACT_ALIAS")

            related.append({
                "concept_id": cid,
                "concept_label": label,
                "era_code": code,
                "relation_type": "RELATED_PERIOD",
                "mapping_status": "PROVISIONAL_RELATED",
                "reason": "DIFFERENT_HISTORICAL_SCOPE",
                "content_count": content_counts[cid],
                "exact_alias": False,
                "strict_filter_eligible": False,
                "period_discovery_eligible": True,

                # concept_era에 이미 연결되므로
                # 그래프 중복 간선 생성 금지
                "graph_export": False,

                "policy_version": VERSION,
            })

        else:
            aliases[key].add(code)

        links.append({
            "concept_id": cid,
            "concept_label": label,
            "era_code": code,
            "classification": category,

            "mapping_status": (
                "PROVISIONAL_SCOPE_RELATED"
                if scope_mapping
                else "PROVISIONAL"
            ),

            "content_role": "UNSPECIFIED",
            "content_count": content_counts[cid],
            "scope_related": scope_mapping,
            "exact_alias": not scope_mapping,
            "period_discovery_eligible": True,

            # 키워드만으로 작품 배경 확정 금지
            "strict_filter_eligible": False,

            "policy_version": VERSION,
        })

        # EVENT는 기존 TOPIC 역할을 유지한다.
        if (
            kind != "EVENT"
            and current["search_role"] == "TOPIC"
        ):
            changes.append({
                "concept_id": cid,
                "concept_label": label,
                "old_role": "TOPIC",
                "new_role": "SETTING",
                "era_code": code,
                "content_count": content_counts[cid],
                "reason": category,
                "status": "PROVISIONAL",
            })

    # 누락된 상위 세기 노드 보완
    for era in list(eras.values()):
        parent = era["parent_era_code"]

        if not parent or parent in eras:
            continue

        m = re.fullmatch(r"CENTURY_(\d+)", parent)

        require(bool(m), f"상위 시대 누락: {parent}")

        parsed = R.numeric_era(f"{m.group(1)}세기")
        R.register_numeric(eras, parsed)

    # 기존 정책에 따른 명확한 추가 별칭
    for label, code in R.EXTRA_ALIASES.items():
        key = normalize(label)

        if code in eras and key not in blocked:
            aliases[key].add(code)

    # 정규화 별칭 충돌
    conflicts = {
        key for key, codes in aliases.items()
        if len(codes) > 1 or key in blocked
    }

    rejected = set()

    for link in links:
        key = normalize(link["concept_label"])

        if key in conflicts and not link["scope_related"]:
            cid = link["concept_id"]

            rejected.add(cid)
            add_unresolved(
                row_map[cid], "NORMALIZED_ALIAS_CONFLICT"
            )

    links = [
        r for r in links
        if r["concept_id"] not in rejected
    ]

    changes = [
        r for r in changes
        if r["concept_id"] not in rejected
    ]

    for key in conflicts:
        blocked[key].add("NORMALIZED_ALIAS_CONFLICT")

    unresolved.sort(
        key=lambda r: (-r["content_count"], r["concept_label"])
    )

    changes.sort(
        key=lambda r: (-r["content_count"], r["concept_label"])
    )

    return eras, aliases, blocked, links, changes, unresolved, related


# ==========================================
# 4. LLM 추출 시대 매핑
# ==========================================

def map_settings(
    settings, eras, aliases, blocked,
    assume_short=False,
    scoped_v13=False
):
    results = []
    new_numeric_aliases = defaultdict(set)

    relative = {
        normalize(x) for x in R.RELATIVE_LABELS
    }

    for row in settings:
        label = row["normalized_label"]
        key = normalize(label)

        code = method = reason = None
        status = "UNMATCHED"
        assumed = False

        scoped_action, scoped_value, scoped_reason = (
            R.scoped_label_policy(
                label, row["role"], eras, blocked
            )
            if scoped_v13
            else (None, None, None)
        )

        eligible = (
            row["validation_status"] == "PASSED"
            and row["quote_valid"]
            and row["label_in_quote"]
            and row["semantic_review_status"]
                not in {"HELD", "REJECTED"}
            and row["mapping_status"] != "EXCLUDED"
        )

        if not eligible:
            status = "EXCLUDED"
            reason = "EVIDENCE_NOT_ELIGIBLE"

        elif (
            row["mapping_status"] == "RELATIVE_TIME"
            or key in relative
        ):
            status = "RELATIVE_TIME"
            reason = "NO_ABSOLUTE_TIME"

        elif scoped_action == "EXCLUDE":
            status = "EXCLUDED"
            reason = scoped_reason

        elif scoped_action == "HOLD":
            status = "AMBIGUOUS"
            reason = scoped_reason

        elif scoped_action == "ALIAS":
            code = scoped_value
            method = "SCOPED_ERA_ALIAS"
            reason = scoped_reason

            if reason == "BROADER_PERIOD_PROJECTION":
                assumed = True

        elif scoped_action == "NUMERIC":
            code = R.register_numeric(eras, scoped_value)
            method = scoped_reason

            if scoped_reason == "SAME_DECADE_RANGE":
                assumed = True

        elif key in blocked:
            reasons = blocked[key]

            excluded_reasons = {
                "NON_ERA",
                "DURATION_EXCLUDED",
                "NON_TEMPORAL_SEARCH_ROLE",
            }

            status = (
                "EXCLUDED"
                if reasons <= excluded_reasons
                else "AMBIGUOUS"
            )

            reason = "|".join(sorted(reasons))

        elif len(aliases.get(key, set())) > 1:
            status = "AMBIGUOUS"
            reason = "MULTIPLE_ERA_CODES"

        elif len(aliases.get(key, set())) == 1:
            code = next(iter(aliases[key]))
            method = "NORMALIZED_ALIAS"

        else:
            numeric = R.numeric_era(label)
            short = R.short_decade(label)
            partial = R.partial_decade(label, assume_short)

            if numeric:
                code = R.register_numeric(eras, numeric)
                method = "NUMERIC_RULE"

                # 처리 순서에 따라 발견 방법이 바뀌지 않도록
                # 신규 별칭은 모든 매핑 종료 후 등록
                new_numeric_aliases[key].add(code)

            elif short and assume_short:
                code = R.register_numeric(eras, short)
                method = "SHORT_DECADE_ASSUMPTION"
                reason = "ASSUMED_20TH_CENTURY"
                assumed = True

            elif short:
                status = "AMBIGUOUS"
                reason = "SHORT_DECADE_NEEDS_CONTEXT"

            elif partial:
                parent = R.register_numeric(
                    eras, partial["parent"]
                )

                code = R.register_era(
                    eras,
                    partial["era_code"],
                    partial["label"],
                    "PERIOD",
                    precision="PARENT_ONLY",
                    parent=parent,
                    basis="PARENT_RELATION"
                )

                assumed = partial["assumed"]
                method = (
                    "SHORT_PARTIAL_DECADE_ASSUMPTION"
                    if assumed
                    else "PARTIAL_DECADE_PARENT"
                )

                reason = (
                    "ASSUMED_20TH_CENTURY"
                    if assumed
                    else "SUBPERIOD_RANGE_UNRESOLVED"
                )

            elif R.project_date_to_year(label):
                code = R.register_numeric(
                    eras, R.project_date_to_year(label)
                )
                method = "DATE_TO_YEAR"

            elif R.project_season_to_year(label):
                code = R.register_numeric(
                    eras, R.project_season_to_year(label)
                )
                method = "SEASON_TO_YEAR"

            elif re.fullmatch(
                r"\d{2,4}년대(?:초반|중반|후반|초|중|말)",
                key
            ):
                status = "AMBIGUOUS"
                reason = "PARTIAL_DECADE_NEEDS_CONTEXT"

            else:
                reason = "NO_SUPPORTED_MAPPING"

        if code is not None:
            status = "MAPPED"

        if row["existing_era_code"]:
            require(
                row["existing_era_code"] == code,
                f"기존 매핑 충돌: {row['setting_id']}"
            )

        kind = eras[code]["era_kind"] if code else None
        graph_relation = None

        if code:
            if kind == "EVENT":
                graph_relation = (
                    "SET_DURING_EVENT"
                    if row["role"] == "setting"
                    else "ABOUT_EVENT"
                )
            else:
                graph_relation = (
                    "SET_IN"
                    if row["role"] == "setting"
                    else "ABOUT_PERIOD"
                )

        filter_eligible = (
            status == "MAPPED"
            and graph_relation == "SET_IN"
            and not assumed
        )

        results.append({
            **row,
            "proposed_era_code": code,
            "proposed_mapping_status": status,
            "mapping_method": method,
            "mapping_reason": reason,
            "mapping_assumption": assumed,
            "mapping_confidence": (
                "ASSUMED" if assumed
                else "PROVISIONAL" if code
                else None
            ),
            "era_kind": kind,
            "content_role": row["role"],
            "graph_relation_type": graph_relation,
            "role_filter_eligible": filter_eligible,
            "mapping_policy_version": VERSION,
        })

    for key, codes in new_numeric_aliases.items():
        aliases[key].update(codes)

    return results


# ==========================================
# 5. B03 영향 확인
# ==========================================

def analyze_b03(b03_links, changes):
    change_map = {
        r["concept_id"]: r for r in changes
    }

    return [
        {
            **row,
            "concept_label": change_map[row["concept_id"]]["concept_label"],
            "era_code": change_map[row["concept_id"]]["era_code"],
            "b03_policy_id": B03_POLICY_ID,
            "b03_original_role": "TOPIC",
            "proposed_service_role": "SETTING",
            "action": "REPORT_ONLY",
            "existing_decision_changed": False,
        }
        for row in b03_links
        if row["concept_id"] in change_map
    ]


# ==========================================
# 6. 출처별 시대 비교
# ==========================================

def analyze_sources(
    eras, links, content_concepts, mappings
):
    link_map = {
        r["concept_id"]: r for r in links
    }

    keyword = defaultdict(set)
    keyword_exact = defaultdict(set)
    keyword_scope = defaultdict(set)

    llm = defaultdict(set)
    llm_roles = defaultdict(lambda: defaultdict(set))

    for row in content_concepts:
        link = link_map.get(row["concept_id"])

        if not link:
            continue

        cid = row["content_id"]
        code = link["era_code"]

        keyword[cid].add(code)

        if link["scope_related"]:
            keyword_scope[cid].add(code)
        else:
            keyword_exact[cid].add(code)

    for row in mappings:
        if (
            row["proposed_mapping_status"] != "MAPPED"
            or row["mapping_assumption"]
        ):
            continue

        cid = row["content_id"]
        code = row["proposed_era_code"]

        llm[cid].add(code)
        llm_roles[cid][row["role"]].add(code)

    common = set(keyword) & set(llm)

    differences = []
    comparison_counts = Counter()

    for cid in sorted(common):
        a = keyword[cid]
        b = llm[cid]

        # 범위가 다른 조선왕조 연결은
        # 엄격한 숫자 범위 비교에서 제외
        exact_a = keyword_exact[cid]

        status = R.compare_era_sets(eras, exact_a, b)
        comparison_counts[status] += 1

        if a == b and exact_a == a:
            continue

        differences.append({
            "content_id": cid,
            "keyword_era_codes": sorted(a),
            "keyword_exact_era_codes": sorted(exact_a),
            "keyword_scope_related_codes": sorted(keyword_scope[cid]),
            "llm_era_codes": sorted(b),
            "llm_setting_codes": sorted(llm_roles[cid]["setting"]),
            "llm_subject_codes": sorted(llm_roles[cid]["subject"]),
            "shared_era_codes": sorted(a & b),
            "keyword_only": sorted(a - b),
            "llm_only": sorted(b - a),
            "comparison_status": status,
            "potential_numeric_disagreement": (
                status == "POTENTIAL_NUMERIC_DISAGREEMENT"
            ),
            "action": "PRESERVE_BOTH",
            "automatic_conflict_decision": False,
        })

    stats = {
        "keyword_era_contents": len(keyword),
        "keyword_exact_mapping_contents": sum(
            bool(v) for v in keyword_exact.values()
        ),
        "llm_era_contents": len(llm),
        "both_source_contents": len(common),
        "union_contents_without_assumptions": len(
            set(keyword) | set(llm)
        ),
        "identical_era_sets": sum(
            keyword[cid] == llm[cid] for cid in common
        ),

        # 기존 06 적재기와 호환되는 행 수 필드
        "different_era_sets": len(differences),

        "comparison_status_counts": dict(comparison_counts),

        "potential_numeric_disagreements": (
            comparison_counts["POTENTIAL_NUMERIC_DISAGREEMENT"]
        ),

        "unresolved_or_partial_comparisons": (
            comparison_counts["UNRESOLVED_COMPARISON"]
            + comparison_counts["PARTIAL_COMPATIBILITY"]
        ),
    }

    return differences, stats


# ==========================================
# 7. 조선왕조 연결 및 보류 손실 확인
# ==========================================

def analyze_coverage(links, content_concepts, concepts, mappings):
    works_by_concept = defaultdict(set)

    for row in content_concepts:
        works_by_concept[row["concept_id"]].add(
            row["content_id"]
        )

    def era_works(code, include_scope=False):
        result = set()

        for row in links:
            if row["era_code"] != code:
                continue

            if row["scope_related"] and not include_scope:
                continue

            result.update(
                works_by_concept[row["concept_id"]]
            )

        return result

    joseon_exact = era_works("JOSEON")
    joseon_all = era_works("JOSEON", include_scope=True)

    joseon_related = set()

    for row in links:
        if row["era_code"] == "JOSEON" and row["scope_related"]:
            joseon_related.update(
                works_by_concept[row["concept_id"]]
            )

    # 현재 명시적 JOSEON 코드의 배경 매핑만 집계.
    # 하위 시대를 포함한 그래프 탐색 결과는 아직 아님.
    joseon_background = {
        row["content_id"]
        for row in mappings
        if row["proposed_era_code"] == "JOSEON"
        and row["role_filter_eligible"]
    }

    ambiguous_overlap = []

    for label, code in [
        ("조선", "JOSEON"),
        ("고려", "GORYEO"),
    ]:
        ids = [
            r["concept_id"]
            for r in concepts
            if r["concept_label"] == label
        ]

        works = set()

        for cid in ids:
            works.update(works_by_concept[cid])

        existing = era_works(code, include_scope=True)

        ambiguous_overlap.append({
            "concept_label": label,
            "era_code": code,
            "content_count": len(works),
            "already_connected": len(works & existing),
            "not_yet_connected": len(works - existing),
            "action": "KEEP_HELD",
        })

    return {
        "joseon": {
            "existing_keyword_contents": len(joseon_exact),
            "related_keyword_contents": len(joseon_related),
            "overlapping_contents": len(
                joseon_related & joseon_exact
            ),
            "net_added_contents": len(
                joseon_all - joseon_exact
            ),
            "total_keyword_discovery_contents": len(joseon_all),
            "llm_explicit_background_candidate_contents": len(
                joseon_background
            ),
        },
        "ambiguous_concept_overlap": ambiguous_overlap,
    }


# ==========================================
# 8. 검증
# ==========================================

def validate(
    eras, aliases, blocked,
    links, changes, mappings,
    related, concepts, unresolved
):
    for code, era in eras.items():
        R.ancestors(eras, code)

        if era["precision"] == "PARENT_ONLY":
            require(
                era["parent_era_code"] is not None
                and era["start_year"] is None
                and era["end_year_exclusive"] is None,
                f"세부 시대 범위 오류: {code}"
            )

    require(
        len({r["concept_id"] for r in links}) == len(links),
        "개념 시대 매핑 중복"
    )

    for row in links:
        require(row["era_code"] in eras, "시대 참조 오류")
        require(
            not row["strict_filter_eligible"],
            "키워드 배경 필터 사용 오류"
        )

        if not row["scope_related"]:
            require(
                normalize(row["concept_label"]) not in blocked,
                "보류 별칭이 연결에 포함됨"
            )

    for row in related:
        require(
            row["era_code"] in eras
            and not row["exact_alias"]
            and not row["graph_export"],
            "관련 시대 중복/참조 오류"
        )

    for codes in aliases.values():
        require(codes <= set(eras), "별칭 시대 참조 오류")

    require(
        len({r["setting_id"] for r in mappings}) == len(mappings),
        "시대 추출 ID 중복"
    )

    for row in mappings:
        mapped = row["proposed_mapping_status"] == "MAPPED"

        require(
            mapped == bool(row["proposed_era_code"]),
            "매핑 상태 불일치"
        )

        if mapped:
            require(
                row["proposed_era_code"] in eras,
                "작품 시대 참조 오류"
            )

        if row["role"] == "subject" or row["mapping_assumption"]:
            require(
                not row["role_filter_eligible"],
                "잘못된 배경 필터 후보"
            )

    base_roles = {
        r["concept_id"]: r["search_role"]
        for r in concepts
    }

    changed_ids = set()

    for row in changes:
        cid = row["concept_id"]

        require(cid not in changed_ids, "역할 변경 중복")
        changed_ids.add(cid)

        require(
            base_roles[cid] == "TOPIC"
            and row["old_role"] == "TOPIC"
            and row["new_role"] == "SETTING",
            "허용되지 않은 역할 변경"
        )

        require(
            eras[row["era_code"]]["era_kind"] != "EVENT",
            "EVENT 개념 역할 변경 오류"
        )

    require(
        len(links) + len(unresolved) == 269,
        "기존 269개 분류 결과 보존 실패"
    )


# ==========================================
# 9. 결과 집계
# ==========================================

def build_summary(
    rows, concepts, eras, alias_rows,
    links, changes, unresolved, related,
    mappings, b03_links, impact,
    source_stats, coverage, assume_short
):
    mapped = [
        r for r in mappings
        if r["proposed_mapping_status"] == "MAPPED"
    ]

    review = [
        r for r in unresolved
        if r["classification"] not in {
            "NON_ERA", "DURATION_EXCLUDED"
        }
    ]

    unmapped = Counter(
        r["normalized_label"]
        for r in mappings
        if r["proposed_mapping_status"] in {
            "UNMATCHED", "AMBIGUOUS"
        }
    )

    base_setting = sum(
        r["search_role"] == "SETTING" for r in concepts
    )

    return {
        "created_at": utc_now().isoformat(),
        "policy_version": VERSION,

        "input_concept_candidates": len(rows),
        "dictionary_concept_count": len(concepts),

        "era_count": len(eras),
        "era_kind_counts": dict(Counter(
            r["era_kind"] for r in eras.values()
        )),
        "era_precision_counts": dict(Counter(
            r["precision"] for r in eras.values()
        )),

        "alias_count": len(alias_rows),
        "searchable_alias_count": sum(
            r["searchable"] for r in alias_rows
        ),

        "concept_era_link_count": len(links),
        "scope_related_link_count": sum(
            r["scope_related"] for r in links
        ),

        "related_era_candidate_count": len(related),
        "unresolved_concept_count": len(unresolved),
        "review_unresolved_count": len(review),

        "role_change_count": len(changes),
        "role_change_counts": dict(Counter(
            f"{r['old_role']}->{r['new_role']}"
            for r in changes
        )),
        "event_role_change_count": sum(
            eras[r["era_code"]]["era_kind"] == "EVENT"
            for r in changes
        ),
        "existing_setting_count": base_setting,
        "proposed_setting_count": base_setting + len(changes),

        "concept_classification_counts": dict(Counter(
            r["classification"] for r in links
        )),

        "setting_input_count": len(mappings),

        "setting_mapping_counts": dict(Counter(
            r["proposed_mapping_status"] for r in mappings
        )),

        "setting_mapping_method_counts": dict(Counter(
            r["mapping_method"] for r in mapped
        )),

        "mapped_setting_count": len(mapped),
        "mapped_content_count": len({
            r["content_id"] for r in mapped
        }),

        "mapped_role_counts": dict(Counter(
            r["role"] for r in mapped
        )),

        "graph_relation_counts": dict(Counter(
            r["graph_relation_type"] for r in mapped
        )),

        "background_filter_candidate_count": sum(
            r["role_filter_eligible"] for r in mapped
        ),

        "assume_modern_short_decades": assume_short,
        "short_decade_assumption_count": sum(
            r["mapping_assumption"] for r in mapped
        ),

        "top_unresolved_concepts": review[:20],

        "top_unmapped_labels": [
            {"label": k, "count": v}
            for k, v in unmapped.most_common(20)
        ],

        "b03_impact": {
            "policy_id": B03_POLICY_ID,
            "original_role_version": "v2",
            "original_accepted_count": len(b03_links),
            "affected_link_count": len(impact),
            "affected_concept_count": len({
                r["concept_id"] for r in impact
            }),
            "affected_topic_count": len({
                r["topic_id"] for r in impact
            }),
            "existing_decisions_changed": False,
            "recalculation_executed": False,
        },

        "source_comparison": source_stats,
        "coverage_analysis": coverage,

        "approved_wikidata_qids": 0,
        "db_changed": False,
        "llm_api_called": False,
        "wikidata_api_called": False,
        "service_activated": False,
    }


# ==========================================
# 10. MAIN
# ==========================================

def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--assume-modern-short-decades",
        action="store_true"
    )

    args = parser.parse_args()
    assume_short = args.assume_modern_short_decades

    input_hash = sha256_file(INPUT)
    rules_hash = sha256_file(Path(R.__file__))

    rows = read_csv(INPUT)

    require(len(rows) == 269, "기존 입력 269행 불일치")

    (
        concepts, content_concepts, settings,
        b03_links, db_hashes
    ) = load_database(assume_short)

    content_counts = Counter(
        r["concept_id"] for r in content_concepts
    )

    (
        eras, aliases, blocked, links,
        changes, unresolved, related
    ) = build_dictionary(rows, concepts, content_counts)

    mappings = map_settings(
        settings, eras, aliases, blocked, assume_short
    )

    impact = analyze_b03(b03_links, changes)

    differences, source_stats = analyze_sources(
        eras, links, content_concepts, mappings
    )

    coverage = analyze_coverage(
        links, content_concepts, concepts, mappings
    )

    validate(
        eras, aliases, blocked, links, changes,
        mappings, related, concepts, unresolved
    )

    require(
        sha256_file(INPUT) == input_hash,
        "실행 중 입력 CSV 변경"
    )

    require(
        sha256_file(Path(R.__file__)) == rules_hash,
        "실행 중 시대 규칙 변경"
    )

    alias_rows = [
        {
            "normalized_alias": key,
            "era_code": code,
            "searchable": len(codes) == 1 and key not in blocked,
            "policy_version": VERSION,
        }
        for key, codes in sorted(aliases.items())
        for code in sorted(codes)
    ]

    summary = build_summary(
        rows, concepts, eras, alias_rows,
        links, changes, unresolved, related,
        mappings, b03_links, impact,
        source_stats, coverage, assume_short
    )

    run_id = (
        utc_now().strftime("%Y%m%dT%H%M%SZ")
        + "_" + uuid.uuid4().hex[:8]
    )

    summary["run_id"] = run_id

    OUTPUT.mkdir(parents=True, exist_ok=True)

    temp = OUTPUT / ("." + run_id + ".tmp")
    final = OUTPUT / run_id

    temp.mkdir(exist_ok=False)

    files = {
        "era_nodes.jsonl": [
            eras[k] for k in sorted(eras)
        ],
        "era_aliases.jsonl": alias_rows,
        "concept_era_links.jsonl": links,
        "related_era_candidates.jsonl": related,
        "setting_mapping.jsonl": mappings,
        "role_changes.jsonl": changes,
        "unresolved_concepts.jsonl": unresolved,
        "b03_impact.jsonl": impact,
        "source_differences.jsonl": differences,
    }

    for name, data in files.items():
        write_jsonl(temp / name, data)

    write_json(temp / "summary.json", summary)

    manifest = {
        "run_id": run_id,
        "policy_version": VERSION,
        "input_sha256": input_hash,
        "database_input_hashes": db_hashes,
        "script_sha256": sha256_file(Path(__file__)),
        "rules_sha256": rules_hash,

        "parameters": {
            "assume_modern_short_decades": assume_short,
            "base_role_version": "v2",
            "b03_policy_id": B03_POLICY_ID,
            "keyword_scope_related_discovery": True,
        },

        "output_hashes": {
            name: sha256_file(temp / name)
            for name in [*files, "summary.json"]
        },

        "status": "SUCCESS",
    }

    write_json(temp / "manifest.json", manifest)
    os.replace(temp, final)

    print("\n=== 시대 사전 생성 완료 ===")
    print(json.dumps(summary, ensure_ascii=False, indent=2))

    print("\n=== 조선시대 탐색 범위 ===")
    print(json.dumps(
        coverage["joseon"],
        ensure_ascii=False, indent=2
    ))

    print("\n=== 조선·고려 보류 작품 중복 확인 ===")

    for row in coverage["ambiguous_concept_overlap"]:
        print(
            row["concept_label"],
            "| 전체:", row["content_count"],
            "| 기존 연결:", row["already_connected"],
            "| 미연결:", row["not_yet_connected"]
        )

    print("\n=== B03 영향 ===")
    print("기존 채택:", len(b03_links))
    print("영향 관계:", len(impact))

    print("\n저장:", final)
    print("DB 변경 없음")
    print("기존 v2 및 B03 정책 보존")
    print("LLM 및 Wikidata API 호출 없음")


if __name__ == "__main__":
    main()
