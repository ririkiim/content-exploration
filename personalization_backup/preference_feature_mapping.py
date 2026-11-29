
"""사용자 상호작용을 개인화 특성 신호로 변환한다.

입력:
    interaction_preference.build_interaction_profile()
    user_interaction.load_interaction_events()

출력:
    content_type, genre, topic, keyword,
    entity_type, exploration_style 신호

설계 원칙:
    - 원본 DB를 수정하지 않는다.
    - 초기 명시적 선호(user_preference)는 변경하지 않는다.
    - 실제 선택한 Entity와 관계 경로를 우선한다.
    - 콘텐츠 좋아요를 모든 연결 Entity의 좋아요로 해석하지 않는다.
    - 후보 생성 및 최종 재랭킹은 수행하지 않는다.
    - 가중치는 초기 실험값이며 검증된 최적값이 아니다.
"""

import json
from collections import defaultdict
from typing import Any

import psycopg
from psycopg.rows import dict_row

from personalization.user_interaction import (
    _database_url,
)

from personalization.interaction_to_preference import (
    build_interaction_profile,
    load_interaction_events,
)


# =========================================================
# 1. 설정
# =========================================================

FEATURE_WEIGHTS = {
    "content_type": 0.15,
    "genre": 0.25,
    "topic": 0.30,
    "keyword": 0.10,
    "entity_type": 0.15,
    "exploration_style": 0.20,
}

CONTENT_FEATURE_CAP = 0.6
IMPLICIT_FEATURE_CAP = 0.3
ENTITY_TYPE_FACTOR = 0.4
EXPLORATION_STYLE_FACTOR = 0.5
MAX_FEATURE_SCORE = 1.0

CONFIDENCE_WEIGHTS = {
    "high": 1.0,
    "medium": 0.7,
    "low": 0.4,
}

# 현재 프로젝트의 탐색 성향 분류
VALID_EXPLORATION_STYLES = {
    "creator",
    "performer",
    "context",
    "theme",
}

# content_entity.link_role의 초기 매핑.
# 실제 DB의 역할 값이 추가되면 확장할 수 있다.
ROLE_TO_STYLE = {
    "director": "creator",
    "writer": "creator",
    "author": "creator",
    "creator": "creator",
    "screenwriter": "creator",

    "cast": "performer",
    "actor": "performer",
    "actress": "performer",
    "performer": "performer",

    "subject": "theme",
    "theme": "theme",
    "about": "theme",

    "depicts": "context",
    "setting": "context",
    "based_on": "context",
    "historical_event": "context",
    "historical_period": "context",
    "location": "context",
}

VALID_CONTENT_TYPES = {"movie", "tv", "book"}


# =========================================================
# 2. 공통 함수
# =========================================================

def _normalize_text(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).strip().split())


