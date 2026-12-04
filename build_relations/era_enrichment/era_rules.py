
import re
import unicodedata
from datetime import date


VERSION = "era-dictionary-v1.3"

NUMERIC_CLASSES = {
    "NUMERIC_YEAR", "NUMERIC_DECADE", "NUMERIC_CENTURY"
}

SUBPERIOD_CLASSES = {
    "NAMED_SUBPERIOD", "NUMERIC_SUBPERIOD"
}

ACCEPTED_CLASSES = (
    NUMERIC_CLASSES
    | SUBPERIOD_CLASSES
    | {"NAMED_ERA", "EVENT"}
)

LEGACY_RANGES = {
    "JOSEON": (1392, 1897),
    "GORYEO": (918, 1392),
    "KOREAN_EMPIRE": (1897, 1910),
    "JAPANESE_COLONIAL_KOREA": (1910, 1945),
}

CANONICAL_LABELS = {
    "JOSEON": "조선시대",
    "GORYEO": "고려시대",
    "KOREAN_EMPIRE": "대한제국",
    "JAPANESE_COLONIAL_KOREA": "일제강점기",
    "SILLA": "신라시대",
    "COLD_WAR": "냉전시대",
    "KOREAN_WAR": "한국전쟁",
    "WW1": "제1차 세계대전",
    "WW2": "제2차 세계대전",
}

EXPLICIT_HOLDS = {
    "joseon": "STATE_OR_PERIOD_AMBIGUITY",
    "신라": "STATE_OR_PERIOD_AMBIGUITY",
    "silla": "STATE_OR_PERIOD_AMBIGUITY",
}

# 관련 시대 탐색에는 사용하지만
# 정확히 동일한 시대 범위라고 주장하지 않는다.
SCOPE_RELATED = {
    "joseon dynasty (1392–1910)": "JOSEON"
}

RELATIVE_LABELS = {
    "현재", "현대", "과거", "미래",
    "오늘날", "현시대", "근미래",
    "가까운 미래", "먼 옛날",
    "머지않은 미래", "현재의 시간",
    "지난 세기", "지금의 현실",
    "근 미래", "현대사회", "현대 사회",
    "미래 시대",
}

EXTRA_ALIASES = {
    "6.25 전쟁": "KOREAN_WAR",
    "6.25전쟁": "KOREAN_WAR",
    "6·25 전쟁": "KOREAN_WAR",
    "한국전쟁(6.25)": "KOREAN_WAR",
    "2차 세계대전": "WW2",
    "1차 세계대전": "WW1",
    "중국의 춘추전국시대": "SPRING_AUTUMN_WARRING_STATES",
    "춘추전국시대": "SPRING_AUTUMN_WARRING_STATES",
}

NUMERIC_PRECISIONS = {"YEAR", "DECADE", "CENTURY"}


def normalize(value):
    value = unicodedata.normalize(
        "NFKC", str(value or "")
    ).casefold()
    return re.sub(r"\s+", "", value)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


# ==========================================
# 숫자 시대
# ==========================================

def year_record(year):
    return (
        f"YEAR_{year}", f"{year}년",
        year, year + 1, "YEAR"
    )


def decade_record(year):
    label = (
        f"{year}~{year + 9}년"
        if year % 100 == 0
        else f"{year}년대"
    )

    return (
        f"DECADE_{year}", label,
        year, year + 10, "DECADE"
    )


def numeric_era(label):
    key = normalize(label)

    m = re.fullmatch(r"(?:서기)?(\d{4})년", key)
    if m:
        year = int(m.group(1))
        return year_record(year) if year > 0 else None

    m = re.fullmatch(r"(\d{4})(년대|s)", key)
    if m:
        year = int(m.group(1))
        suffix = m.group(2)

        if year < 1 or year % 10 != 0:
            return None

        # 기존 CSV 정책 유지:
        # 1900s 허용, 1900년대 보류
        if year % 100 == 0 and suffix == "년대":
            return None

        return decade_record(year)

    m = re.fullmatch(
        r"(\d{1,2})(?:세기|(?:st|nd|rd|th)century)",
        key
    )

    if m:
        century = int(m.group(1))

        if century < 1:
            return None

        return (
            f"CENTURY_{century}",
            f"{century}세기",
            (century - 1) * 100 + 1,
            century * 100 + 1,
            "CENTURY",
        )

    return None


