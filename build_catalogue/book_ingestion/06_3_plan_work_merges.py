import re
import json
import runpy

from pathlib import Path
from collections import Counter, defaultdict


BASE = Path(__file__).resolve().parent
RESULTS = BASE / "results"

OUTPUT = RESULTS / "book_work_merge_plan_v3.jsonl"
HELD = RESULTS / "book_work_merge_held_v3.jsonl"

previous = runpy.run_path(
    str(BASE / "06_2_resolve_book_works.py")
)

load_rows = previous["load_rows"]
normalize = previous["normalize"]
normalize_volume = previous["normalize_volume"]
make_group_id = previous["make_group_id"]
representative_rank = previous["representative_rank"]


# 1. 제거 가능한 판본 표현

DECORATIONS = {
    "미니북", "미니미니북", "빅북",
    "빅북 에디션", "큰글자도서",
    "큰글자책", "큰글씨", "대활자본",
    "완역본", "초판본", "오리지널 초판본",
    "개정판", "개정증보판", "기념판",
    "리커버", "리커버 에디션",
    "리커버 한정판",
    "양장", "양장본", "고급 양장본",
    "금장", "금장 에디션",
    "패브릭 양장", "벨벳 양장",
}

DESIGN_PATTERN = re.compile(
    r"(?:\d{3,4}년\s*)?"
    r"(?:오리지널\s*)?"
    r"초판본\s*(?:표지\s*)?디자인"
)

BRACKETS = re.compile(
    r"\(([^()]*)\)|\[([^\[\]]*)\]"
)


# 2. 별도 작품으로 유지할 표현

DERIVATIVE = re.compile(
    r"어린이를\s*위한|"
    r"만화로\s*(?:보는|읽는)|"
    r"세트|전집|합본|"
    r"필사|컬러링북|"
    r"워크북|문제집|해설서|"
    r"축약|요약본|각색|개작|재구성|"
    r"청소년판|어린이판|"
    r"영한대역|영어판|프랑스어판|"
    r"\b원서\b|오디오북|"
    r"그래픽노블|걸작선|선집|낭독"
)

SERIES_SIGNAL = re.compile(
    r"제\s*\d+\s*권|"
    r"\d+\s*권째|"
    r"\d+\s*권\s*완결|"
    r"전\s*\d+\s*권|"
    r"시리즈의\s*\d+\s*번째"
)

TITLE_VOLUME = re.compile(
    r"\s+(?:제\s*)?"
    r"(\d{1,3}|상|중|하)"
    r"\s*(권|부)?$"
)


# 3. 작품 제목 정규화

def is_decoration(text):

    text = normalize(text)

    if text in DECORATIONS:
        return True

    if DESIGN_PATTERN.fullmatch(text):
        return True

    parts = [
        normalize(x)
        for x in text.split(",")
        if x.strip()
    ]

    return bool(parts) and all(
        x in DECORATIONS for x in parts
    )


def normalize_work_title(row):

    text = normalize(row["title"])
    unknown_brackets = []

    def replace_bracket(match):

        value = match.group(1) or match.group(2)

        if is_decoration(value):
            return ""

        unknown_brackets.append(value)

        # 알 수 없는 표현은 제거하지 않음
        return match.group(0)

    text = BRACKETS.sub(replace_bracket, text)

    # 초판본 데미안
    text = re.sub(r"^초판본\s+", "", text)

    # 데미안 :큰글자도서
    # 데미안 - 1919년 오리지널 초판본 표지디자인
    parts = re.split(r"\s*:\s*|\s+-\s+", text)

    while len(parts) > 1:

        suffix = parts[-1]

        author_subtitle = any(
            suffix == f"{author} 장편소설"
            for author in row["_authors"]
        )

        if is_decoration(suffix) or author_subtitle:
            parts.pop()

        else:
            break

    text = ":".join(parts).strip()

    # 제거할 수 없는 부제는 그대로 보존
    return text, unknown_brackets


# 4. 권차 정합성

def resolve_volume(row, title):

    volume = normalize_volume(row.get("volume"))

    if volume and not re.fullmatch(
        r"\d+|상|중|하", volume
    ):
        return title, volume, "UNSUPPORTED_VOLUME"

    match = TITLE_VOLUME.search(title)

    if match:

        title_volume = normalize_volume(
            match.group(1)
        )

        if volume and volume != title_volume:

            return title, volume, "VOLUME_CONFLICT"

        # 명시적인 '1권', '2부' 또는
        # 기존 권차와 일치하는 경우만 제목에서 분리

        if match.group(2) or volume:

            volume = title_volume
            title = title[:match.start()].strip()

        else:

            # 제목 끝 숫자의 의미가 불분명함
            return title, volume, "AMBIGUOUS_TITLE_NUMBER"

    return title, volume, None


