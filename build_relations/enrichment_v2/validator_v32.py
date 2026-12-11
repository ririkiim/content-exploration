"""V3.2 의미 토픽 및 시대정보 검증.

- 기존 validator의 검증 함수 재사용
- 임시 keyword_id를 원본 term 정보로 복원
- 복수 근거 개별 검증
- 원본 LLM 출력 보존
- DB 변경 없음
"""

from . import validator as base

from .input_builder import sha256_json

import unicodedata

from .prompt_v32 import INPUT_SCHEMA_VERSION

VALIDATOR_VERSION = "semantic-validator-v3.2"

MAX_ANCHORS = 4

VALID_SETTING_ROLES = {
    "setting",
    "subject",
}


# ==========================================
# 01. 입력 매핑 검증
# ==========================================

def load_keyword_map(input_record):

    keyword_map = input_record[
        "audit_payload"
    ]["keyword_selection"]["keyword_map"]

    stable_mapping = {

        number: {

            "term_id": item["term_id"],

            "label": item["label"],

            "sources": item["sources"],
        }

        for number, item in keyword_map.items()
    }

    if (

        sha256_json(stable_mapping)

        != input_record["keyword_mapping_hash"]

    ):

        raise ValueError(
            "키워드 번호 매핑 해시 불일치"
        )

    candidates = input_record[
        "input_payload"
    ]["source_keyword_candidates"]

    expected = {

        str(row["keyword_id"]): row["label"]

        for row in candidates
    }

    actual = {

        number: item["label"]

        for number, item in keyword_map.items()
    }

    if (

        expected != actual

        or len(expected) != len(candidates)

    ):

        raise ValueError(
            "입력 후보와 번호 매핑 불일치"
        )

    return keyword_map


# ==========================================
# 02. 키워드 번호 복원
# ==========================================

def validate_source_keywords(
    topic,
    keyword_map,
):

    raw = topic.get("source_keywords")

    valid = []
    flags = []
    invalid = []

    if not isinstance(raw, list):

        return [], [
            "invalid_source_keywords_format"
        ], [raw]

    seen = set()

    for value in raw:

        if type(value) is not int:

            flags.append(
                "invalid_source_keyword_type"
            )

            invalid.append(value)

            continue

        item = keyword_map.get(str(value))

        if item is None:

            flags.append(
                "unknown_source_keyword_id"
            )

            invalid.append(value)

            continue

        if value in seen:

            flags.append(
                "duplicate_source_keyword"
            )

            continue

        seen.add(value)

        concept_ids = item[
            "concept_ids_at_extraction"
        ]

        valid.append({

            "keyword_id": value,

            "term_id": item["term_id"],

            "label": item["label"],

            "sources": item["sources"],

            "concept_ids_at_extraction": (
                concept_ids
            ),

            "mapping_status": (
                "SNAPSHOT"
                if len(concept_ids) == 1
                else "UNRESOLVED"
            ),
        })

    if len(valid) > 5:

        flags.append(
            "large_source_keyword_group"
        )

    return valid, flags, invalid


# ==========================================
# 03. 기본 토픽 구조 검사
# ==========================================

def validate_topic_structure(
    topic,
    index,
):

    if not isinstance(topic, dict):

        raise base.InvalidOutputError(
            f"topics[{index}] 형식 오류"
        )

    for field in (

        "name",

        "type",

        "context",

        "evidence_level",

        "confidence",

    ):

        value = topic.get(field)

        if (

            not isinstance(value, str)

            or not value.strip()

        ):

            raise base.InvalidOutputError(
                f"topics[{index}].{field} 오류"
            )

    if topic["type"] not in (
        base.VALID_TOPIC_TYPES
    ):

        raise base.InvalidOutputError(
            f"topics[{index}].type 오류"
        )

    if topic["confidence"] not in (
        base.VALID_CONFIDENCE
    ):

        raise base.InvalidOutputError(
            f"topics[{index}].confidence 오류"
        )

    if topic["evidence_level"] not in (
        base.VALID_EVIDENCE_LEVELS
    ):

        raise base.InvalidOutputError(
            f"topics[{index}].evidence_level 오류"
        )

    for field in (

        "source_keywords",

        "anchor_concepts",

        "evidence_records",

    ):

        if not isinstance(
            topic.get(field),
            list,
        ):

            raise base.InvalidOutputError(
                f"topics[{index}].{field} 배열 오류"
            )