def short_decade(label):
    key = normalize(label)

    m = re.fullmatch(r"(50|60|70|80|90)년대", key)

    if not m:
        return None

    return decade_record(1900 + int(m.group(1)))


# ==========================================
# 날짜 및 계절 → 연도 수준 탐색
# ==========================================

def project_date_to_year(label):
    key = normalize(label)

    m = re.fullmatch(
        r"(\d{4})년(\d{1,2})월(?:(\d{1,2})일)?",
        key
    )

    if not m:
        return None

    year = int(m.group(1))
    month = int(m.group(2))
    day = int(m.group(3) or 1)

    try:
        date(year, month, day)
    except ValueError:
        return None

    return year_record(year)


def project_season_to_year(label):
    key = normalize(label)

    m = re.fullmatch(
        r"(\d{4})년(?:의)?((?:초|늦)?(?:봄|여름|가을|겨울))",
        key
    )

    if not m:
        return None

    year = int(m.group(1))

    return year_record(year) if year > 0 else None


# ==========================================
# 세부 연대
# ==========================================

PARTS = {
    "초": ("EARLY", "초반"),
    "초반": ("EARLY", "초반"),
    "중": ("MIDDLE", "중반"),
    "중반": ("MIDDLE", "중반"),
    "후반": ("LATE", "후반"),
    "말": ("END", "말"),
}


def partial_decade(label, assume_short=False):
    key = normalize(label)

    m = re.fullmatch(
        r"(\d{2}|\d{4})년대(초반|중반|후반|초|중|말)",
        key
    )

    if not m:
        return None

    year_text, part = m.groups()
    assumed = len(year_text) == 2

    if assumed:
        if not assume_short:
            return None

        parent = short_decade(year_text + "년대")

    else:
        parent = numeric_era(year_text + "년대")

    if parent is None:
        return None

    suffix, part_label = PARTS[part]

    return {
        "era_code": f"{parent[0]}_{suffix}",
        "label": f"{parent[1]} {part_label}",
        "parent": parent,
        "assumed": assumed,
    }


# ==========================================
# 시대 노드 등록
# ==========================================

def register_era(
    eras, code, label, kind,
    start=None, end=None,
    precision="UNRESOLVED",
    parent=None, basis=None,
):
    require(bool(code), "era_code 누락")
    require(
        (start is None) == (end is None),
        f"불완전한 범위: {code}"
    )

    if start is not None:
        require(start < end, f"잘못된 범위: {code}")

    row = {
        "era_code": code,
        "canonical_label": CANONICAL_LABELS.get(code, label),
        "era_kind": kind,
        "start_year": start,
        "end_year_exclusive": end,
        "precision": precision,
        "parent_era_code": parent,
        "interval_basis": basis,
        "wikidata_qid": None,
        "policy_version": VERSION,
    }

    if code in eras:
        fields = (
            "era_kind", "start_year",
            "end_year_exclusive", "precision",
            "parent_era_code"
        )

        require(
            all(eras[code][k] == row[k] for k in fields),
            f"동일 시대 코드 정의 충돌: {code}"
        )

    else:
        eras[code] = row

    return code


def register_numeric(eras, parsed):
    code, label, start, end, precision = parsed

    return register_era(
        eras, code, label, "PERIOD",
        start, end, precision,
        basis="NUMERIC_RULE"
    )


# ==========================================
# 시대 관계 비교
# ==========================================

def ancestors(eras, code):
    result = set()
    parent = eras[code]["parent_era_code"]

    while parent:
        require(parent in eras, f"상위 시대 누락: {parent}")
        require(
            parent != code and parent not in result,
            f"시대 관계 순환: {code}"
        )

        result.add(parent)
        parent = eras[parent]["parent_era_code"]

    return result


