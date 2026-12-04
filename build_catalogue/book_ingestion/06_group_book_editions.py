
import os
import re
import json
import hashlib
import unicodedata

from pathlib import Path
from collections import Counter, defaultdict


BASE_DIR = Path(__file__).resolve().parent
RESULT_DIR = BASE_DIR / "results"

INPUT = RESULT_DIR / "book_catalogue_v1.jsonl"
OUTPUT = RESULT_DIR / "book_editions_v1.jsonl"


# =========================================================
# 1. 기여자 역할 및 특수 판본 정의
# =========================================================

ROLE_MAP = {
    # 저자
    "지음": "author",
    "지은이": "author",
    "저": "author",
    "저자": "author",
    "글": "author",
    "글쓴이": "author",
    "공저": "author",
    "공저자": "author",

    # 번역
    "옮김": "translator",
    "옮긴이": "translator",
    "역": "translator",
    "역자": "translator",
    "번역": "translator",
    "번역자": "translator",

    # 그림
    "그림": "illustrator",
    "그린이": "illustrator",
    "삽화": "illustrator",

    # 편집
    "엮음": "editor",
    "엮은이": "editor",
    "편": "editor",
    "편집": "editor",
    "편저": "compiler",
    "편저자": "compiler",

    # 원작 및 파생 작품
    "원작": "original_author",
    "원저": "original_author",
    "원저자": "original_author",
    "각색": "adapter",
    "개작": "adapter",
    "재구성": "adapter",

    # 기타 기여자
    "감수": "supervisor",
    "기획": "planner",
    "해설": "commentator",
    "사진": "photographer",
}

ROLE_PATTERN = "|".join(
    re.escape(role)
    for role in sorted(ROLE_MAP, key=len, reverse=True)
)

PRIMARY_ROLES = {
    "author",
    "editor",
    "compiler",
}

EXCLUDE_PATTERNS = [
    "세트", "전집", "합본",
    "필사", "해설", "문제집",
    "청소년판", "큰글자", "큰글씨",
    "대활자", "각색", "개작", "재구성",
]

INVALID_NAMES = {
    "미상",
    "작자미상",
    "작자 미상",
    "저자미상",
    "저자 미상",
    "없음",
    "unknown",
    "null",
    "-",
}


# =========================================================
# 2. 정규화
# =========================================================

def normalize(text):
    text = unicodedata.normalize(
        "NFKC", str(text or "")
    )

    text = re.sub(r"\s+", " ", text).strip()

    return text.casefold()


def normalize_title(text):
    text = normalize(text)
    text = re.sub(r"\s*:\s*", ":", text)

    return text


def normalize_volume(value):
    value = normalize(value)

    aliases = {
        "上": "상",
        "中": "중",
        "下": "하",
        "상권": "상",
        "중권": "중",
        "하권": "하",
    }

    value = aliases.get(value, value)

    match = re.fullmatch(
        r"(?:제\s*)?(\d+)\s*(?:권)?",
        value,
    )

    if match:
        return str(int(match.group(1)))

    return value


def clean_name(name):
    name = unicodedata.normalize(
        "NFKC", str(name or "")
    )

    name = re.sub(r"\s+", " ", name)

    return name.strip().rstrip(".").strip()


def valid_name(name):
    if not name:
        return False

    if normalize(name) in INVALID_NAMES:
        return False

    # 구분자가 남아 있는 복합 표기
    if re.search(r"[,;:/]", name):
        return False

    # 역할 표현이 이름에 남아 있는 경우
    if re.search(
        rf"(?:^|\s)({ROLE_PATTERN})(?:\s|$|:)",
        name,
    ):
        return False

    return True


# =========================================================
# 3. 저자 및 기여자 파싱
# =========================================================

def extract_role(part):
    """
    지은이: 한강 -> PREFIX
    한강 지음    -> SUFFIX
    한강         -> BARE
    """

    part = clean_name(part)

    prefix = re.fullmatch(
        rf"({ROLE_PATTERN})\s*:\s*(.+)",
        part,
    )

    if prefix:
        role, name = prefix.groups()

        return clean_name(name), ROLE_MAP[role], "PREFIX"

    suffix = re.fullmatch(
        rf"(.+?)\s+({ROLE_PATTERN})",
        part,
    )

    if suffix:
        name, role = suffix.groups()

        return clean_name(name), ROLE_MAP[role], "SUFFIX"

    return part, None, "BARE"


