"""V1/V3 의미 토픽 출력 검증.

- 실행 단위 출력 검증
- 실제 입력 스냅샷 기반 원문 검증
- 직접 근거와 참고 자료 구분
- 기존 개념 반복 및 토픽 중복 검사
- 작품별 키워드 ID 검증
- Anchor 후보 형식 검사
- 원본 응답 및 검토 정보 보존

의미적 관계의 타당성 자체를 확정하지 않는다.
"""

import json
import re
import unicodedata

from .prompt_v3 import TOPICS_DIR

from topic_normalization import (
    normalization_candidate,
    interpretation_review_flags,
)


VALID_TOPIC_TYPES = {
    "theme",
    "social_issue",
    "human_experience",
}

VALID_EVIDENCE_LEVELS = {
    "explicit",
    "inferred",
}

VALID_CONFIDENCE = {
    "high",
    "medium",
    "low",
}

MAX_TOPICS = 15


class InvalidOutputError(ValueError):
    """실행 단위 출력 구조 오류."""


# ==================================================
# 01. 기본 정규화
# ==================================================

def normalize_name(value):

    value = unicodedata.normalize(
        "NFKC", value
    )

    return " ".join(value.split())


def comparison_key(value):

    return re.sub(
        r"\s+",
        "",
        normalize_name(value),
    ).casefold()


# ==================================================
# 02. JSON 및 실행 단위 검증
# ==================================================

def parse_output(raw, expected_content_id):

    if not isinstance(raw, str) or not raw.strip():
        raise InvalidOutputError("빈 LLM 응답")

    text = re.sub(
        r"^```(?:json)?\s*|\s*```$",
        "",
        raw.strip(),
        flags=re.I,
    )

    try:
        data = json.loads(text)

    except json.JSONDecodeError as error:
        raise InvalidOutputError(
            f"JSON 파싱 실패: {error}"
        ) from error

    if not isinstance(data, dict):
        raise InvalidOutputError(
            "최상위 출력은 JSON 객체여야 합니다."
        )

    cid = data.get("content_id")

    if (
        type(cid) is not int
        or cid != expected_content_id
    ):
        raise InvalidOutputError(
            "content_id 불일치"
        )

    topics = data.get("topics")

    if not isinstance(topics, list):
        raise InvalidOutputError(
            "topics는 배열이어야 합니다."
        )

    if len(topics) > MAX_TOPICS:
        raise InvalidOutputError(
            "최대 토픽 개수 초과"
        )

    return data


def validate_topic_structure(topic, index):

    if not isinstance(topic, dict):
        raise InvalidOutputError(
            f"topics[{index}]는 객체여야 합니다."
        )

    required = (
        "name",
        "type",
        "evidence_quote",
        "evidence_source",
        "evidence",
        "evidence_level",
        "confidence",
    )

    for field in required:

        value = topic.get(field)

        if (
            not isinstance(value, str)
            or not value.strip()
        ):
            raise InvalidOutputError(
                f"topics[{index}].{field} 오류"
            )

    if topic["type"] not in VALID_TOPIC_TYPES:
        raise InvalidOutputError(
            f"topics[{index}].type 오류"
        )

    if topic["evidence_level"] not in (
        VALID_EVIDENCE_LEVELS
    ):
        raise InvalidOutputError(
            f"topics[{index}].evidence_level 오류"
        )

    if topic["confidence"] not in VALID_CONFIDENCE:
        raise InvalidOutputError(
            f"topics[{index}].confidence 오류"
        )


# ==================================================
# 03. 원문 근거 검증
# ==================================================