# ==========================================
# 04. 복수 원문 근거 검증
# ==========================================

def validate_evidence_records(
    topic,
    sources,
):

    valid = []
    invalid = []
    flags = []
    hold_reasons = []

    seen = set()

    raw_records = topic["evidence_records"]

    for index, row in enumerate(raw_records):

        if not isinstance(row, dict):

            invalid.append({
                "index": index,
                "raw": row,
                "reasons": [
                    "invalid_evidence_format"
                ],
            })

            continue

        fields = (

            "evidence_source",

            "evidence_quote",

            "evidence",

        )

        if not all(

            isinstance(row.get(field), str)

            and row[field].strip()

            for field in fields

        ):

            invalid.append({

                "index": index,

                "raw": row,

                "reasons": [
                    "invalid_evidence_fields"
                ],
            })

            continue

        key = (

            row["evidence_source"],

            row["evidence_quote"],
        )

        if key in seen:

            flags.append(
                "duplicate_evidence"
            )

            continue

        seen.add(key)

        # V3의 검증 함수는 근거 하나를 처리한다.
        # V3.1에서는 이를 근거 개수만큼 실행한다.

        record, ev_flags, ev_holds = (
            base.validate_evidence(
                row,
                sources,
            )
        )

        flags.extend(ev_flags)

        if record is None or ev_holds:

            invalid.append({

                "index": index,

                "raw": row,

                "record": record,

                "reasons": ev_holds,
            })

            continue

        valid.append(record)

    if not valid:

        hold_reasons.append(
            "no_valid_direct_evidence"
        )

    if invalid:

        flags.append(
            "invalid_evidence_present"
        )

        # 여러 근거를 종합해야 성립하는 토픽일 수 있으므로
        # 일부 근거가 잘못되면 보수적으로 보류한다.

        hold_reasons.append(
            "partial_evidence_failure"
        )

    if len(valid) > 3:

        flags.append(
            "large_evidence_group"
        )

    return (
        valid,
        invalid,
        flags,
        hold_reasons,
    )

# ==========================================
# V3.2 시대정보 검증
# ==========================================

def normalize_setting_label(value):

    return " ".join(
        unicodedata.normalize(
            "NFC", value
        ).casefold().split()
    )