# 5. KDC 충돌 확인

def parse_kdc(value):

    text = str(value or "").strip()

    if not text:
        return None, None

    if not re.fullmatch(r"\d{3}(?:\.\d+)?", text):
        return None, "INVALID_KDC"

    # 총서·전집 분류는 작품 내용의
    # 충돌 여부를 판단하는 데 사용하지 않음
    if text.startswith("808"):
        return None, None

    return text, None


def kdc_conflict(rows):

    codes = set()

    for row in rows:

        code, error = parse_kdc(
            row.get("kdc_code")
        )

        if error:
            return "HOLD_INVALID_KDC"

        if code:
            codes.add(code)

    prefixes = {code[:3] for code in codes}

    if len(prefixes) > 1:
        return "HOLD_KDC_CONFLICT"

    # 같은 상위 분류라도 세부 분류가 다른 경우
    # 이번 통합 정책에서는 보수적으로 보류
    if len(codes) > 1:
        return "HOLD_KDC_DETAIL_CONFLICT"

    # 누락 자체는 충돌이 아님
    return None


# 6. 시리즈 위험 확인

def possible_series(row):

    description = str(
        row.get("description") or ""
    )

    categories = json.dumps(
        row.get("categories"),
        ensure_ascii=False
    )

    code = str(row.get("kdc_code") or "")

    return (
        bool(SERIES_SIGNAL.search(description))
        or bool(re.search(
            r"만화|웹툰|라이트노벨",
            categories
        ))
        or code.startswith("657")
    )

def possible_unmarked_volume(rows):

    publishers = defaultdict(set)

    for row in rows:

        # 명시적인 권차가 있으면 제외
        if row["_resolved_volume"]:
            continue

        publisher = normalize(
            row.get("publisher")
        )

        isbn = str(row.get("isbn13") or "")

        if not publisher:
            continue

        if not re.fullmatch(r"\d{13}", isbn):
            continue

        # 마지막 체크 디지트를 제외한
        # ISBN 본체 번호 비교
        body = int(isbn[:12])

        publishers[publisher].add(body)

    for numbers in publishers.values():

        numbers = sorted(numbers)

        for a, b in zip(
            numbers, numbers[1:]
        ):

            if b - a == 1:
                return True

    return False

# 7. 통합 계획 생성

def edition_record(row):

    return {
        "isbn13": row["isbn13"],
        "title": row["title"],
        "authors_raw": row.get("authors_raw"),
        "contributors": row["contributors_parsed"],
        "publisher": row.get("publisher"),
        "pub_year": row.get("pub_year"),
        "kdc_code": row.get("kdc_code"),
        "volume": row.get("volume"),
        "resolved_volume": row["_resolved_volume"],
    }


def write_jsonl(path, rows):

    temp = path.with_suffix(".jsonl.tmp")

    with temp.open("w", encoding="utf-8") as f:

        for row in rows:
            f.write(
                json.dumps(
                    row, ensure_ascii=False
                ) + "\n"
            )

    temp.replace(path)