def validate_evidence(topic, source_snapshot):

    source_id = topic["evidence_source"]

    quote = topic["evidence_quote"]

    source = source_snapshot.get(source_id)

    flags = []
    hold_reasons = []

    if source is None:

        return None, [
            "unknown_evidence_source"
        ], [
            "unknown_evidence_source"
        ]

    source_text = source["text"]

    # 공백이나 문장부호를 수정하기 전 원문에서 검사한다.
    start = source_text.find(quote)

    exact_quote = start >= 0

    normalized_match = (
        bool(normalize_name(quote))
        and normalize_name(quote)
        in normalize_name(source_text)
    )

    quote_valid = (
        exact_quote or normalized_match
    )

    if not exact_quote:

        hold_reasons.append(
            "exact_quote_required"
        )

        if normalized_match:
            flags.append(
                "normalized_match_only"
            )

    if source["source_role"] != "direct":

        hold_reasons.append(
            "direct_evidence_required"
        )

    if source["source_type"] == (
        "table_of_contents"
    ):
        flags.append(
            "toc_scope_review"
        )

    if any(
        word in quote
        for word in (
            "통찰",
            "탐구",
            "성찰",
            "걸작",
            "호평",
        )
    ):
        flags.append(
            "critique_quote_review"
        )

    result = {
        "source_id": source_id,

        "source_type": source["source_type"],

        "source_role": source["source_role"],

        "source_url": source.get(
            "source_url"
        ),

        "source_revision_id": (
            str(source["revision_id"])
            if source.get("revision_id") is not None
            else None
        ),

        "evidence_quote": quote,

        "evidence_explanation": topic[
            "evidence"
        ],

        "exact_quote": exact_quote,

        "quote_valid": quote_valid,

        "quote_start": (
            start if exact_quote else None
        ),

        "quote_end": (
            start + len(quote)
            if exact_quote else None
        ),

        "validation_flags": list(
            dict.fromkeys(flags + hold_reasons)
        ),
    }

    return result, flags, hold_reasons


# ==================================================
# 04. 작품별 키워드 그룹 검증
# ==================================================

def validate_source_keywords(topic, candidates):

    allowed = {
        row["concept_id"]: row["label"]
        for row in candidates
    }

    raw_keywords = topic.get(
        "source_keywords", []
    )

    valid = []
    flags = []
    invalid = []

    if not isinstance(raw_keywords, list):

        return [], [
            "invalid_source_keywords_format"
        ], [raw_keywords]

    seen = set()

    for value in raw_keywords:

        if not isinstance(value, str):

            flags.append(
                "invalid_source_keyword_type"
            )

            invalid.append(value)

            continue

        if value not in allowed:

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

        # 명칭은 LLM이 생성한 값이 아니라
        # 실제 입력 목록의 명칭을 사용한다.
        valid.append({
            "concept_id": value,
            "label": allowed[value],
        })

    if len(valid) > 5:
        flags.append(
            "large_source_keyword_group"
        )

    return valid, flags, invalid


# ==================================================
# 05. Anchor 후보 검증
# ==================================================

def validate_anchors(topic):

    raw_anchors = topic.get(
        "anchor_concepts", []
    )

    valid = []
    invalid = []
    flags = []

    if not isinstance(raw_anchors, list):

        return [], [
            "invalid_anchor_format"
        ], [raw_anchors]

    topic_key = comparison_key(
        topic["name"]
    )

    seen = set()

    for anchor in raw_anchors:

        if (
            not isinstance(anchor, str)
            or not anchor.strip()
        ):

            invalid.append(anchor)

            flags.append(
                "invalid_anchor_value"
            )

            continue

        normalized = normalize_name(anchor)

        key = comparison_key(normalized)

        if key == topic_key:

            flags.append(
                "anchor_repeats_topic"
            )

            invalid.append(anchor)

            continue

        if key in seen:

            flags.append(
                "duplicate_anchor"
            )

            continue

        seen.add(key)

        valid.append({
            "original_name": anchor,

            "normalized_name": normalized,

            "mapping_status": "PENDING",

            "relation_status": "PROPOSED",
        })

    if len(valid) > 4:
        flags.append(
            "large_anchor_group"
        )

    return valid, flags, invalid


# ==================================================
# 06. 전체 응답 검증
# ==================================================

