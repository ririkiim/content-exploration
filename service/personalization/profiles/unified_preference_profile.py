# Combine stored preferences, behaviour signals and exploration history into one profile for reranking.

from datetime import datetime, timezone
from typing import Any

from .preference_profile import build_preference_profile
from service.personalization.features.preference_feature_mapping import build_feature_profile


# 1. 기본 설정
DEFAULT_HALF_LIFE_DAYS = 30.0

SUPPORTED_PREFERENCE_TYPES = (
    "content_type",
    "genre",
    "topic",
    "keyword",
    "entity_type",
    "exploration_style",
)


# 2. 초기 선호 프로필 정리
def normalize_stored_preferences(
    preference_profile: dict[str, Any],
) -> dict[str, Any]:
    """
    기존 build_preference_profile()의 결과를
    재랭킹에서 활용하기 쉬운 형태로 정리한다.

    explicit/implicit을 구분하여 보존한다.
    """

    result = {
        preference_type: {
            "explicit": [],
            "implicit": [],
        }
        for preference_type in SUPPORTED_PREFERENCE_TYPES
    }

    raw_profile = preference_profile.get("profile", {})

    for preference_type in SUPPORTED_PREFERENCE_TYPES:

        category = raw_profile.get(
            preference_type,
            {},
        )

        for source in ("explicit", "implicit"):

            for item in category.get(source, []):

                result[preference_type][source].append({
                    "preference_id": item.get("preference_id"),
                    "preference_value": item["preference_value"],
                    "target_content_type": item.get(
                        "target_content_type"
                    ),
                    "base_weight": float(
                        item["base_weight"]
                    ),
                    "decay_factor": float(
                        item["decay_factor"]
                    ),
                    "effective_weight": float(
                        item["effective_weight"]
                    ),
                    "updated_at": item.get("updated_at"),
                })

    return result


# 3. 행동 기반 대상별 관심 신호 정리
def normalize_behavioral_interests(
    interaction_profile: dict[str, Any],
) -> dict[str, list[dict[str, Any]]]:
    """
    상호작용 대상별 통합 신호를
    Entity / Content로 분리한다.

    explicit와 implicit 점수는 각각 보존한다.
    """

    entity_interests = []
    content_interests = []

    for signal in interaction_profile.get(
        "target_signals",
        [],
    ):

        target_type = signal["target_type"]

        item = {
            "target_id": signal["target_id"],
            "signal_score": float(
                signal["signal_score"]
            ),
            "signal_source": signal["signal_source"],
            "explicit_feedback": signal.get(
                "explicit_feedback"
            ),
            "explicit_score": (
                float(signal["explicit_score"])
                if signal.get("explicit_score") is not None
                else None
            ),
            "implicit_score": float(
                signal.get("implicit_score") or 0.0
            ),
        }

        if target_type == "entity":

            entity_interests.append({
                "entity_id": item["target_id"],
                **{
                    key: value
                    for key, value in item.items()
                    if key != "target_id"
                },
            })

        elif target_type == "content":

            content_interests.append({
                "content_id": item["target_id"],
                **{
                    key: value
                    for key, value in item.items()
                    if key != "target_id"
                },
            })

    entity_interests.sort(
        key=lambda item: (
            -item["signal_score"],
            item["entity_id"],
        )
    )

    content_interests.sort(
        key=lambda item: (
            -item["signal_score"],
            item["content_id"],
        )
    )

    return {
        "entity_interests": entity_interests,
        "content_interests": content_interests,
    }


# 4. 관계 탐색 이력 정리
def normalize_exploration_history(
    interaction_profile: dict[str, Any],
) -> list[dict[str, Any]]:
    """
    Content -> Entity -> Content 경로의
    사용자 반응을 정리한다.

    동일 경로의 집계 결과는 유지한다.
    """

    result = []

    for context in interaction_profile.get(
        "exploration_contexts",
        [],
    ):

        result.append({
            "source_content_id": context[
                "source_content_id"
            ],
            "selected_entity_id": context[
                "selected_entity_id"
            ],
            "recommended_content_id": context[
                "recommended_content_id"
            ],
            "impression_count": int(
                context.get("impression_count") or 0
            ),
            "select_count": int(
                context.get("select_count") or 0
            ),
            "view_count": int(
                context.get("view_count") or 0
            ),
            "latest_feedback": context.get(
                "latest_feedback"
            ),
            "session_count": int(
                context.get("session_count") or 0
            ),
        })

    result.sort(
        key=lambda item: (
            item["source_content_id"],
            item["selected_entity_id"],
            item["recommended_content_id"],
        )
    )

    return result


# 5. 통합 프로필 생성
def build_unified_preference_profile(
    external_user_key: str,
    *,
    database_url: str | None = None,
    reader_database_url: str | None = None,
    reference_time: datetime | None = None,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
) -> dict[str, Any]:
    """
    초기 선호 + 행동 기반 신호 + 탐색 경로를
    하나의 통합 프로필로 생성한다.

    반환 구조:
        external_user_key
        generated_at
        initial_preferences
        behavioral_preferences
        exploration_history
        metadata
    """

    if not isinstance(external_user_key, str):
        raise TypeError(
            "external_user_key는 문자열이어야 합니다."
        )

    external_user_key = external_user_key.strip()

    if not external_user_key:
        raise ValueError(
            "external_user_key는 비어 있을 수 없습니다."
        )

    if half_life_days <= 0:
        raise ValueError(
            "half_life_days는 0보다 커야 합니다."
        )

    if reference_time is None:
        reference_time = datetime.now(timezone.utc)

    elif reference_time.tzinfo is None:
        raise ValueError(
            "reference_time은 시간대 정보가 포함되어야 합니다."
        )

    # 5-1. 저장된 사용자 선호 조회
    stored_profile = build_preference_profile(
        external_user_key=external_user_key,
        half_life_days=half_life_days,
        database_url=database_url,
        reference_time=reference_time,
    )

    initial_preferences = normalize_stored_preferences(
        stored_profile
    )

    # 5-2. 사용자 행동 기반 신호 조회
    interaction_profile = build_feature_profile(
        external_user_key=external_user_key,
        database_url=database_url,
        reader_database_url=reader_database_url,
        reference_time=reference_time,
        half_life_days=half_life_days,
    )

    behavioral_preferences = (
        normalize_behavioral_interests(
            interaction_profile
        )
    )

    # 5-3. 관계 탐색 이력 정리
    exploration_history = normalize_exploration_history(
        interaction_profile
    )

    # 5-4. 통합 결과 반환
    return {
        "external_user_key": external_user_key,
        "generated_at": reference_time,
        "half_life_days": half_life_days,
        "initial_preferences": initial_preferences,
        "behavioral_preferences": behavioral_preferences,
        "exploration_history": exploration_history,
        "feature_signals": interaction_profile["feature_signals"],
        "metadata": {
            "stored_preference_count": stored_profile.get(
                "total_preference_count",
                0,
            ),
            "interaction_event_count": interaction_profile.get(
                "total_events",
                0,
            ),
            "entity_interest_count": len(
                behavioral_preferences["entity_interests"]
            ),
            "content_interest_count": len(
                behavioral_preferences["content_interests"]
            ),
            "exploration_path_count": len(
                exploration_history
            ),
        },
    }


# 6. 통합 프로필 출력