def validate_historical_settings(
    raw_settings,
    input_record,
):

    if not isinstance(raw_settings, list):

        raise base.InvalidOutputError(
            "historical_settings must be a list"
        )

    sources = input_record["source_snapshot"]

    results = []

    seen_valid = set()

    required_fields = {
        "label",
        "role",
        "evidence_source",
        "evidence_quote",
    }

    for index, row in enumerate(raw_settings):

        rejects = []
        holds = []
        flags = []

        # ----------------------------------
        # A. 출력 형식 검증
        # ----------------------------------

        if not isinstance(row, dict):

            results.append({
                "setting_index": index,
                "validation_status": "REJECTED",
                "exclusion_reasons": [
                    "invalid_setting_format"
                ],
                "semantic_review_status": (
                    "NOT_REVIEWED"
                ),
                "raw_setting": row,
            })

            continue

        missing = required_fields - set(row)

        unexpected = set(row) - required_fields

        if missing:

            rejects.append(
                "missing_required_fields"
            )

        if unexpected:

            rejects.append(
                "unexpected_fields"
            )

        label = row.get("label")
        role = row.get("role")
        source_id = row.get("evidence_source")
        quote = row.get("evidence_quote")

        fields = {
            "label": label,
            "role": role,
            "evidence_source": source_id,
            "evidence_quote": quote,
        }

        invalid_fields = [
            field
            for field, value in fields.items()
            if not isinstance(value, str)
            or not value.strip()
        ]

        if invalid_fields:

            rejects.extend(
                f"invalid_{field}"
                for field in invalid_fields
            )

        # ----------------------------------
        # B. 시대 표현 및 역할 검증
        # ----------------------------------

        normalized_label = None

        if isinstance(label, str):

            normalized_label = (
                normalize_setting_label(label)
            )

        if (
            not isinstance(role, str)
            or role not in VALID_SETTING_ROLES
        ):

            rejects.append(
                "invalid_setting_role"
            )

        label_in_quote = (
            isinstance(label, str)
            and bool(label.strip())
            and isinstance(quote, str)
            and label in quote
        )

        if not label_in_quote:

            holds.append(
                "label_not_in_evidence_quote"
            )

        # ----------------------------------
        # C. 원문 근거 검증
        # ----------------------------------

        source = None

        if isinstance(source_id, str):

            source = sources.get(source_id)

        quote_start = None
        quote_end = None

        quote_valid = False

        if source is None:

            holds.append(
                "unknown_evidence_source"
            )

        elif source.get("source_role") != "direct":

            holds.append(
                "reference_source_not_allowed"
            )

        else:

            source_text = source.get("text")

            if (
                isinstance(source_text, str)
                and isinstance(quote, str)
                and quote.strip()
            ):

                offset = source_text.find(quote)

                if offset >= 0:

                    quote_valid = True

                    quote_start = offset

                    quote_end = (
                        offset + len(quote)
                    )

                else:

                    holds.append(
                        "evidence_quote_not_found"
                    )

            else:

                holds.append(
                    "invalid_evidence_text"
                )

        # 목차만으로 서사 배경을 확정하지 않음

        if (
            source_id == "table_of_contents"
            and role == "setting"
        ):

            holds.append(
                "toc_setting_not_allowed"
            )

        # ----------------------------------
        # D. 중복 검증
        # ----------------------------------

        key = None

        if (
            normalized_label
            and isinstance(role, str)
        ):

            key = (
                normalized_label,
                role,
            )

            if key in seen_valid:

                rejects.append(
                    "duplicate_historical_setting"
                )

        # ----------------------------------
        # E. 최종 상태
        # ----------------------------------

        if rejects:

            status = "REJECTED"

        elif holds:

            status = "HELD"

        else:

            status = "PASSED"

            seen_valid.add(key)

        reasons = list(
            dict.fromkeys(
                rejects + holds
            )
        )

        results.append({

            "setting_index": index,

            "original_label": label,

            "normalized_label": (
                normalized_label
            ),

            "role": role,

            "evidence_source": source_id,

            "evidence_quote": quote,

            "label_in_quote": label_in_quote,

            "quote_valid": quote_valid,

            "quote_start": quote_start,

            "quote_end": quote_end,

            "source_url": (
                source.get("source_url")
                if source
                else None
            ),

            "revision_id": (
                source.get("revision_id")
                if source
                else None
            ),

            # 시대 사전 매핑은 별도 단계

            "era_code": None,

            "validation_status": status,

            "semantic_review_status": (
                "NOT_REVIEWED"
            ),

            "review_flags": flags,

            "exclusion_reasons": reasons,

            "raw_setting": row,
        })

    return results

# ==========================================
# 05. 전체 응답 검증
# ==========================================