def _parse_json(value: Any) -> Any:
    """psycopg가 디코딩한 JSONB와 문자열 JSON 모두 지원."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return None
    return value


def _extract_genres(value: Any) -> list[str]:
    """TMDb 장르 JSON의 일반적인 형태를 처리한다.

    지원 예:
        [{"id": 18, "name": "드라마"}]
        ["드라마", "스릴러"]
        {"genres": [{"name": "드라마"}]}
    """
    data = _parse_json(value)

    if isinstance(data, dict):
        data = data.get("genres", [])

    if not isinstance(data, list):
        return []

    names = set()

    for item in data:
        if isinstance(item, dict):
            name = item.get("name")
        elif isinstance(item, str):
            name = item
        else:
            continue

        name = _normalize_text(name)

        if name:
            names.add(name)

    return sorted(names)


def _clamp(value: float, limit: float) -> float:
    return max(-limit, min(limit, value))


def _valid_id(value: Any) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and value > 0
    )


def _get_feature_target_type(
    preference_type: str,
    content_type: str | None,
) -> str | None:
    """콘텐츠 유형에 종속적인 특성의 구분값을 반환한다.

    genre, topic, keyword는 콘텐츠 유형별로 분리한다.
    content_type 자체와 Entity 관련 선호는 공통으로 관리한다.
    """
    if preference_type in {"genre", "topic", "keyword"}:
        return content_type

    return None


# =========================================================
# 3. DB에서 특성 데이터 조회
# =========================================================

def load_feature_data(
    content_ids: list[int],
    entity_ids: list[int],
    path_pairs: list[tuple[int, int]],
    *,
    database_url: str | None = None,
) -> dict[str, Any]:
    """관찰된 콘텐츠·Entity·관계의 특성 데이터만 조회한다."""

    content_ids = sorted({
        value for value in content_ids if _valid_id(value)
    })

    entity_ids = sorted({
        value for value in entity_ids if _valid_id(value)
    })

    path_pairs = sorted({
        (content_id, entity_id)
        for content_id, entity_id in path_pairs
        if _valid_id(content_id) and _valid_id(entity_id)
    })

    data = {
        "contents": {},
        "genres": defaultdict(set),
        "topics": defaultdict(dict),
        "keywords": defaultdict(set),
        "entities": {},
        "path_roles": defaultdict(set),
    }

    with psycopg.connect(
        _database_url(database_url),
        row_factory=dict_row,
    ) as conn:

        if content_ids:

            rows = conn.execute(
                """
                SELECT content_id, content_type
                FROM content
                WHERE content_id = ANY(%s)
                """,
                (content_ids,),
            ).fetchall()

            for row in rows:
                data["contents"][row["content_id"]] = (
                    row["content_type"]
                )

            # 영화·드라마 장르
            rows = conn.execute(
                """
                SELECT content_id, genres
                FROM movie_detail
                WHERE content_id = ANY(%s)

                UNION ALL

                SELECT content_id, genres
                FROM tv_detail
                WHERE content_id = ANY(%s)
                """,
                (content_ids, content_ids),
            ).fetchall()

            for row in rows:
                for genre in _extract_genres(row["genres"]):
                    data["genres"][row["content_id"]].add(
                        genre
                    )

            # LLM 추출 토픽
            rows = conn.execute(
                """
                SELECT
                    ct.content_id,
                    ct.topic_id,
                    t.topic_name,
                    ct.confidence,
                    ct.evidence_level,
                    ct.quote_valid
                FROM content_topic ct
                JOIN topic t
                  ON t.topic_id = ct.topic_id
                WHERE ct.content_id = ANY(%s)
                """,
                (content_ids,),
            ).fetchall()

            for row in rows:
                topic_name = _normalize_text(
                    row["topic_name"]
                )

                if not topic_name:
                    continue

                # 인용 검증 실패로 명시된 토픽 제외
                if row["quote_valid"] is False:
                    continue

                confidence = _normalize_text(
                    row["confidence"]
                ).lower()

                quality = CONFIDENCE_WEIGHTS.get(
                    confidence,
                    0.4,
                )

                evidence_level = _normalize_text(
                    row["evidence_level"]
                ).lower()

                if evidence_level == "inferred":
                    quality *= 0.7

                content_topics = data["topics"][
                    row["content_id"]
                ]

                # 동일 토픽이 여러 번 추출되었다면
                # 가장 높은 품질만 반영
                content_topics[topic_name] = max(
                    content_topics.get(topic_name, 0.0),
                    quality,
                )

            # 콘텐츠 키워드
            rows = conn.execute(
                """
                SELECT
                    content_id,
                    keyword_name,
                    keyword_normalized
                FROM content_keyword
                WHERE content_id = ANY(%s)
                """,
                (content_ids,),
            ).fetchall()

            for row in rows:
                keyword = _normalize_text(
                    row["keyword_normalized"]
                    or row["keyword_name"]
                )

                if keyword:
                    data["keywords"][
                        row["content_id"]
                    ].add(keyword)

        if entity_ids:

            rows = conn.execute(
                """
                SELECT entity_id, entity_type
                FROM entity
                WHERE entity_id = ANY(%s)
                """,
                (entity_ids,),
            ).fetchall()

            for row in rows:
                data["entities"][row["entity_id"]] = (
                    row["entity_type"]
                )

        if path_pairs:

            source_ids = sorted({
                content_id for content_id, _ in path_pairs
            })

            selected_ids = sorted({
                entity_id for _, entity_id in path_pairs
            })

            pair_set = set(path_pairs)

            rows = conn.execute(
                """
                SELECT
                    content_id,
                    entity_id,
                    link_role,
                    fact_status
                FROM content_entity
                WHERE content_id = ANY(%s)
                  AND entity_id = ANY(%s)
                """,
                (source_ids, selected_ids),
            ).fetchall()

            for row in rows:
                pair = (
                    row["content_id"],
                    row["entity_id"],
                )

                if pair not in pair_set:
                    continue

                # 검증된 관계만 탐색 성향의 근거로 사용
                if row["fact_status"] != "verified":
                    continue

                role = _normalize_text(
                    row["link_role"]
                ).lower()

                if role in ROLE_TO_STYLE:
                    data["path_roles"][pair].add(role)

    return data


# =========================================================
# 4. 특성별 신호 계산
# =========================================================

def calculate_feature_signals(
    interaction_profile: dict[str, Any],
    feature_data: dict[str, Any],
    interaction_events: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """개별 대상 신호를 특성별 관심 신호로 변환한다."""

    contributions = defaultdict(list)

    def add(
        feature_type: str,
        feature_value: str,
        score: float,
        evidence: dict[str, Any],
        target_content_type: str | None = None,
    ) -> None:

        feature_value = _normalize_text(feature_value)

        if not feature_value or score == 0:
            return

        key = (
            feature_type,
            feature_value,
            target_content_type,
        )

        contributions[key].append({
            "score": score,
            "evidence": evidence,
        })

    # -----------------------------------------------------
    # 4-1. Content 특성
    # -----------------------------------------------------

    for signal in interaction_profile["target_signals"]:

        if signal["target_type"] != "content":
            continue

        content_id = signal["target_id"]

        content_type = feature_data["contents"].get(
            content_id
        )

        if not content_type:
            continue

        raw_score = float(signal["signal_score"])

        if signal["signal_source"] == "explicit":
            capped_score = _clamp(
                raw_score,
                CONTENT_FEATURE_CAP,
            )
        else:
            capped_score = _clamp(
                raw_score,
                IMPLICIT_FEATURE_CAP,
            )

        if capped_score == 0:
            continue

        evidence = {
            "source": "content_interaction",
            "content_id": content_id,
            "signal_source": signal["signal_source"],
        }

        # 콘텐츠 유형
        if content_type in VALID_CONTENT_TYPES:
            add(
                "content_type",
                content_type,
                capped_score * FEATURE_WEIGHTS[
                    "content_type"
                ],
                evidence,
            )

        # 장르
        genres = feature_data["genres"].get(
            content_id,
            set(),
        )

        if genres:
            share = (
                capped_score
                * FEATURE_WEIGHTS["genre"]
                / len(genres)
            )

            for genre in genres:
                add(
                    "genre",
                    genre,
                    share,
                    evidence,
                    target_content_type=_get_feature_target_type(
                        "genre",
                        content_type,
                    ),
                )

        # 토픽
        topics = feature_data["topics"].get(
            content_id,
            {},
        )

        total_quality = sum(topics.values())

        if total_quality > 0:
            for topic_name, quality in topics.items():

                share = (
                    capped_score
                    * FEATURE_WEIGHTS["topic"]
                    * quality
                    / total_quality
                )

                add(
                    "topic",
                    topic_name,
                    share,
                    evidence,
                    target_content_type=_get_feature_target_type(
                        "topic",
                        content_type,
                    ),
                )

        # 키워드
        keywords = feature_data["keywords"].get(
            content_id,
            set(),
        )

        if keywords:
            share = (
                capped_score
                * FEATURE_WEIGHTS["keyword"]
                / len(keywords)
            )

            for keyword in keywords:
                add(
                    "keyword",
                    keyword,
                    share,
                    evidence,
                    target_content_type=_get_feature_target_type(
                        "keyword",
                        content_type,
                    ),
                )

    # -----------------------------------------------------
    # 4-2. Entity 유형 선호
    # -----------------------------------------------------

    for signal in interaction_profile["target_signals"]:

        if signal["target_type"] != "entity":
            continue

        entity_id = signal["target_id"]

        entity_type = feature_data["entities"].get(
            entity_id
        )

        if not entity_type:
            continue

        raw_score = float(signal["signal_score"])

        score = (
            raw_score
            * ENTITY_TYPE_FACTOR
            * FEATURE_WEIGHTS["entity_type"]
        )

        add(
            "entity_type",
            entity_type,
            score,
            {
                "source": "entity_interaction",
                "entity_id": entity_id,
                "signal_source": signal["signal_source"],
            },
        )

    # -----------------------------------------------------
    # 4-3. Entity 선택 이벤트에서 탐색 성향 추론
    # -----------------------------------------------------

    # 동일 세션·출발 콘텐츠·Entity 선택은 한 번만 반영
    selected_paths = set()

    for event in interaction_events:

        if (
            event["target_type"] != "entity"
            or event["event_type"] != "select"
        ):
            continue

        source_content_id = event["source_content_id"]
        entity_id = event["entity_id"]

        if (
            not _valid_id(source_content_id)
            or not _valid_id(entity_id)
        ):
            continue

        selected_paths.add((
            event["session_id"],
            source_content_id,
            entity_id,
        ))

    # Entity 대상별 통합 신호
    entity_signals = {
        signal["target_id"]: signal
        for signal in interaction_profile["target_signals"]
        if signal["target_type"] == "entity"
    }

    # 동일 Entity와 스타일에 대해 과도한 반복 반영 방지
    style_evidence = defaultdict(set)

    for session_id, source_id, entity_id in selected_paths:

        signal = entity_signals.get(entity_id)

        if signal is None:
            continue

        # 명시적 싫어요 등 부정 평가가 있으면
        # 해당 Entity를 긍정적인 탐색 성향 근거로 사용하지 않음
        if float(signal["signal_score"]) <= 0:
            continue

        pair = (source_id, entity_id)

        for role in feature_data["path_roles"].get(
            pair,
            set(),
        ):
            style = ROLE_TO_STYLE.get(role)

            if style not in VALID_EXPLORATION_STYLES:
                continue

            style_evidence[
                (entity_id, style)
            ].add((
                str(session_id),
                source_id,
                entity_id,
            ))

    for (entity_id, style), paths in style_evidence.items():

        signal = entity_signals[entity_id]

        # 선택 행동에서 발생한 암묵적 관심만 사용
        implicit_score = max(
            0.0,
            float(signal["implicit_score"]),
        )

        if implicit_score == 0:
            continue

        score = (
            implicit_score
            * EXPLORATION_STYLE_FACTOR
            * FEATURE_WEIGHTS["exploration_style"]
        )

        add(
            "exploration_style",
            style,
            score,
            {
                "source": "selected_relation",
                "entity_id": entity_id,
                "selected_paths": sorted(
                    paths,
                    key=lambda item: (
                        item[0],
                        item[1],
                        item[2],
                    ),
                ),
            },
        )

    # -----------------------------------------------------
    # 4-4. 특성별 합산
    # -----------------------------------------------------

    results = []

    for (
        feature_type,
        feature_value,
        target_content_type,
    ), items in contributions.items():

        total_score = sum(
            item["score"] for item in items
        )

        results.append({
            "preference_type": feature_type,
            "preference_value": feature_value,
            "target_content_type": target_content_type,
            "score": round(
                _clamp(
                    total_score,
                    MAX_FEATURE_SCORE,
                ),
                4,
            ),
            "evidence_count": len(items),
            "evidence": [
                item["evidence"] for item in items
            ],
        })

    return sorted(
        results,
        key=lambda item: (
            -abs(item["score"]),
            item["preference_type"],
            item["preference_value"],
            item["target_content_type"] or "",
        ),
    )


# =========================================================
# 5. 전체 특성 프로필 생성
# =========================================================

def build_feature_profile(
    external_user_key: str,
    *,
    database_url: str | None = None,
) -> dict[str, Any]:
    """상호작용 기반 특성 프로필을 생성한다."""

    interaction_profile = build_interaction_profile(
        external_user_key,
        database_url=database_url,
    )

    interaction_events = load_interaction_events(
        external_user_key,
        database_url=database_url,
    )

    target_signals = interaction_profile[
        "target_signals"
    ]

    content_ids = [
        signal["target_id"]
        for signal in target_signals
        if signal["target_type"] == "content"
    ]

    entity_ids = [
        signal["target_id"]
        for signal in target_signals
        if signal["target_type"] == "entity"
    ]

    # Entity를 선택한 직후에도 탐색 성향을 계산할 수 있도록
    # Entity 선택 이벤트에서 직접 경로를 수집한다.
    path_pairs = [
        (
            event["source_content_id"],
            event["entity_id"],
        )
        for event in interaction_events
        if (
            event["target_type"] == "entity"
            and event["event_type"] == "select"
            and _valid_id(event["source_content_id"])
            and _valid_id(event["entity_id"])
        )
    ]

    feature_data = load_feature_data(
        content_ids=content_ids,
        entity_ids=entity_ids,
        path_pairs=path_pairs,
        database_url=database_url,
    )

    feature_signals = calculate_feature_signals(
        interaction_profile,
        feature_data,
        interaction_events,
    )

    return {
        "external_user_key": external_user_key,
        "total_events": interaction_profile[
            "total_events"
        ],
        "target_signals": target_signals,
        "exploration_contexts": interaction_profile[
            "exploration_contexts"
        ],
        "feature_signals": feature_signals,
    }


# =========================================================
# 6. 결과 출력
# =========================================================

def print_feature_profile(
    profile: dict[str, Any],
) -> None:

    print(
        "\n========== 개인화 특성 신호 프로필 =========="
    )

    print("사용자:", profile["external_user_key"])
    print("이벤트 수:", profile["total_events"])

    print("\n[특성별 선호 신호]")

    if not profile["feature_signals"]:
        print("계산된 특성 신호가 없습니다.")

    for item in profile["feature_signals"]:

        target_type = (
            item["target_content_type"]
            if item["target_content_type"] is not None
            else "all"
        )

        print(
            f"{item['preference_type']:20s} "
            f"{item['preference_value']:25s} "
            f"target={target_type:8s} "
            f"score={item['score']:+.4f} "
            f"evidence={item['evidence_count']}"
        )

    print("\n[탐색 맥락]")

    for item in profile["exploration_contexts"]:

        print(
            f"{item['source_content_id']} "
            f"-> {item['selected_entity_id']} "
            f"-> {item['recommended_content_id']}, "
            f"feedback={item['latest_feedback']}"
        )
