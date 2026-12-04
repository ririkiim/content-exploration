import re
import json
import runpy

from pathlib import Path
from collections import Counter, defaultdict


BASE = Path(__file__).resolve().parent
RESULTS = BASE / "results"

INPUT = RESULTS / "book_catalogue_v1.jsonl"
OUTPUT = RESULTS / "book_work_candidates_v2.jsonl"

old = runpy.run_path(
    str(BASE / "06_group_book_editions.py")
)

parse_contributors = old["parse_contributors"]
normalize = old["normalize"]
normalize_volume = old["normalize_volume"]
make_group_id = old["make_group_id"]
representative_rank = old["representative_rank"]
ROLE_PATTERN = old["ROLE_PATTERN"]


# 1. 기존 저자 파서 보완

def parse_authors(raw):

    text = str(raw or "")

    # 헤르만 헤세 (지은이) -> 헤르만 헤세 지은이
    # 변학수 (옮긴이) -> 변학수 옮긴이

    text = re.sub(
        rf"\s*[\(（]\s*({ROLE_PATTERN})"
        rf"\s*[\)）]",
        r" \1",
        text
    )

    # 남궁원 [공]옮김 -> 남궁원 옮김

    text = re.sub(
        rf"\s*\[공\]\s*({ROLE_PATTERN})",
        r" \1",
        text
    )

    return parse_contributors(text)


# 2. 단순 판본 표현만 제거

DECORATION = (
    r"초판본|완역본|미니북|미니미니북|"
    r"양장|금장|금장 에디션|"
    r"리커버|리커버 에디션|"
    r"빅북 에디션|"
    r"큰글자도서|큰글자책|큰글씨|대활자본"
)

DERIVATIVE = re.compile(
    r"세트|전집|합본|필사|워크북|문제집|"
    r"각색|개작|재구성|축약|요약본|"
    r"청소년판|어린이판|"
    r"만화로|그래픽노블|"
    r"해설서|걸작선|선집|낭독"
)

VOLUME_TITLE = re.compile(
    r"(?:\s|:)"
    r"(?:제\s*)?\d{1,3}"
    r"(?:\s*권|\s*부)?$"
    r"|(?:\s|:)[상중하](?:권)?$"
)

SERIES_SIGNAL = re.compile(
    r"제\s*\d+\s*권|"
    r"\d+\s*권째|"
    r"\d+\s*권\s*완결|"
    r"전\s*\d+\s*권|"
    r"시리즈의\s*\d+\s*번째"
)


def work_title(title, authors):

    text = normalize(title)

    text = re.sub(
        rf"\s*[\(\[]\s*(?:{DECORATION})"
        rf"\s*[\)\]]",
        "",
        text
    )

    text = re.sub(
        r"^초판본\s+", "", text
    )

    text = re.sub(
        rf"\s*:\s*(?:{DECORATION})$",
        "",
        text
    )

    # 데미안 :헤르만 헤세 장편소설
    # 저자명 + 장편소설 표기만 제거

    if len(authors) == 1:

        author = re.escape(authors[0])

        text = re.sub(
            rf"\s*:\s*{author}\s*장편소설$",
            "",
            text
        )

    return re.sub(r"\s+", "", text)


# 3. 소설 분류 확인

def fiction_class(row):

    code = str(row.get("kdc_code") or "")

    # 813, 843, 853, 863 등의 소설 분류
    # 모든 문학 분류를 소설로 간주하지 않음

    return bool(
        re.match(r"^8\d3(?:[.\d]|$)", code)
    )


# 4. 데이터 정규화

def load_rows():

    rows = []
    stats = Counter()

    with INPUT.open(encoding="utf-8") as f:

        for line in f:

            if not line.strip():
                continue

            row = json.loads(line)

            if not row.get("title"):
                stats["excluded_no_title"] += 1
                continue

            parsed = parse_authors(
                row.get("authors_raw")
            )

            contributors = parsed["contributors"]

            row["contributors_parsed"] = contributors
            row["contributors_unresolved"] = (
                parsed["unresolved"]
            )
            row["contributor_parse_status"] = (
                parsed["parse_status"]
            )
            row["author_matching_ready"] = (
                parsed["matching_ready"]
            )

            authors = tuple(sorted({
                normalize(c["name"])
                for c in contributors
                if c["role"] == "author"
            }))

            explicit_author = bool(authors) and all(
                c["role_basis"] == "EXPLICIT"
                for c in contributors
                if c["role"] == "author"
            )

            row["_authors"] = authors

            row["_title"] = work_title(
                row["title"], authors
            )

            row["_volume"] = normalize_volume(
                row.get("volume")
            )

            row["_fiction"] = fiction_class(row)

            row["_derivative"] = (
                bool(DERIVATIVE.search(
                    normalize(row["title"])
                ))
                or any(
                    c["role"] in {
                        "adapter", "original_author",
                        "compiler", "editor"
                    }
                    for c in contributors
                )
            )

            row["_author_safe"] = (
                explicit_author
                and not parsed["unresolved"]
            )

            row["_series_risk"] = bool(
                VOLUME_TITLE.search(
                    normalize(row["title"])
                )
                or SERIES_SIGNAL.search(
                    str(row.get("description") or "")
                )
            )

            rows.append(row)

            stats[
                f"CONTRIBUTOR_{parsed['parse_status']}"
            ] += 1

    return rows, stats