def validate_response(raw, input_record):

    payload = input_record["input_payload"]

    sources = input_record["source_snapshot"]

    expected_id = input_record["content_id"]

    is_v3 = (
        payload.get("task")
        == "semantic_expansion_v3"
    )

    parsed = parse_output(
        raw,
        expected_id,
    )

    known_names = {
        comparison_key(row["name"])

        for row in payload.get(
            "known_items", []
        )
    }

    candidates = payload.get(
        "source_keyword_candidates", []
    )

    known_names.update(
        comparison_key(row["label"])
        for row in candidates
    )

    seen_passed_names = set()

    results = []

    # 실행 전체의 필수 출력 구조를 먼저 검사한다.
    for index, topic in enumerate(
        parsed["topics"]
    ):
        validate_topic_structure(
            topic,
            index,
        )

    # 개별 후보 검증
    for index, topic in enumerate(
        parsed["topics"]
    ):

        flags = []
        hold_reasons = []
        reject_reasons = []

        name = topic["name"]

        key = comparison_key(name)

        normalized = normalization_candidate(
            topic
        )

        normalized_name = normalized[
            "candidate_name"
        ]

        # 기존 개념 자체를 반복했는지 확인
        if key in known_names:

            reject_reasons.append(
                "already_known_item"
            )

        if key in seen_passed_names:

            reject_reasons.append(
                "duplicate_topic_name"
            )

        if topic["confidence"] == "low":

            hold_reasons.append(
                "low_confidence"
            )

        # 원문 검증
        evidence, evidence_flags, evidence_holds = (
            validate_evidence(
                topic,
                sources,
            )
        )

        flags.extend(evidence_flags)

        hold_reasons.extend(evidence_holds)

        # 기존 해석 검토 플래그 재사용
        flags.extend(
            interpretation_review_flags(topic)
        )

        # V3 추가 데이터
        source_keywords = []

        anchors = []

        invalid_keywords = []

        invalid_anchors = []

        context_text = None

        if is_v3:

            context = topic.get("context")

            if (
                isinstance(context, str)
                and context.strip()
            ):
                context_text = context

            else:
                flags.append(
                    "missing_or_invalid_context"
                )

            if "source_keywords" not in topic:
                flags.append(
                    "missing_source_keywords"
                )

            if "anchor_concepts" not in topic:
                flags.append(
                    "missing_anchor_concepts"
                )

            (
                source_keywords,
                keyword_flags,
                invalid_keywords,
            ) = validate_source_keywords(
                topic,
                candidates,
            )

            flags.extend(keyword_flags)

            (
                anchors,
                anchor_flags,
                invalid_anchors,
            ) = validate_anchors(topic)

            flags.extend(anchor_flags)

        # 최종 코드 검증 상태
        if reject_reasons:

            validation_status = "REJECTED"

        elif hold_reasons:

            validation_status = "HELD"

        else:

            validation_status = "PASSED"

            seen_passed_names.add(key)

        exclusion_reasons = list(
            dict.fromkeys(
                reject_reasons + hold_reasons
            )
        )

        results.append({

            "topic_index": index,

            "original_name": name,

            "normalized_name": normalized_name,

            "topic_type": topic["type"],

            "context_text": context_text,

            "source_keywords": source_keywords,

            "anchor_concepts": anchors,

            "evidence_level": topic[
                "evidence_level"
            ],

            "confidence": topic[
                "confidence"
            ],

            "validation_status": (
                validation_status
            ),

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
                [evidence]
                if evidence is not None
                else []
            ),

            "invalid_source_keywords": (
                invalid_keywords
            ),

            "invalid_anchors": invalid_anchors,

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

        "invalid_keyword_count": sum(
            len(t["invalid_source_keywords"])
            for t in results
        ),

        "invalid_anchor_count": sum(
            len(t["invalid_anchors"])
            for t in results
        ),
    }

    return {
        "content_id": expected_id,

        "status": "SUCCESS",

        "parsed_response": parsed,

        "topics": results,

        "summary": summary,
    }