def compare_eras(eras, a, b):
    if a == b:
        return "SAME_CODE"

    if a in ancestors(eras, b) or b in ancestors(eras, a):
        return "NESTED"

    x, y = eras[a], eras[b]

    # 숫자로 명확하게 계산된 범위만 비교한다.
    # 역사적 잠정 범위로 강제 충돌 판정하지 않는다.
    if (
        x["precision"] not in NUMERIC_PRECISIONS
        or y["precision"] not in NUMERIC_PRECISIONS
    ):
        return "UNKNOWN"

    xs, xe = x["start_year"], x["end_year_exclusive"]
    ys, ye = y["start_year"], y["end_year_exclusive"]

    if xe <= ys or ye <= xs:
        return "DISJOINT"

    if (xs <= ys and ye <= xe) or (ys <= xs and xe <= ye):
        return "NESTED"

    return "OVERLAP"


def compare_era_sets(eras, a, b):
    if not a or not b:
        return "UNRESOLVED_COMPARISON"

    if a == b:
        return "CONSISTENT_EXACT"

    pairs = {
        (x, y): compare_eras(eras, x, y)
        for x in a
        for y in b
    }

    nested = {"SAME_CODE", "NESTED"}

    covered_a = all(
        any(pairs[x, y] in nested for y in b)
        for x in a
    )

    covered_b = all(
        any(pairs[x, y] in nested for x in a)
        for y in b
    )

    if covered_a and covered_b:
        return "CONSISTENT_NESTED"

    if all(v == "DISJOINT" for v in pairs.values()):
        return "POTENTIAL_NUMERIC_DISAGREEMENT"

    if any(
        v in {"SAME_CODE", "NESTED", "OVERLAP"}
        for v in pairs.values()
    ):
        return "PARTIAL_COMPATIBILITY"

    return "UNRESOLVED_COMPARISON"


# ==========================================
# v1.3: LLM 시대 라벨 전용 매핑 정책
# 개념 사전 전역 별칭에는 적용하지 않는다.
# ==========================================

SETTING_ONLY_ALIASES = {
    "조선": "JOSEON",
    "조선조": "JOSEON",
    "조선왕조 시대": "JOSEON",

    "조선 전기": "EARLY_JOSEON",
    "조선 초": "EARLY_JOSEON",

    "고려": "GORYEO",
    "고려전기": "GORYEO",
    "고려후기": "GORYEO",

    "재즈 시대": "DECADE_1920",
    "재즈 시대(jazz age)": "DECADE_1920",
    "화려한 재즈 시대": "DECADE_1920",

    "금주령의 시대": "US_PROHIBITION",
    "대공황 시기": "GREAT_DEPRESSION",
    "냉전": "COLD_WAR",

    "일제하": "JAPANESE_COLONIAL_KOREA",
    "식민지 시대": "JAPANESE_COLONIAL_KOREA",
    "식민지기": "JAPANESE_COLONIAL_KOREA",
    "일제 식민치하": "JAPANESE_COLONIAL_KOREA",
    "식민지 조선": "JAPANESE_COLONIAL_KOREA",
    "식민 시대의 조선": "JAPANESE_COLONIAL_KOREA",

    "일제강점기 말미": "LATE_COLONIAL_KOREA",
    "일제 말 암흑기": "LATE_COLONIAL_KOREA",

    "춘추시대": "SPRING_AUTUMN_WARRING_STATES",
    "춘추 전국 시대": "SPRING_AUTUMN_WARRING_STATES",

    "베트남전": "VIETNAM_WAR",
    "베트남 전쟁": "VIETNAM_WAR",
    "문화 혁명": "CULTURAL_REVOLUTION",
    "프랑스 대혁명": "FRENCH_REVOLUTION",
}

SCOPED_EVENT_ALIASES = {
    "한국전쟁": "KOREAN_WAR",
    "임진왜란": "IMJIN_WAR",
    "병자호란": "BYEONGJA_WAR",
    "정유재란": "JEONGYU_WAR",
    "베트남전": "VIETNAM_WAR",
    "베트남전쟁": "VIETNAM_WAR",
    "문화대혁명": "CULTURAL_REVOLUTION",
    "프랑스혁명": "FRENCH_REVOLUTION",
}