def parse_contributors(raw):
    """
    정보나루 기여자 문자열 구조화.

    명시적 역할은 그대로 사용하고,
    일반적인 서지 표기는 규칙으로 추론한다.

    추론 근거 및 미해결 문자열은 별도로 보존한다.
    """

    raw = unicodedata.normalize(
        "NFKC", str(raw or "")
    ).strip()

    contributors = []
    unresolved = []

    def add(name, role, basis):

        name = clean_name(name)

        if not valid_name(name):
            unresolved.append(name)
            return

        record = {
            "name": name,
            "role": role,
            "role_basis": basis,
        }

        # 동일 인물 및 역할 중복 제거
        for existing in contributors:

            if (
                normalize(existing["name"]) == normalize(name)
                and existing["role"] == role
            ):
                if basis == "EXPLICIT":
                    existing["role_basis"] = basis

                return

        contributors.append(record)

    def has_primary():
        return any(
            x["role"] in PRIMARY_ROLES
            for x in contributors
        )

    # 세미콜론 단위로 기여자 그룹 분리
    parts = [
        part.strip()
        for part in re.split(r"[;；]", raw)
        if part.strip()
    ]

    explicit_primary_exists = any(
        extract_role(token)[1] in PRIMARY_ROLES
        for part in parts
        for token in re.split(r"[,，]", part)
    )

    for part_index, part in enumerate(parts):

        tokens = [
            token.strip()
            for token in re.split(r"[,，]", part)
            if token.strip()
        ]

        if not tokens:
            continue

        parsed = [
            extract_role(token)
            for token in tokens
        ]

        # -------------------------------------------------
        # CASE 1. 단일 기여자
        #
        # 한강
        # 한강 지음
        # 지은이: 한강
        # -------------------------------------------------

        if len(parsed) == 1:

            name, role, form = parsed[0]

            if role:

                add(name, role, "EXPLICIT")

            elif (
                part_index == 0
                and not has_primary()
                and not explicit_primary_exists
            ):

                add(
                    name,
                    "author",
                    "INFERRED_BARE",
                )

            else:

                unresolved.append(part)

            continue

        # -------------------------------------------------
        # CASE 2. 지은이: A, B, C
        # -------------------------------------------------

        first_name, first_role, first_form = parsed[0]

        if (
            first_form == "PREFIX"
            and all(
                role is None
                for _, role, _ in parsed[1:]
            )
        ):

            add(
                first_name,
                first_role,
                "EXPLICIT",
            )

            for name, _, _ in parsed[1:]:

                add(
                    name,
                    first_role,
                    "INFERRED_SHARED_ROLE",
                )

            continue

        # -------------------------------------------------
        # CASE 3. A, B 지음 / A, B 옮김
        # -------------------------------------------------

        last_name, last_role, last_form = parsed[-1]

        only_last_has_role = (
            last_role is not None
            and all(
                role is None
                for _, role, _ in parsed[:-1]
            )
        )

        if (
            only_last_has_role
            and last_form == "SUFFIX"
        ):

            # A, B 옮김
            #
            # 별도의 저자가 없다면:
            # A = 저자
            # B = 역자
            #
            # 규칙으로 추론한 역할임을 기록

            if (
                last_role == "translator"
                and len(parsed) == 2
                and not has_primary()
                and not explicit_primary_exists
            ):

                add(
                    parsed[0][0],
                    "author",
                    "INFERRED_AUTHOR_TRANSLATOR",
                )

                add(
                    last_name,
                    "translator",
                    "INFERRED_AUTHOR_TRANSLATOR",
                )

                continue

            # A, B 지음
            # A, B, C 지음
            # A 지음 ; B, C 옮김

            if (
                last_role in PRIMARY_ROLES
                or has_primary()
                or explicit_primary_exists
            ):

                for name, _, _ in parsed[:-1]:

                    add(
                        name,
                        last_role,
                        "INFERRED_SHARED_ROLE",
                    )

                add(
                    last_name,
                    last_role,
                    "EXPLICIT",
                )

                continue

        # -------------------------------------------------
        # CASE 4. 역할이 모두 명시된 경우
        #
        # A 지음, B 옮김, C 그림
        # -------------------------------------------------

        if all(role for _, role, _ in parsed):

            for name, role, _ in parsed:

                add(
                    name,
                    role,
                    "EXPLICIT",
                )

            continue

        # -------------------------------------------------
        # CASE 5. 역할 없는 복수 저자
        #
        # A, B
        # -------------------------------------------------

        if (
            part_index == 0
            and not has_primary()
            and not explicit_primary_exists
            and all(
                role is None
                for _, role, _ in parsed
            )
        ):

            for name, _, _ in parsed:

                add(
                    name,
                    "author",
                    "INFERRED_BARE",
                )

            continue

        # -------------------------------------------------
        # CASE 6. 복합 표기
        # -------------------------------------------------

        pending = []

        for name, role, form in parsed:

            if role is None:

                pending.append(name)
                continue

            if pending:

                if (
                    form == "SUFFIX"
                    and role in PRIMARY_ROLES
                ):

                    for previous in pending:

                        add(
                            previous,
                            role,
                            "INFERRED_SHARED_ROLE",
                        )

                else:

                    unresolved.extend(pending)

                pending.clear()

            add(
                name,
                role,
                "EXPLICIT",
            )

        if pending:

            unresolved.extend(pending)

    inferred_count = sum(
        x["role_basis"] != "EXPLICIT"
        for x in contributors
    )

    if not has_primary():

        parse_status = "NO_PRIMARY"

    elif unresolved:

        parse_status = "PARTIAL"

    elif inferred_count:

        parse_status = "INFERRED"

    else:

        parse_status = "EXPLICIT"

    return {
        "contributors": contributors,
        "unresolved": unresolved,

        "matching_ready": (
            has_primary()
            and not unresolved
        ),

        "parse_status": parse_status,
        "inferred_count": inferred_count,
    }