# 5. 작품 후보 생성

def main():

    rows, stats = load_rows()

    buckets = defaultdict(list)

    for row in rows:

        if not row["_authors"]:

            stats["NO_AUTHOR"] += 1
            continue

        key = (
            row["_title"],
            row["_authors"]
        )

        buckets[key].append(row)

    output = []

    for key, group in buckets.items():

        if len(group) == 1:
            continue

        # 제외 대상까지 포함해서 권차 존재 여부 확인
        known_volumes = {
            r["_volume"]
            for r in group
            if r["_volume"]
        }

        partitions = defaultdict(list)

        for row in group:

            if row["_derivative"]:

                stats["HOLD_DERIVATIVE"] += 1
                continue

            if not row["_author_safe"]:

                stats["HOLD_AUTHOR"] += 1
                continue

            volume = row["_volume"]

            if not volume and known_volumes:

                stats["HOLD_MISSING_VOLUME"] += 1
                continue

            partitions[volume].append(row)

        for volume, members in partitions.items():

            if len(members) < 2:
                continue

            if volume:

                decision = "PROPOSE_SAME_VOLUME"

            elif any(
                r["_series_risk"] for r in group
            ):

                decision = "HOLD_POSSIBLE_SERIES"

            elif all(
                r["_fiction"] for r in members
            ):

                decision = "PROPOSE_LITERARY_WORK"

            else:

                decision = "HOLD_UNKNOWN_VOLUME"

            members.sort(key=representative_rank)

            record = {
                "candidate_group_id": make_group_id(
                    ("work_v2", key, volume)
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
                    {
                        "isbn13": r["isbn13"],
                        "title": r["title"],
                        "publisher": r.get("publisher"),
                        "pub_year": r.get("pub_year"),
                        "kdc_code": r.get("kdc_code"),
                        "volume": r.get("volume"),
                        "contributors": (
                            r["contributors_parsed"]
                        ),
                    }
                    for r in members
                ],
            }

            output.append(record)

            stats[decision] += 1

    proposed = [
        g for g in output
        if g["decision"].startswith("PROPOSE_")
    ]

    reduction = sum(
        g["edition_count"] - 1
        for g in proposed
    )

    proposed_isbns = [
        r["isbn13"]
        for g in proposed
        for r in g["editions"]
    ]

    if len(proposed_isbns) != len(set(proposed_isbns)):
        raise RuntimeError("통합 후보 ISBN 중복")

    with OUTPUT.open("w", encoding="utf-8") as f:

        for record in output:
            f.write(
                json.dumps(
                    record,
                    ensure_ascii=False
                ) + "\n"
            )

    print("\n=== 판본 통합 후보 v2 ===")

    for name, count in sorted(stats.items()):
        print(f"{name:<35} {count:>10,}")

    print("\n전체 판본:", len(rows))
    print("전체 복수 판본 후보 그룹:", len(output))
    print("통합 제안 그룹:", len(proposed))
    print("통합 제안 판본:", len(proposed_isbns))
    print("예상 작품 감소:", reduction)
    print("통합 시 예상 작품:", len(rows) - reduction)

    print("\n=== 주요 작품 확인 ===")

    targets = {
        "데미안",
        "오만과편견",
        "어린왕자",
        "죄와벌",
        "물리의정석",
        "슬램덩크",
        "블리치",
    }

    for g in output:

        if g["work_title"] not in targets:
            continue

        print(
            f"\n{g['work_title']} | "
            f"{g['decision']} | "
            f"vol={g['volume']} | "
            f"{g['edition_count']}개 판본"
        )

        for row in g["editions"]:

            print(
                " ", row["isbn13"],
                "|", row["title"],
                "|", row["publisher"]
            )

    print("\n저장:", OUTPUT)
    print("DB 변경 없음")


if __name__ == "__main__":
    main()