def validate_response(
    raw,
    input_record,
):

    if input_record[
        "input_schema_version"
    ] != INPUT_SCHEMA_VERSION:

        raise ValueError(
            "V3.2 입력 버전 불일치"
        )

    payload = input_record["input_payload"]

    sources = input_record["source_snapshot"]

    expected_id = input_record["content_id"]

    parsed = base.parse_output(
        raw,
        expected_id,
    )

    if "historical_settings" not in parsed:
        raise base.InvalidOutputError("historical_settings 필드 누락")

    if set(parsed) != {"content_id", "topics", "historical_settings"}:
        raise base.InvalidOutputError("정의되지 않은 최상위 필드")

    setting_results = validate_historical_settings(
        parsed["historical_settings"], input_record
    )

    keyword_map = load_keyword_map(
        input_record
    )

    known_names = {

        base.comparison_key(row["name"])

        for row in payload.get(
            "known_items", []
        )
    }

    # 선택용 키워드도 기존 개념 중복 검사에 포함한다.
    known_names.update(
        base.comparison_key(row["label"])
        for row in keyword_map.values()
    )

    seen_passed = set()

    results = []

    for index, topic in enumerate(
        parsed["topics"]
    ):

        validate_topic_structure(
            topic,
            index,
        )

    for index, topic in enumerate(
        parsed["topics"]
    ):

        flags = []
        holds = []
        rejects = []

        name = topic["name"]

        key = base.comparison_key(name)

        if key in known_names:

            rejects.append(
                "already_known_item"
            )

        if key in seen_passed:

            rejects.append(
                "duplicate_topic_name"
            )

        if topic["confidence"] == "low":

            holds.append(
                "low_confidence"
            )

        (
            evidence_records,
            invalid_evidence,
            ev_flags,
            ev_holds,

        ) = validate_evidence_records(
            topic,
            sources,
        )

        flags.extend(ev_flags)

        holds.extend(ev_holds)

        # 기존 단일 근거 기반 정규화 함수를
        # 호환 형식으로 호출한다.

        legacy_topic = {

            **topic,

            "evidence_quote": "\n".join(

                row["evidence_quote"]

                for row in evidence_records
            ),

            "evidence": "\n".join(

                row["evidence_explanation"]

                for row in evidence_records
            ),

            "evidence_source": (

                evidence_records[0]["source_id"]

                if evidence_records

                else ""
            ),
        }

        normalized = base.normalization_candidate(
            legacy_topic
        )

        flags.extend(
            base.interpretation_review_flags(
                legacy_topic
            )
        )

        (
            keywords,
            keyword_flags,
            invalid_keywords,

        ) = validate_source_keywords(
            topic,
            keyword_map,
        )

        flags.extend(keyword_flags)

        (
            anchors,
            anchor_flags,
            invalid_anchors,

        ) = base.validate_anchors(topic)

        flags.extend(anchor_flags)

        if len(topic["anchor_concepts"]) > MAX_ANCHORS:
            holds.append("anchor_limit_exceeded")
            flags.append("more_than_four_anchors")

        if rejects:

            status = "REJECTED"

        elif holds:

            status = "HELD"

        else:

            status = "PASSED"

            seen_passed.add(key)

        exclusion_reasons = list(
            dict.fromkeys(rejects + holds)
        )

        results.append({

            "topic_index": index,

            "original_name": name,

            "normalized_name": (
                normalized["candidate_name"]
            ),

            "topic_type": topic["type"],

            "context_text": topic["context"],

            "source_keywords": keywords,

            "anchor_concepts": anchors,

            "evidence_level": (
                topic["evidence_level"]
            ),

            "confidence": topic["confidence"],

            "validation_status": status,

            "semantic_review_status": (
                "NOT_REVIEWED"
            ),

            "review_flags": list(
                dict.fromkeys(
                    flags + exclusion_reasons
                )
            ),

            "exclusion_reasons": (
                exclusion_reasons
            ),

            "evidence_records": (
                evidence_records
            ),

            "invalid_evidence_records": (
                invalid_evidence
            ),

            "invalid_source_keywords": (
                invalid_keywords
            ),

            "invalid_anchors": (
                invalid_anchors
            ),

            "raw_topic": topic,
        })

    summary = {

        "total_topics": len(results),

        "passed_topics": sum(

            t["validation_status"] == "PASSED"

            for t in results
        ),

        "held_topics": sum(

            t["validation_status"] == "HELD"

            for t in results
        ),

        "rejected_topics": sum(

            t["validation_status"] == "REJECTED"

            for t in results
        ),

        "topics_with_keyword_group": sum(

            bool(t["source_keywords"])

            for t in results
        ),

        "topics_with_anchors": sum(

            bool(t["anchor_concepts"])

            for t in results
        ),

        "topics_with_multiple_evidence": sum(

            len(t["evidence_records"]) > 1

            for t in results
        ),

        "valid_evidence_count": sum(

            len(t["evidence_records"])

            for t in results
        ),

        "invalid_evidence_count": sum(

            len(t["invalid_evidence_records"])

            for t in results
        ),

        "invalid_keyword_count": sum(

            len(t["invalid_source_keywords"])

            for t in results
        ),

        "invalid_anchor_count": sum(

            len(t["invalid_anchors"])

            for t in results
        ),
    }

    summary.update({
        "total_historical_settings": len(setting_results),
        "passed_historical_settings": sum(
            r["validation_status"] == "PASSED" for r in setting_results
        ),
        "held_historical_settings": sum(
            r["validation_status"] == "HELD" for r in setting_results
        ),
        "rejected_historical_settings": sum(
            r["validation_status"] == "REJECTED" for r in setting_results
        ),
    })

    return {

        "validator_version": VALIDATOR_VERSION,
        "historical_settings": setting_results,

        "content_id": expected_id,

        "status": "SUCCESS",

        "parsed_response": parsed,

        "topics": results,

        "summary": summary,
    }