def contributor_signature(contributors):
    """
    기여자 순서 및 역할 파싱 방식과 무관하게
    이름과 역할을 정규화하여 비교한다.
    """

    return tuple(sorted({
        (
            x["role"],
            normalize(x["name"]),
        )
        for x in contributors
    }))


def primary_signature(contributors):
    """
    권수 충돌 확인을 위한 주요 저자 서명.
    """

    return tuple(sorted({
        (
            x["role"],
            normalize(x["name"]),
        )
        for x in contributors
        if x["role"] in PRIMARY_ROLES
    }))


# =========================================================
# 4. 특수 판본 및 대표 판본 선정
# =========================================================

def special_edition(row):

    text = normalize(row.get("title"))

    title_flag = any(
        pattern in text
        for pattern in EXCLUDE_PATTERNS
    )

    adaptation_flag = any(
        x["role"] == "adapter"
        for x in row.get(
            "contributors_parsed", []
        )
    )

    return title_flag or adaptation_flag


def representative_rank(row):
    """
    대표 판본 선정 우선순위:

    1. 일반 판본
    2. 책 소개와 목차 모두 확보
    3. 책 소개 또는 목차 확보
    4. 키워드 확보
    5. 책 소개 + 목차 정보량
    6. 최신 출간연도
    7. ISBN
    """

    description = str(
        row.get("description") or ""
    )

    toc = str(
        row.get("table_of_contents") or ""
    )

    description_length = len(
        re.sub(r"\s+", "", description)
    )

    toc_length = len(
        re.sub(r"\s+", "", toc)
    )

    has_description = description_length >= 50
    has_toc = toc_length > 0
    has_keywords = bool(row.get("keywords"))

    return (
        -int(not special_edition(row)),
        -int(has_description and has_toc),
        -(int(has_description) + int(has_toc)),
        -int(has_keywords),
        -(description_length + toc_length),
        -int(row.get("pub_year") or 0),
        row["isbn13"],
    )