SCOPED_HOLDS = {
    "청", "당", "명", "송",
    "중세", "중세시대", "고대", "근대",
    "근현대", "전국시대", "삼국시대",
    "근 현대",
    "일본 전국시대",
    "타르가르옌 왕조",
    "용들의 치세", "용들의 낙조",
    "제3시대", "원시 드레노어",
    "거짓 봄의 해", "영웅들의 시대",
    "긴 밤", "영광의 치세",
    "해방 전후", "해방 이후",
    "해방 직후", "해방 후",
    "imf 이후", "6.25 직후",
}


def year_range_to_decade(label):
    key = normalize(label)

    m = re.fullmatch(
        r"(\d{4})(?:년)?"
        r"(?:~|～|–|—|-|에서|부터)"
        r"(\d{2}|\d{4})(?:년)?(?:까지)?",
        key
    )

    if not m:
        return None

    first, last = m.groups()
    start = int(first)

    end = (
        start // 100 * 100 + int(last)
        if len(last) == 2
        else int(last)
    )

    if not (0 < start <= end <= 2199):
        return None

    if start == end:
        return year_record(start)

    if start // 10 != end // 10:
        return None

    return decade_record(start // 10 * 10)


FICTIONAL_ERA_LABELS = {
    "타르가르옌 왕조",
    "용들의 치세",
    "용들의 낙조",
    "제3시대",
    "원시 드레노어",
    "거짓 봄의 해",
    "영웅들의 시대",
    "긴 밤",
}

def scoped_label_policy(label, role, eras, blocked):
    key = normalize(label)

    holds = {normalize(x) for x in SCOPED_HOLDS}

    if key in {
        normalize(x) for x in FICTIONAL_ERA_LABELS
    }:
        return ("EXCLUDE", None, "FICTIONAL_ERA")

    if key in holds:
        return ("HOLD", None, "SCOPED_AMBIGUITY")

    if re.fullmatch(r"\d{2}00년대.*", key):
        return ("HOLD", None, "CENTURY_DECADE_AMBIGUITY")

    if re.fullmatch(r"\d{4}", key):
        if role != "setting":
            return ("HOLD", None, "BARE_YEAR_SUBJECT")

        year = int(key)

        if 1000 <= year <= 2199:
            return (
                "NUMERIC",
                year_record(year),
                "BARE_YEAR_SETTING"
            )

        return ("HOLD", None, "YEAR_OUTSIDE_SCOPE")

    if re.fullmatch(r"(?:[’']?\d{2})(?:년|년도)?", key):
        return ("HOLD", None, "SHORT_YEAR_AMBIGUITY")

    if key in blocked:
        return (None, None, None)

    local_aliases = {
        normalize(k): v
        for k, v in SETTING_ONLY_ALIASES.items()
    }

    code = local_aliases.get(key)

    if code:
        if code not in eras:
            return ("HOLD", None, "TARGET_NODE_MISSING")

        reason = (
            "BROADER_PERIOD_PROJECTION"
            if key in {
                "고려전기", "고려후기",
                "재즈시대", "재즈시대(jazzage)",
                "화려한재즈시대",
                "춘추시대"
            }
            else "SCOPED_ALIAS"
        )

        return ("ALIAS", code, reason)

    for name, code in SCOPED_EVENT_ALIASES.items():
        if key in {
            normalize(name) + suffix
            for suffix in ("당시", "시기", "때", "중", "기")
        }:
            if (
                code in eras
                and eras[code]["era_kind"] == "EVENT"
            ):
                return ("ALIAS", code, "EVENT_SUFFIX")

            return ("HOLD", None, "EVENT_NODE_MISSING")

    parsed = year_range_to_decade(label)

    if parsed:
        return ("NUMERIC", parsed, "SAME_DECADE_RANGE")

    return (None, None, None)
