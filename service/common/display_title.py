import re
import unicodedata
from typing import Any


DISPLAY_TITLE_VERSION = "display-title-v1"


# =========================================================
# 1. 제목 정제 정책
# =========================================================

ALLOWED_AUTHOR_BASES = frozenset({
    "EXPLICIT",
    "INFERRED_BARE",
})

DESCRIPTIVE_SUFFIX_TYPES = frozenset({
    "소설",
    "장편소설",
    "중편소설",
    "단편소설",
    "소설집",
    "단편소설집",
    "중단편소설집",
    "동화",
    "장편동화",
    "동화집",
    "시집",
    "에세이",
    "수필집",
    "산문집",
    "평론집",
    "만화",
})


# =========================================================
# 2. 문자열 처리
# =========================================================

def normalize_whitespace(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def normalize_for_match(value: str) -> str:
    """
    문자열 비교 전용 정규화.

    실제 표시 제목이나 DB 원본에는 적용하지 않는다.
    """
    value = unicodedata.normalize("NFC", value)
    return normalize_whitespace(value)


def normalize_colon_spacing(title: str) -> str:
    """
    콜론 앞뒤 공백을 정리한다.

    콜론이 여러 개 존재하는 복합 제목이나
    영문 제목 구성 요소는 보수적으로 유지한다.
    """
    if title.count(":") != 1:
        return title

    main, suffix = title.split(":", 1)

    main = main.strip()
    suffix = suffix.strip()

    if not main or not suffix:
        return title

    # Re: 등의 영문 제목 구성 요소 보호
    if re.fullmatch(r"[A-Za-z]+", main):
        return title

    # URL 및 유사 표현 보호
    if suffix.startswith("//"):
        return title

    # 시간 표기 보호
    if main[-1].isdigit() and suffix[0].isdigit():
        return title

    return f"{main}: {suffix}"


# =========================================================
# 3. 저자 정보 추출
# =========================================================

def extract_author_names(
    contributors: Any,
) -> set[str]:
    """
    serving_v1.content.contributors의 JSONB 구조에서
    저자 이름만 추출한다.

    psycopg의 기본 JSONB 역직렬화 결과인
    list[dict]를 입력으로 사용한다.
    """
    if not isinstance(contributors, list):
        return set()

    names = set()

    for contributor in contributors:

        if not isinstance(contributor, dict):
            continue

        if contributor.get("role") != "author":
            continue

        if contributor.get("role_basis") not in ALLOWED_AUTHOR_BASES:
            continue

        name = contributor.get("name")

        if not isinstance(name, str):
            continue

        name = normalize_for_match(name)

        if name:
            names.add(name)

    return names


# =========================================================
# 4. 서술형 접미사 검사
# =========================================================

def is_descriptive_suffix(
    suffix: str,
    author_names: set[str],
) -> bool:
    """
    접미사 전체가 다음 형태일 때만 True.

        저자명 + 공백 + 허용된 작품 유형

    부분 문자열 일치나 유사도 비교는 사용하지 않는다.
    """
    normalized_suffix = normalize_for_match(suffix)

    for author_name in author_names:
        for suffix_type in DESCRIPTIVE_SUFFIX_TYPES:

            expected = f"{author_name} {suffix_type}"

            if normalized_suffix == expected:
                return True

    return False


# =========================================================
# 5. 표시용 제목 생성
# =========================================================

def build_display_title(
    title: str | None,
    content_type: str,
    contributors: Any = None,
) -> str | None:
    """
    사용자에게 표시할 제목을 생성한다.

    - DB 원본 수정 없음
    - 영화 및 드라마 제목 변경 없음
    - 도서의 명확한 서술형 접미사만 제거
    - 일반적인 부제 및 권차 정보 유지
    - 저자 정보가 없으면 접미사 제거하지 않음
    """

    if title is None:
        return None

    if not isinstance(title, str):
        raise TypeError("title must be a string or None")

    if content_type != "book":
        return title

    cleaned_title = normalize_whitespace(title)

    if not cleaned_title:
        return title

    # 복합 제목은 접미사 제거 대상에서 제외
    if cleaned_title.count(":") != 1:
        return cleaned_title

    main, suffix = cleaned_title.split(":", 1)

    main = main.strip()
    suffix = suffix.strip()

    if not main or not suffix:
        return cleaned_title

    author_names = extract_author_names(contributors)

    if author_names and is_descriptive_suffix(
        suffix,
        author_names,
    ):
        return main

    return normalize_colon_spacing(cleaned_title)