def make_group_id(key):

    payload = json.dumps(
        key,
        ensure_ascii=False,
        separators=(",", ":"),
    )

    return hashlib.sha256(
        payload.encode("utf-8")
    ).hexdigest()


# =========================================================
# 5. 데이터 로드 및 정규화
# =========================================================

def load_catalogue():

    rows = []
    stats = Counter()
    seen_isbns = set()

    known_volumes = defaultdict(set)

    with INPUT.open(encoding="utf-8") as f:

        for line in f:

            if not line.strip():
                continue

            row = json.loads(line)

            stats["input"] += 1

            isbn = row["isbn13"]

            if isbn in seen_isbns:

                raise ValueError(
                    f"중복 ISBN: {isbn}"
                )

            seen_isbns.add(isbn)

            # 제목이 없는 도서만 적재 대상에서 제외

            if not str(row.get("title") or "").strip():

                stats["excluded_no_title"] += 1
                continue

            # 저자 및 기여자 파싱

            parsed = parse_contributors(
                row.get("authors_raw")
            )

            row["contributors_parsed"] = (
                parsed["contributors"]
            )

            row["contributors_unresolved"] = (
                parsed["unresolved"]
            )

            row["contributor_parse_status"] = (
                parsed["parse_status"]
            )

            row["author_matching_ready"] = (
                parsed["matching_ready"]
            )

            stats[
                f"CONTRIBUTOR_{parsed['parse_status']}"
            ] += 1

            stats["INFERRED_CONTRIBUTORS"] += (
                parsed["inferred_count"]
            )

            # 제목 및 권수 정규화

            row["normalized_title"] = normalize_title(
                row["title"]
            )

            row["normalized_volume"] = normalize_volume(
                row.get("volume")
            )

            author_signature = primary_signature(
                parsed["contributors"]
            )

            row["_author_key"] = (
                row["normalized_title"],
                author_signature,
            )

            # 동일 제목 및 저자의 다른 권수 확인

            if (
                author_signature
                and row["normalized_volume"]
            ):

                known_volumes[
                    row["_author_key"]
                ].add(
                    row["normalized_volume"]
                )

            rows.append(row)

    return rows, known_volumes, stats


# =========================================================
# 6. 동일 작품 그룹핑
# =========================================================

def group_editions(
    rows,
    known_volumes,
    stats,
):

    groups = defaultdict(list)

    for row in rows:

        volume = row["normalized_volume"]

        if not row["author_matching_ready"]:

            reason = "AUTHOR_UNCERTAIN"

        elif special_edition(row):

            reason = "SPECIAL_EDITION"

        elif (
            not volume
            and known_volumes.get(
                row["_author_key"]
            )
        ):

            reason = "VOLUME_UNCERTAIN"

        else:

            reason = "EXACT_MATCH"

        if reason == "EXACT_MATCH":

            # 제목 + 전체 기여자 + 권수

            key = (
                "work",
                row["normalized_title"],
                contributor_signature(
                    row["contributors_parsed"]
                ),
                volume,
            )

        else:

            # 불확실한 경우 삭제하지 않고
            # 독립 작품으로 보존

            key = (
                "single",
                row["isbn13"],
            )

        row["group_reason"] = reason

        groups[key].append(row)

        stats[reason] += 1

    return groups


# =========================================================
# 7. 대표 판본 선정 및 결과 저장
# =========================================================

def save_groups(groups):

    group_sizes = Counter()

    saved_editions = 0
    saved_representatives = 0

    temp = OUTPUT.with_suffix(".jsonl.tmp")

    with temp.open("w", encoding="utf-8") as f:

        for key, editions in groups.items():

            editions.sort(
                key=representative_rank
            )

            group_id = make_group_id(key)
            group_size = len(editions)

            group_sizes[group_size] += 1

            for index, row in enumerate(editions):

                row.pop("_author_key", None)

                row["group_id"] = group_id
                row["group_size"] = group_size

                row["is_representative"] = (
                    index == 0
                )

                f.write(
                    json.dumps(
                        row,
                        ensure_ascii=False,
                    ) + "\n"
                )

                saved_editions += 1

                if row["is_representative"]:

                    saved_representatives += 1

        # 저장 전 정합성 검사

        expected_editions = sum(
            len(editions)
            for editions in groups.values()
        )

        if saved_editions != expected_editions:

            raise RuntimeError(
                "판본 저장 건수 불일치"
            )

        if saved_representatives != len(groups):

            raise RuntimeError(
                "대표 판본 건수 불일치"
            )

        f.flush()
        os.fsync(f.fileno())

    os.replace(temp, OUTPUT)

    return group_sizes