def main():

    rows, stats = load_rows()

    groups = defaultdict(list)
    held = []
    plans = []

    for row in rows:

        title, unknown = normalize_work_title(row)

        title, volume, volume_error = resolve_volume(
            row, title
        )

        row["_resolved_volume"] = volume
        row["_work_title_v3"] = re.sub(
            r"\s+", "", title
        )

        reason = None

        if not row["_authors"]:
            reason = "HOLD_NO_AUTHOR"

        elif row["_derivative"] or DERIVATIVE.search(
            normalize(row["title"])
        ):
            reason = "HOLD_DERIVATIVE"

        elif not row["_author_safe"]:
            reason = "HOLD_AUTHOR"

        elif unknown:
            reason = "HOLD_UNKNOWN_BRACKETS"

        elif volume_error:
            reason = "HOLD_" + volume_error

        elif not row["_work_title_v3"]:
            reason = "HOLD_EMPTY_TITLE"

        row["_hold_reason"] = reason

        if reason:

            stats[reason] += 1

            held.append({
                **edition_record(row),
                "reason": reason,
                "unknown_brackets": unknown,
            })

        if row["_authors"] and row["_work_title_v3"]:

            key = (
                row["_work_title_v3"],
                row["_authors"],
            )

            groups[key].append(row)

    for key, group in groups.items():

        if len(group) < 2:
            continue

        known_volumes = {
            row["_resolved_volume"]
            for row in group
            if row["_resolved_volume"]
        }

        partitions = defaultdict(list)

        for row in group:

            if row["_hold_reason"]:
                continue

            partitions[
                row["_resolved_volume"]
            ].append(row)

        for volume, members in partitions.items():

            if len(members) < 2:
                continue

            conflict = kdc_conflict(members)

            publishers = {
                normalize(r.get("publisher"))
                for r in members
            }

            if not volume and known_volumes:

                decision = "HOLD_MISSING_VOLUME"

            elif not volume and any(
                possible_series(r) for r in group
            ):

                decision = "HOLD_POSSIBLE_SERIES"

            elif not volume and possible_unmarked_volume(group):

                decision = "HOLD_POSSIBLE_UNMARKED_VOLUME"

            elif conflict:

                decision = conflict

            elif volume and (
                len(publishers) > 1
                or "" in publishers
            ):

                # 출판사별 분권 범위가 다를 수 있음
                decision = "HOLD_CROSS_PUBLISHER_VOLUME"

            elif volume:

                decision = "PROPOSE_SAME_VOLUME"

            else:

                decision = "PROPOSE_SAME_WORK"

            members.sort(key=representative_rank)

            plans.append({
                "candidate_group_id": make_group_id(
                    ("work_merge_v3", key, volume)
                ),
                "work_title": key[0],
                "authors": list(key[1]),
                "volume": volume,
                "decision": decision,
                "edition_count": len(members),
                "representative_isbn": (
                    members[0]["isbn13"]
                ),
                "editions": [
                    edition_record(r)
                    for r in members
                ],
            })

            stats[decision] += 1

    proposed = [
        p for p in plans
        if p["decision"].startswith("PROPOSE_")
    ]

    all_isbns = [
        e["isbn13"]
        for p in proposed
        for e in p["editions"]
    ]

    if len(all_isbns) != len(set(all_isbns)):
        raise RuntimeError("통합 후보 ISBN 중복")

    reduction = sum(
        p["edition_count"] - 1
        for p in proposed
    )

    plans.sort(
        key=lambda p: (
            -p["edition_count"],
            p["work_title"],
            p["candidate_group_id"],
        )
    )

    write_jsonl(OUTPUT, plans)
    write_jsonl(HELD, held)

    print("\n=== 최종 판본 통합 계획 v3 ===")

    for key, count in sorted(stats.items()):
        print(f"{key:<40} {count:>10,}")

    print("\n전체 판본:", len(rows))
    print("전체 비교 그룹:", len(plans))
    print("통합 제안 그룹:", len(proposed))
    print("통합 제안 ISBN:", len(all_isbns))
    print("예상 작품 감소:", reduction)
    print("통합 후 예상 작품:", len(rows) - reduction)

    print("\n=== 통합 제안 상위 20개 그룹 ===")

    for group in proposed[:20]:

        # 아래에서 정렬된 전체 계획 기준으로 다시 선택
        pass

    for group in [
        p for p in plans
        if p["decision"].startswith("PROPOSE_")
    ][:20]:

        print(
            f"\n{group['work_title']} | "
            f"{group['authors']} | "
            f"{group['decision']} | "
            f"{group['edition_count']}개 판본"
        )

        for edition in group["editions"]:

            print(
                edition["isbn13"],
                "|", edition["title"],
                "| KDC:", edition["kdc_code"],
                "| 권차:", edition["volume"],
                "| 출판:", edition["publisher"],
                "| 연도:", edition["pub_year"],
            )

    print("\n=== 주요 작품 판단 ===")

    targets = {
        "데미안",
        "어린왕자",
        "오만과편견",
        "죄와벌",
        "물리의정석",
        "슬램덩크",
        "블리치",
    }

    for p in plans:

        if p["work_title"] in targets:

            print(
                p["work_title"],
                "|", p["decision"],
                "| 권차:", p["volume"],
                "| 판본:", p["edition_count"]
            )

    print("\n통합 계획:", OUTPUT)
    print("개별 보류 기록:", HELD)
    print("DB 변경 없음")


if __name__ == "__main__":
    main()