# =========================================================
# 8. 결과 출력
# =========================================================

def print_summary(
    rows,
    groups,
    group_sizes,
    stats,
):

    multi_groups = sum(
        count
        for size, count in group_sizes.items()
        if size > 1
    )

    multi_editions = sum(
        size * count
        for size, count in group_sizes.items()
        if size > 1
    )

    merged_count = len(rows) - len(groups)

    print("\n" + "=" * 65)
    print("판본 그룹핑 결과")
    print("=" * 65)

    for key, value in stats.items():

        print(
            f"{key:<30} "
            f"{value:>10,}"
        )

    print("\n=== 최종 적재 대상 ===")

    print(f"전체 입력 ISBN: {stats['input']:,}")

    print(
        f"제목 누락 제외: "
        f"{stats['excluded_no_title']:,}"
    )

    print(f"전체 판본: {len(rows):,}")
    print(f"전체 작품: {len(groups):,}")
    print(f"복수 판본 작품: {multi_groups:,}")
    print(f"복수 그룹 소속 판본: {multi_editions:,}")
    print(f"통합으로 감소한 작품 수: {merged_count:,}")
    print(f"대표 판본: {len(groups):,}")

    if rows:

        print(
            f"작품 노드 감소율: "
            f"{merged_count / len(rows):.2%}"
        )

    print("\n=== 그룹 크기별 작품 수 ===")

    for size, count in sorted(
        group_sizes.items()
    ):

        print(
            f"{size}개 판본: "
            f"{count:,}개 작품"
        )

    print("\n=== 복수 판본 그룹 예시 ===")

    multi = [
        editions
        for editions in groups.values()
        if len(editions) > 1
    ]

    multi.sort(
        key=lambda x: (
            -len(x),
            x[0]["isbn13"],
        )
    )

    for editions in multi[:20]:

        first = editions[0]

        print(
            f"\n{first['title']} | "
            f"{first['authors_raw']} | "
            f"vol={first['normalized_volume']} | "
            f"{len(editions)}개 판본"
        )

        for row in editions[:10]:

            marker = (
                "대표"
                if row["is_representative"]
                else "판본"
            )

            print(
                f"  [{marker}] "
                f"{row['isbn13']} | "
                f"{row['publisher']} | "
                f"{row['pub_year']}"
            )

    print("\n=== 기여자 미해결 표기 예시 ===")

    unresolved_rows = [
        row
        for row in rows
        if row["contributors_unresolved"]
    ]

    for row in unresolved_rows[:20]:

        print(
            f"{row['title']} | "
            f"{row['authors_raw']} | "
            f"미해결: {row['contributors_unresolved']}"
        )

    print(f"\n저장 완료: {OUTPUT}")


# =========================================================
# 9. MAIN
# =========================================================

def main():

    print("=== 도서 판본 그룹핑 시작 ===")
    print(f"입력: {INPUT}")

    rows, known_volumes, stats = load_catalogue()

    print(f"\n정규화 완료: {len(rows):,}개 판본")

    groups = group_editions(
        rows,
        known_volumes,
        stats,
    )

    # 전체 판본이 그룹에 정확히 한 번씩 포함됐는지 검증

    grouped_count = sum(
        len(editions)
        for editions in groups.values()
    )

    if grouped_count != len(rows):

        raise RuntimeError(
            "그룹핑 전후 판본 수 불일치"
        )

    group_sizes = save_groups(groups)

    print_summary(
        rows,
        groups,
        group_sizes,
        stats,
    )


if __name__ == "__main__":
    main()
