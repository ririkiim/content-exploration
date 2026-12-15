import argparse
import hashlib
import json
import os
import re
import unicodedata

from collections import Counter, defaultdict
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from dotenv import load_dotenv


# =====================================================
# 01. 설정
# =====================================================

BASE = Path(__file__).resolve().parent
ROOT = BASE.parents[1]

load_dotenv(ROOT / ".env")

DB_URL = os.environ["DATABASE_URL"]

SCHEMA = "book_ingestion"
RULE_VERSION = "book-entity-candidate-v2"

EXPECTED_BOOKS = 61908
EXPECTED_PARSED_CREDITS = 405
EXPECTED_BOOK_CREDITS = 368

PRIMARY_ROLES = {
    "author",
    "original_author",
    "comic_creator",
}

SUPPORTED_ROLES = PRIMARY_ROLES | {
    "illustrator",
}

LITERARY_TYPES = {
    "소설",
    "단편소설",
    "장편소설",
    "웹소설",
    "동화",
}

COMIC_TYPES = {
    "만화",
    "웹툰",
}

PLAY_TYPES = {
    "희곡",
}

BOOK_ORIGINAL_TYPES = (
    LITERARY_TYPES
    | COMIC_TYPES
    | PLAY_TYPES
)

COMPOSITE_ROLE_RE = re.compile(
    r"^\s*(글\s*[·ㆍ・/]\s*그림|글과\s*그림|만화|그림)"
    r"\s*[:：]\s*(.+?)\s*$"
)

COLLECTION_RE = re.compile(
    r"작품집|소설집|희곡집|단편집|중단편집|"
    r"중[·.\s]*단편소설|한데\s*묶|"
    r"수록|합본|선집"
)

COLLECTION_TITLE_RE = re.compile(
    r"^(.+?)\s+(?:중|수록)\s+(.+)$"
)

PUBLICATION_YEAR_RE = re.compile(
    r"\s*\((?:[^()]*,\s*)?\d{4}\)\s*$"
)

WRAPPERS = " \t\n\r[]『』「」〈〉《》“”‘’\"'`"


# =====================================================
# 02. 공통 함수
# =====================================================

def require(condition, message):

    if not condition:
        raise RuntimeError(message)


def norm(value):

    return " ".join(
        unicodedata.normalize(
            "NFC",
            str(value or "")
        ).lower().split()
    )


def compact(value):

    return "".join(norm(value).split())


def clean_wrappers(value):

    return str(value or "").strip(WRAPPERS)


def stable_id(prefix, *values):

    payload = json.dumps(
        values,
        ensure_ascii=False,
        separators=(",", ":"),
    )

    return prefix + hashlib.sha256(
        payload.encode("utf-8")
    ).hexdigest()[:32]


def json_value(value):

    if isinstance(value, str):

        try:
            return json.loads(value)

        except json.JSONDecodeError:
            return value

    return value


def explicit(basis):

    return basis in {
        "EXPLICIT",
        "EXPLICIT_COMPOSITE",
    }


def fetch(cur, sql):

    cur.execute(sql)

    return cur.fetchall()


def scalar(cur, sql):

    cur.execute(sql)

    return next(
        iter(cur.fetchone().values())
    )


def copy_rows(cur, table, columns, rows):

    count = 0

    with cur.copy(

        f"COPY {table} "
        f"({', '.join(columns)}) FROM STDIN"

    ) as cp:

        for row in rows:

            cp.write_row(row)

            count += 1

    print(f"COPY {table}: {count:,}")

    return count


# =====================================================
# 03. 도서 판본 및 기여자 정보 로드
# =====================================================

def load_books(cur):

    rows = fetch(cur, """
        SELECT

            c.content_id,
            c.title,
            c.normalized_title,
            c.original_title,

            b.book_edition_id,
            b.isbn13,
            b.publisher,
            b.description,

            s.metadata

        FROM public.content c

        JOIN public.book_edition b
            USING (content_id)

        JOIN book_ingestion.edition_state s
            USING (book_edition_id)

        WHERE c.content_type = 'book'
          AND c.merge_status = 'ACTIVE'

        ORDER BY
            c.content_id,
            b.book_edition_id
    """)

    books = defaultdict(list)

    publishers = set()

    for row in rows:

        books[row["content_id"]].append(row)

        if norm(row["publisher"]):

            publishers.add(
                norm(row["publisher"])
            )

    require(

        len(books) == EXPECTED_BOOKS,

        f"활성 도서 규모 변경: {len(books)}"
    )

    print("\n=== 도서 데이터 로드 ===")

    print(f"활성 도서: {len(books):,}")
    print(f"전체 판본: {len(rows):,}")
    print(f"고유 출판사: {len(publishers):,}")

    return rows, books, publishers


# =====================================================
# 04. 복합 기여자 역할 보완
# =====================================================

def recover_contributors(row):

    metadata = row["metadata"] or {}

    raw = str(
        metadata.get("authors_raw") or ""
    )

    original = metadata.get("contributors") or []

    if not isinstance(original, list):

        original = []

    contributors = {}

    def add(name, role, basis, evidence):

        name = str(name or "").strip()

        key = norm(name)

        if not key or role not in SUPPORTED_ROLES:

            return

        record_key = (role, key)

        record = {

            "name": name,

            "name_key": key,

            "role": role,

            "role_basis": basis or "UNKNOWN",

            "evidence": evidence,
        }

        old = contributors.get(record_key)

        if old is None or (

            explicit(basis)

            and not explicit(old["role_basis"])

        ):

            contributors[record_key] = record

    # -------------------------------------------------
    # 기존 기여자 파싱 결과 보존
    # -------------------------------------------------

    for item in original:

        if not isinstance(item, dict):

            continue

        add(

            item.get("name"),

            item.get("role"),

            item.get("role_basis"),

            {
                "source": "structured_contributors",
                "original_item": item,
            }
        )

    # -------------------------------------------------
    # 기존 파서에서 누락된 복합 역할 복구
    #
    # 글·그림: 조현아
    # 만화: 슬리피-C
    # 그림: 김세현
    # -------------------------------------------------

    for part in re.split(r"[;；]", raw):

        match = COMPOSITE_ROLE_RE.fullmatch(
            part.strip()
        )

        if not match:

            continue

        role_text, name = match.groups()

        name = name.strip()

        # 여러 사람의 이름이나 부가 역할이
        # 혼재할 수 있는 경우 자동 복구하지 않는다.

        if re.search(

            r"[,，;/:：]|(?:\s외\s|\s등$)",

            name,

        ):

            continue

        if norm(role_text) == "만화":

            role = "comic_creator"

        elif norm(role_text) == "그림":

            role = "illustrator"

        else:

            role = "author"

        add(

            name,

            role,

            "EXPLICIT_COMPOSITE",

            {

                "source": "authors_raw",

                "matched_text": part.strip(),

                "original_role": role_text,
            }
        )

    return list(contributors.values())


def build_author_occurrences(rows):

    occurrences = []

    by_edition = {}

    empty_before = set()
    empty_after = set()

    before_by_book = defaultdict(list)
    after_by_book = defaultdict(list)

    recovered_editions = set()

    no_explicit_primary_editions = set()

    explicit_primary_by_book = defaultdict(list)

    for row in rows:

        metadata = row["metadata"] or {}

        contributors = recover_contributors(row)

        edition_id = row["book_edition_id"]

        content_id = row["content_id"]

        by_edition[edition_id] = contributors

        original = metadata.get("contributors") or []

        has_original = (

            isinstance(original, list)

            and any(

                isinstance(x, dict)

                and norm(x.get("name"))

                for x in original
            )
        )

        has_after = (

            has_original

            or bool(contributors)
        )

        before_by_book[content_id].append(
            has_original
        )

        after_by_book[content_id].append(
            has_after
        )

        if not has_original:

            empty_before.add(edition_id)

        if not has_after:

            empty_after.add(edition_id)

        if any(

            x["role_basis"] == "EXPLICIT_COMPOSITE"

            for x in contributors

        ):

            recovered_editions.add(edition_id)

        has_explicit_primary = any(

            x["role"] in PRIMARY_ROLES

            and explicit(x["role_basis"])

            for x in contributors
        )

        explicit_primary_by_book[
            content_id
        ].append(
            has_explicit_primary
        )

        if not has_explicit_primary:

            no_explicit_primary_editions.add(
                edition_id
            )

        for person in contributors:

            occurrences.append({

                "content_id": content_id,

                "book_edition_id": edition_id,

                "isbn13": row["isbn13"],

                "publisher": row["publisher"],

                "kdc_code": (
                    str(metadata["kdc_code"])

                    if metadata.get("kdc_code")
                       is not None

                    else None
                ),

                **person,
            })

    counts = Counter(

        (
            r["role"],
            r["role_basis"],
        )

        for r in occurrences
    )

    print("\n=== 판본별 기여자 근거 ===")

    for key, count in counts.most_common():

        print(key, count)

    print("\n=== 기여자 파싱 누락 분석 ===")

    print(
        "기존 기여자 없는 판본:",
        len(empty_before)
    )

    print(
        "보완 후 기여자 없는 판본:",
        len(empty_after)
    )

    print(
        "기존 모든 판본에 기여자가 없는 작품:",
        sum(
            not any(values)
            for values in before_by_book.values()
        )
    )

    print(
        "보완 후 모든 판본에 기여자가 없는 작품:",
        sum(
            not any(values)
            for values in after_by_book.values()
        )
    )

    print(
        "복합 역할 복구 판본:",
        len(recovered_editions)
    )

    print(
        "보완 후 명시 저자·원저자·만화 창작자 없는 판본:",
        len(no_explicit_primary_editions)
    )

    print(
        "모든 판본에 명시 주 기여자가 없는 작품:",
        sum(
            not any(values)
            for values
            in explicit_primary_by_book.values()
        )
    )

    return occurrences, by_edition


# =====================================================
# 05. 일반 도서 저자 이름 후보 구축
# =====================================================

def build_author_groups(occurrences):

    groups = defaultdict(list)

    for row in occurrences:

        # 명시 역할만 저자 이름 그룹에 포함한다.
        # 삽화가와 추론된 저자는 원본 근거에만 보존한다.

        if (

            explicit(row["role_basis"])

            and row["role"] in PRIMARY_ROLES

        ):

            groups[
                row["name_key"]
            ].append(row)

    results = []

    for key, rows in sorted(groups.items()):

        works = {

            r["content_id"]

            for r in rows
        }

        editions = {

            r["book_edition_id"]

            for r in rows
        }

        publishers = {

            norm(r["publisher"])

            for r in rows

            if norm(r["publisher"])
        }

        majors = set()

        for r in rows:

            code = str(
                r["kdc_code"] or ""
            ).strip()

            if re.fullmatch(

                r"[0-9]{1,3}(?:\.[0-9]+)?",

                code,

            ):

                integer_part = code.split(".")[0]

                majors.add(
                    integer_part.zfill(3)[0]
                )

        # 동명이인 확정 기준이 아니라
        # 검토 우선순위를 구분하기 위한 위험 지표.

        ambiguity_risk = (

            len(works) >= 3

            and len(majors) >= 3

            and len(publishers) >= 3
        )

        display_counts = Counter(

            r["name"]

            for r in rows
        )

        display_name = sorted(

            display_counts,

            key=lambda name: (
                -display_counts[name],
                name,
            )

        )[0]

        results.append({

            "author_candidate_id":
                stable_id("BA_", key),

            "name_key": key,

            "display_name": display_name,

            "work_count": len(works),

            "edition_count": len(editions),

            "publisher_count": len(publishers),

            "kdc_major_count": len(majors),

            "kdc_majors": sorted(majors),

            "identity_status": "CANDIDATE",

            "identity_risk": (

                "AMBIGUOUS_COMMON_NAME"

                if ambiguity_risk

                else "UNRESOLVED_IDENTITY"
            ),

            "next_hop_eligible": False,
        })

    print("\n=== 일반 저자 이름 후보 ===")

    print(
        "고유 저자 이름:",
        len(results)
    )

    print(
        "명시 저자 근거 보유 작품:",
        len({

            r["content_id"]

            for rows in groups.values()

            for r in rows
        })
    )

    print(

        Counter(

            r["identity_risk"]

            for r in results
        )
    )

    return results


# =====================================================
# 06. KMDb 원작 크레디트 및 기존 WORK 근거 로드
# =====================================================

def load_original_sources(cur):

    credits = fetch(cur, """
        SELECT

            credit_id,
            kmdb_id,
            movie_title,
            person_id,
            person_name,
            person_name_en,
            original_title,
            original_type,
            original_parse_status,
            raw_staff_etc

        FROM public.kmdb_credit

        WHERE link_role = 'original_author'

          AND original_parse_status = 'parsed'

          AND NULLIF(
              btrim(original_title), ''
          ) IS NOT NULL

        ORDER BY credit_id
    """)

    require(

        len(credits) == EXPECTED_PARSED_CREDITS,

        f"파싱 크레디트 규모 변경: {len(credits)}"
    )

    book_credits = [

        r for r in credits

        if r["original_type"]
           in BOOK_ORIGINAL_TYPES
    ]

    require(

        len(book_credits) == EXPECTED_BOOK_CREDITS,

        f"도서 원작 크레디트 규모 변경: "
        f"{len(book_credits)}"
    )

    print("\n=== 원작 크레디트 범위 ===")

    print(
        "전체 파싱 성공:",
        len(credits)
    )

    print(
        "도서 매칭 대상:",
        len(book_credits)
    )

    print(
        "비도서 원작 유형:",
        len(credits) - len(book_credits)
    )

    # -------------------------------------------------
    # KMDb 영화 ID → 통합 콘텐츠 ID
    # -------------------------------------------------

    source_maps = fetch(cur, """
        SELECT
            sm.source_id,
            sm.content_id,
            c.content_type,
            c.merge_status
        FROM public.content_source_map sm
        JOIN public.content c USING (content_id)
        WHERE sm.source_name = 'kmdb_movie'
    """)

    all_mapped_sources = set()
    source_to_content = defaultdict(set)

    for r in source_maps:
        all_mapped_sources.add(r["source_id"])

        if (
            r["content_type"] in {"movie", "tv"}
            and r["merge_status"] == "ACTIVE"
        ):
            source_to_content[r["source_id"]].add(
                r["content_id"]
            )

    source_to_content = defaultdict(set)

    for r in source_maps:

        source_to_content[
            r["source_id"]
        ].add(
            r["content_id"]
        )

    # -------------------------------------------------
    # 기존 영화 → WORK 연결
    # -------------------------------------------------

    work_links = fetch(cur, """
        SELECT

            ce.content_id,
            ce.entity_id,
            ce.fact_status,
            ce.evidence_status

        FROM public.content_entity ce

        JOIN public.entity e
            USING (entity_id)

        WHERE e.entity_type = 'WORK'

          AND ce.link_role = 'original_story'

          AND ce.fact_status <> 'rejected'
    """)

    film_works = defaultdict(set)

    verified_film_works = defaultdict(set)

    for r in work_links:

        film_works[
            r["content_id"]
        ].add(
            r["entity_id"]
        )

        if (

            r["fact_status"] == "verified"

            and r["evidence_status"] == "checked"

        ):

            verified_film_works[
                r["content_id"]
            ].add(
                r["entity_id"]
            )

    # -------------------------------------------------
    # 기존 WORK → PERSON 및 원본 출처
    # -------------------------------------------------

    relations = fetch(cur, """
        SELECT

            r.entity_relation_id,

            r.from_entity_id AS work_id,

            r.to_entity_id AS person_entity_id,

            r.source_ref,

            r.fact_status,

            r.evidence_status,

            r.relation_basis,

            r.next_hop_eligible,

            w.entity_name AS work_name,

            p.entity_name AS person_name,

            m.kmdb_person_id AS mapped_person_id

        FROM public.entity_relation r

        JOIN public.entity w
          ON w.entity_id = r.from_entity_id

        JOIN public.entity p
          ON p.entity_id = r.to_entity_id

        LEFT JOIN public.screen_person_identity_map m
          ON m.entity_id = r.to_entity_id

        WHERE r.relation_type = 'WRITTEN_BY'

          AND r.fact_status <> 'rejected'

          AND w.entity_type = 'WORK'

          AND p.entity_type = 'PERSON'
    """)

    credit_refs = defaultdict(list)

    for r in relations:

        refs = json_value(
            r["source_ref"]
        )

        if not isinstance(refs, list):

            continue

        for ref in refs:

            match = re.fullmatch(

                r"kmdb_credit:([0-9]+)",

                str(ref),
            )

            if match:

                credit_refs[

                    int(match.group(1))

                ].append(r)

    # -------------------------------------------------
    # 기존 WORK 검증 별칭
    # -------------------------------------------------

    aliases = fetch(cur, """
        SELECT

            a.entity_id,
            a.alias_text

        FROM public.entity_alias a

        JOIN public.entity e
            USING (entity_id)

        WHERE e.entity_type = 'WORK'

          AND a.status = 'verified'
    """)

    work_aliases = defaultdict(set)

    for r in aliases:

        work_aliases[
            r["entity_id"]
        ].add(
            r["alias_text"]
        )

    # -------------------------------------------------
    # 동일 영화·원작 제목·원작 유형 기준 그룹화
    #
    # 서로 다른 영화에 등장하는 원작을
    # 이름만으로 자동 병합하지 않는다.
    # -------------------------------------------------

    grouped = defaultdict(list)

    for r in credits:

        key = (

            r["kmdb_id"],

            norm(r["original_title"]),

            norm(r["original_type"]),
        )

        grouped[key].append(r)

    results = []

    for key, rows in sorted(grouped.items()):

        kmdb_id, title_key, type_key = key

        film_ids = source_to_content.get(

            kmdb_id,

            set()
        )

        film_id = (

            next(iter(film_ids))

            if len(film_ids) == 1

            else None
        )

        current_works = film_works.get(

            film_id,

            set()
        )

        current_verified_works = (

            verified_film_works.get(

                film_id,

                set()
            )
        )

        # 원본 크레디트와 기존 엔터티 관계의
        # 출처 일관성 감사 결과

        refs = []

        for credit in rows:

            for ref in credit_refs[
                credit["credit_id"]
            ]:

                source_person_id = (
                    credit["person_id"]
                )

                mapped_person_id = (
                    ref["mapped_person_id"]
                )

                if not source_person_id:

                    person_check = (
                        "NO_KMDB_PERSON_ID"
                    )

                elif not mapped_person_id:

                    person_check = (
                        "NO_SCREEN_IDENTITY_MAPPING"
                    )

                elif (
                    source_person_id
                    == mapped_person_id
                ):

                    person_check = (
                        "KMDB_PERSON_ID_MATCH"
                    )

                else:

                    person_check = (
                        "HOLD_PERSON_ID_MISMATCH"
                    )

                refs.append({

                    **ref,

                    "credit_id":
                        credit["credit_id"],

                    "source_movie_match": (

                        film_id is not None

                        and ref["work_id"]
                            in current_verified_works
                    ),

                    "source_person_name_match": (

                        norm(ref["person_name"])

                        == norm(
                            credit["person_name"]
                        )
                    ),

                    "source_person_id_check":
                        person_check,
                })

        referenced_works = {

            r["work_id"]

            for r in refs
        }

        all_credits_linked = all(

            credit_refs[r["credit_id"]]

            for r in rows
        )

        existing_work_id = None

        if film_id is None:
            if kmdb_id not in all_mapped_sources:
                status = "HOLD_SOURCE_MOVIE_NOT_IN_CATALOGUE"
            elif not film_ids:
                status = "HOLD_NO_ACTIVE_CONTENT"
            else:
                status = "HOLD_MULTIPLE_CONTENTS"

        elif (

            len(referenced_works) == 1

            and all_credits_linked

            and referenced_works
                <= current_verified_works

        ):

            existing_work_id = next(
                iter(referenced_works)
            )

            if any(

                r["source_person_id_check"]
                == "HOLD_PERSON_ID_MISMATCH"

                for r in refs

            ):

                status = (
                    "HOLD_PERSON_ID_MISMATCH"
                )

            elif any(

                not r["source_person_name_match"]

                for r in refs

            ):

                status = (
                    "HOLD_SOURCE_PERSON_NAME"
                )

            else:

                status = "EXISTING_WORK"

        elif referenced_works or current_works:

            status = (
                "HOLD_EXISTING_WORK_CONFLICT"
            )

        else:

            status = "NEW_WORK_CANDIDATE"

        # 기존 WORK 대표명 및 별칭도 검색에 활용

        canonical_names = {

            r["work_name"]

            for r in refs

            if r["work_id"] == existing_work_id
        }

        eligible = (

            rows[0]["original_type"]

            in BOOK_ORIGINAL_TYPES
        )

        results.append({

            "source_group_id":
                stable_id("OW_", *key),

            "kmdb_id": kmdb_id,

            "film_id": film_id,

            "existing_work_id":
                existing_work_id,

            "source_status": status,

            "original_title":
                rows[0]["original_title"],

            "original_type":
                rows[0]["original_type"],

            "book_matching_eligible":
                eligible,

            "author_keys": sorted({

                norm(r["person_name"])

                for r in rows

                if norm(r["person_name"])
            }),

            "credit_ids": sorted({

                r["credit_id"]

                for r in rows
            }),

            "aliases": sorted(

                work_aliases.get(

                    existing_work_id,

                    set()
                )
            ),

            "canonical_names":
                sorted(canonical_names),

            "credits": rows,

            "existing_relations": refs,
        })

    all_credit_ids = [

        credit_id

        for r in results

        for credit_id in r["credit_ids"]
    ]

    require(

        len(all_credit_ids)
        == EXPECTED_PARSED_CREDITS,

        "원작 크레디트 수 불일치"
    )

    require(

        len(set(all_credit_ids))
        == EXPECTED_PARSED_CREDITS,

        "원작 크레디트 중복"
    )

    print("\n=== 원작 출처 그룹 ===")

    print("전체 그룹:", len(results))

    for status, count in Counter(

        r["source_status"]

        for r in results

    ).most_common():

        print(status, count)

    print(

        "도서 매칭 가능 그룹:",

        sum(

            r["book_matching_eligible"]

            for r in results
        )
    )

    print(

        "기존 WORK 출처 영화 일치:",

        sum(

            ref["source_movie_match"]

            for r in results

            for ref in r["existing_relations"]
        )
    )

    return results


# =====================================================
# 07. 검색용 원작 제목 정규화
# =====================================================

def title_variants(source, publishers):

    raw = source["original_title"]

    # -------------------------------------------------
    # 수록 작품 형태
    #
    # 대도시의 사랑법」 중 『재희』(창비, 2019)
    #
    # 부모 책 제목으로 검색하되
    # 원작이 책 전체와 동일하다고 판단하지 않는다.
    # -------------------------------------------------

    collection_text = PUBLICATION_YEAR_RE.sub(

        "",

        raw,
    )

    collection_match = COLLECTION_TITLE_RE.match(
        collection_text
    )

    if collection_match:

        parent, child = collection_match.groups()

        return [{

            "name": clean_wrappers(parent),

            "basis": "COLLECTION_PARENT",

            "contained_title":
                clean_wrappers(child),
        }]

    variants = {

        (raw, "RAW_TITLE")
    }

    for name in source["canonical_names"]:

        variants.add(
            (name, "CANONICAL_NAME")
        )

    for alias in source["aliases"]:

        variants.add(
            (alias, "VERIFIED_ALIAS")
        )

    # -------------------------------------------------
    # [제목]/출판사, [제목]/2016 문학동네 刊
    # -------------------------------------------------

    bracket = re.match(

        r"^\[([^]]+)\](.*)$",

        raw,
    )

    if bracket:

        title, tail = bracket.groups()

        tail = tail.strip()

        publisher_tail = norm(

            tail.lstrip("/")
        )

        if (

            not tail

            or publisher_tail in publishers

            or re.fullmatch(

                r"/?\s*(?:\d{4}\s*)?.+刊",

                tail,
            )

        ):

            variants.add(
                (title, "BRACKET_TITLE")
            )

    # -------------------------------------------------
    # 출판연도 및 출판 정보 제거
    # -------------------------------------------------

    for name, basis in list(variants):

        stripped_year = (

            PUBLICATION_YEAR_RE.sub(

                "",

                name,
            )
        )

        if stripped_year != name:

            variants.add((

                clean_wrappers(stripped_year),

                "PUBLICATION_YEAR_REMOVED",
            ))

        if "/" in name:

            left, right = name.rsplit("/", 1)

            publisher_key = norm(right)

            if (

                publisher_key in publishers

                or re.fullmatch(

                    r"\s*(?:\d{4}\s*)?.+刊",

                    right,
                )

            ):

                variants.add((

                    clean_wrappers(left),

                    "PUBLISHER_REMOVED",
                ))

    # -------------------------------------------------
    # 인용 부호 제거
    # -------------------------------------------------

    for name, basis in list(variants):

        cleaned = clean_wrappers(name)

        if cleaned != name:

            variants.add((

                cleaned,

                "WRAPPER_REMOVED",
            ))

    return [

        {

            "name": name,

            "basis": basis,

            "contained_title": None,
        }

        for name, basis in sorted(variants)

        if norm(name)
    ]


def build_book_title_index(books):

    index = defaultdict(set)

    for content_id, editions in books.items():

        row = editions[0]

        for field in (

            "title",

            "normalized_title",

            "original_title",
        ):

            key = norm(row[field])

            if not key:

                continue

            index[

                ("EXACT", key)

            ].add((

                content_id,

                field,
            ))

            short_key = compact(key)

            # 두 글자 이하 제목은 공백 제거 비교 금지

            if len(short_key) >= 3:

                index[

                    ("COMPACT", short_key)

                ].add((

                    content_id,

                    field,
                ))

    return index


# =====================================================
# 08. 원작 및 도서 형식 분류
# =====================================================

def original_format(original_type):

    if original_type in LITERARY_TYPES:

        return "LITERARY"

    if original_type in COMIC_TYPES:

        return "COMIC"

    if original_type in PLAY_TYPES:

        return "PLAY"

    return "OTHER_OR_UNKNOWN"


def book_format(row, contributors):

    metadata = row["metadata"] or {}

    categories = metadata.get("categories") or {}

    if not isinstance(categories, dict):

        categories = {}

    category_text = " | ".join(

        str(v)

        for v in categories.values()
    )

    roles = {

        r["role"]

        for r in contributors

        if explicit(r["role_basis"])
    }

    description = str(

        row["description"]

        or metadata.get("description")

        or ""
    )

    kdc_name = str(

        metadata.get("kdc_name")

        or ""
    )

    # -------------------------------------------------
    # 1순위: 명시 기여자 역할
    # -------------------------------------------------

    if "comic_creator" in roles:

        return (
            "COMIC",
            "EXPLICIT_COMIC_CREATOR"
        )

    # -------------------------------------------------
    # 2순위: 세부 상품 카테고리
    # -------------------------------------------------

    if re.search(

        r"웹툰|그래픽\s*노블|만화",

        category_text,

    ):

        return (
            "COMIC",
            "BOOK_CATEGORY"
        )

    # -------------------------------------------------
    # 3순위: 책 소개의 명시적 형식 표현
    # -------------------------------------------------

    if re.search(

        r"그래픽\s*노블\s*(?:데뷔작|작품)|"
        r"웹툰\s*단행본|"
        r"만화\s*단행본|"
        r"웹\s*소설.{0,30}웹툰으로",

        description,

    ):

        return (
            "COMIC",
            "DESCRIPTION_FORMAT"
        )

    # 확인된 만화 계열 상품 코드
    # 정확한 세부 형식이 불명확하므로 보조 근거로만 사용

    if any(

        str(key).startswith("001001008")

        for key in categories

    ):

        return (
            "COMIC_HINT",
            "CATEGORY_PREFIX_HINT"
        )

    # -------------------------------------------------
    # 4순위: KDC 및 문학 카테고리
    # -------------------------------------------------

    if "희곡" in kdc_name:

        return (
            "PLAY",
            "KDC_HINT"
        )

    if re.search(

        r"소설|동화|어린이 문학",

        kdc_name + " " + category_text,

    ):

        return (
            "LITERARY",
            "LITERARY_CATEGORY_OR_KDC"
        )

    return (
        "UNKNOWN",
        "NO_FORMAT_EVIDENCE"
    )


# =====================================================
# 09. 판본별 제목·저자·형식 검증
# =====================================================

def edition_check(

    source,

    row,

    contributors,

    title_evidence,

):

    metadata = row["metadata"] or {}

    explicit_rows = [

        r for r in contributors

        if explicit(r["role_basis"])
    ]

    original_authors = {

        r["name_key"]

        for r in explicit_rows

        if r["role"] == "original_author"
    }

    authors = {

        r["name_key"]

        for r in explicit_rows

        if r["role"] == "author"
    }

    comic_creators = {

        r["name_key"]

        for r in explicit_rows

        if r["role"] == "comic_creator"
    }

    inferred_names = {

        r["name_key"]

        for r in contributors

        if (

            not explicit(r["role_basis"])

            and r["role"] in PRIMARY_ROLES
        )
    }

    # 원저자가 명시되어 있다면
    # 각색자와 원저자를 섞어서 비교하지 않는다.

    actual_names = (

        original_authors

        or (authors | comic_creators)
    )

    expected_names = set(
        source["author_keys"]
    )

    src_format = original_format(

        source["original_type"]
    )

    dst_format, format_basis = book_format(

        row,

        contributors,
    )

    description = str(

        row["description"]

        or metadata.get("description")

        or ""
    )

    toc = str(

        metadata.get("toc")

        or ""
    )

    context = description + "\n" + toc

    collection_risk = bool(

        COLLECTION_RE.search(context)
    )

    parent_title_match = any(

        x["basis"] == "COLLECTION_PARENT"

        for x in title_evidence
    )

    quoted_titles = {

        norm(clean_wrappers(x))

        for x in re.findall(

            r"[「『〈《](.*?)[」』〉》]",

            context,
        )
    }

    target_titles = {

        norm(clean_wrappers(x["name"]))

        for x in title_evidence
    }

    contained_titles = {

        norm(x["contained_title"])

        for x in title_evidence

        if x["contained_title"]
    }

    # 일반 제목이 아니라 실제 수록 작품 제목을 확인한다.

    collection_targets = (

        contained_titles

        if parent_title_match

        else target_titles
    )

    explicit_title_in_collection = bool(

        quoted_titles & collection_targets
    )

    # 인용 부호가 없어도 목차의 독립적인 행에
    # 수록 작품 제목이 존재하면 근거로 보존한다.

    toc_titles = {

        norm(clean_wrappers(line))

        for line in toc.splitlines()

        if norm(line)
    }

    title_in_toc = bool(

        toc_titles & collection_targets
    )

    role = None
    author_match = False

    if not expected_names:
        decision = "HOLD_NO_SOURCE_AUTHOR"

    elif not actual_names:
        if inferred_names & expected_names:
            decision = "HOLD_INFERRED_AUTHOR"
        else:
            decision = "HOLD_NO_EXPLICIT_AUTHOR"

    elif actual_names != expected_names:
        decision = (
            "HOLD_PARTIAL_AUTHOR_MATCH"
            if actual_names & expected_names
            else "HOLD_AUTHOR_MISMATCH"
        )

    else:
        author_match = True

        # 1. 수록 관계
        if parent_title_match or collection_risk:
            if explicit_title_in_collection or title_in_toc:
                role = "contains_work"
                decision = "CONTAINS_CANDIDATE"
            else:
                decision = "HOLD_COLLECTION_EVIDENCE"

        # 2. 소설 원작 -> 웹툰·만화 각색
        elif (
            src_format == "LITERARY"
            and dst_format == "COMIC"
            and original_authors == expected_names
        ):
            role = "based_on"
            decision = "DERIVED_FROM_CANDIDATE"

        # 3. 동일한 원작 형식
        elif (
            src_format == dst_format
            and src_format in {"LITERARY", "COMIC", "PLAY"}
            and (authors | comic_creators) == expected_names
        ):
            role = "represents_work"
            decision = "REPRESENTS_WORK_CANDIDATE"

        # 4. 만화 계열 세부 카테고리 + 저자 일치
        elif (
            src_format == "COMIC"
            and dst_format == "COMIC_HINT"
            and actual_names == expected_names
            and (authors | comic_creators) == expected_names
        ):
            categories = metadata.get("categories") or {}

            comic_category_codes = {
                "001001008012",
                "001001008025",
            }

            if (
                isinstance(categories, dict)
                and comic_category_codes.intersection(categories)
            ):
                role = "represents_work"
                decision = "REPRESENTS_WORK_CANDIDATE"
                format_basis = "COMIC_CATEGORY_WITH_AUTHOR_MATCH"
            else:
                decision = "HOLD_FORMAT_EVIDENCE"

        # 5. 나머지 형식 불명확 후보
        else:
            decision = "HOLD_FORMAT_EVIDENCE"



    return {

        "book_edition_id":
            row["book_edition_id"],

        "isbn13":
            row["isbn13"],

        "publisher":
            row["publisher"],

        "volume":
            metadata.get("volume"),

        "kdc_code":
            metadata.get("kdc_code"),

        "categories":
            metadata.get("categories"),

        "authors_raw":
            metadata.get("authors_raw"),

        "contributors":
            contributors,

        "source_format":
            src_format,

        "book_format":
            dst_format,

        "format_basis":
            format_basis,

        "expected_authors":
            sorted(expected_names),

        "matched_book_authors":
            sorted(actual_names),

        "author_match":
            author_match,

        "collection_risk":
            collection_risk,

        "parent_title_match":
            parent_title_match,

        "contained_titles":
            sorted(contained_titles),

        "explicit_title_in_collection":
            explicit_title_in_collection,

        "title_in_toc":
            title_in_toc,

        "description_preview":
            description[:500],

        "toc_preview":
            toc[:500],

        "proposed_link_role":
            role,

        "decision":
            decision,
    }


# =====================================================
# 10. 전체 WORK–도서 후보 생성
# =====================================================

def build_work_candidates(

    sources,

    books,

    publishers,

    by_edition,

):

    index = build_book_title_index(
        books
    )

    results = []

    for source in sources:

        # 영화·드라마·연극·뮤지컬 등의
        # 원작 크레디트는 도서 매칭에서 제외한다.
        # 원본 출처 테이블에는 모두 보존한다.

        if not source["book_matching_eligible"]:

            continue

        variants = title_variants(

            source,

            publishers,
        )

        matches = defaultdict(dict)

        for variant in variants:

            key = norm(variant["name"])

            queries = [

                ("EXACT", key)
            ]

            compact_key = compact(key)

            if len(compact_key) >= 3:

                queries.append(

                    ("COMPACT", compact_key)
                )

            for mode, query in queries:

                for book_id, field in sorted(

                    index.get(

                        (mode, query),

                        set()
                    )
                ):

                    evidence = {

                        **variant,

                        "book_title_field":
                            field,

                        "match_mode":
                            mode,
                    }

                    evidence_key = (

                        variant["name"],

                        variant["basis"],

                        field,

                        mode,
                    )

                    matches[book_id][

                        evidence_key

                    ] = evidence

        for book_id, evidence in sorted(

            matches.items()
        ):

            title_evidence = list(

                evidence.values()
            )

            exact_title_match = any(

                x["match_mode"] == "EXACT"

                and x["basis"] in {

                    "RAW_TITLE",

                    "CANONICAL_NAME",

                    "VERIFIED_ALIAS",
                }

                and x["book_title_field"] == "title"

                for x in title_evidence
            )

            title_match_class = (

                "EXACT"

                if exact_title_match

                else "EXPANDED"
            )

            edition_results = [

                edition_check(

                    source,

                    row,

                    by_edition[
                        row["book_edition_id"]
                    ],

                    title_evidence,
                )

                for row in books[book_id]
            ]

            decisions = {

                x["decision"]

                for x in edition_results
            }

            author_matches = sum(

                x["author_match"]

                for x in edition_results
            )

            roles = {

                x["proposed_link_role"]

                for x in edition_results

                if x["proposed_link_role"]
            }

            role = None

            if source["source_status"].startswith(

                "HOLD_"

            ):

                decision = (
                    source["source_status"]
                )

            elif author_matches == 0:

                if (
                    "HOLD_AUTHOR_MISMATCH"
                    in decisions
                ):

                    decision = (
                        "HOLD_AUTHOR_MISMATCH"
                    )

                elif (
                    "HOLD_PARTIAL_AUTHOR_MATCH"
                    in decisions
                ):

                    decision = (
                        "HOLD_PARTIAL_AUTHOR_MATCH"
                    )

                elif (
                    "HOLD_INFERRED_AUTHOR"
                    in decisions
                ):

                    decision = (
                        "HOLD_INFERRED_AUTHOR"
                    )

                else:

                    decision = (
                        "HOLD_INSUFFICIENT_EVIDENCE"
                    )

            elif (

                author_matches
                != len(edition_results)

                or len(decisions) > 1

                or len(roles) > 1

            ):

                decision = (
                    "HOLD_EDITION_CONFLICT"
                )

            else:

                decision = next(
                    iter(decisions)
                )

                if len(roles) == 1:

                    role = next(
                        iter(roles)
                    )

            results.append({

                "source_group_id":
                    source["source_group_id"],

                "film_id":
                    source["film_id"],

                "existing_work_id":
                    source["existing_work_id"],

                "source_status":
                    source["source_status"],

                "original_title":
                    source["original_title"],

                "original_type":
                    source["original_type"],

                "content_id":
                    book_id,

                "book_title":
                    books[book_id][0]["title"],

                "source_author_keys":
                    source["author_keys"],

                "title_match_class":
                    title_match_class,

                "edition_count":
                    len(edition_results),

                "author_match_editions":
                    author_matches,

                "proposed_link_role":
                    role,

                "decision":
                    decision,

                "fact_status":
                    "proposed",

                "next_hop_eligible":
                    False,

                "evidence": {

                    "title_matches":
                        title_evidence,

                    "edition_checks":
                        edition_results,
                },
            })

    # =================================================
    # 하나의 도서에 여러 원작 후보가 존재하는 경우
    # 기존 WORK ID가 같은 경우만 동일 후보로 간주.
    #
    # 신규 원작은 제목·저자가 같더라도
    # 서로 다른 출처 그룹을 자동 병합하지 않는다.
    # =================================================

    identities = defaultdict(set)

    for r in results:

        if not r["author_match_editions"]:

            continue

        if r["existing_work_id"] is not None:

            identity = (

                "EXISTING",

                r["existing_work_id"],
            )

        else:

            identity = (

                "UNRESOLVED",

                r["source_group_id"],
            )

        identities[

            r["content_id"]

        ].add(identity)

    for r in results:

        r["work_identity_candidates"] = len(

            identities[r["content_id"]]
        )

        if (

            r["author_match_editions"] > 0

            and r["work_identity_candidates"] > 1

        ):

            r["evidence"][
                "decision_before_ambiguity"
            ] = r["decision"]

            r["decision"] = "HOLD_AMBIGUOUS_WORK"

            r["proposed_link_role"] = None

    print("\n=== 전체 원작 매칭 결과 ===")

    print("전체 후보:", len(results))

    counts = Counter(

        (

            r["source_status"],

            r["decision"],
        )

        for r in results
    )

    for key, count in sorted(counts.items()):

        print(key, count)

    return results


# =====================================================
# 11. 후보 테이블 DDL
# =====================================================

DDL = """

CREATE TABLE book_ingestion.book_author_occurrence_v2 (

    book_edition_id bigint NOT NULL
        REFERENCES public.book_edition(
            book_edition_id
        ),

    content_id bigint NOT NULL
        REFERENCES public.content(
            content_id
        ),

    isbn13 text,

    name_key text NOT NULL,

    author_name text NOT NULL,

    author_role text NOT NULL
        CHECK (
            author_role IN (
                'author',
                'original_author',
                'comic_creator',
                'illustrator'
            )
        ),

    role_basis text NOT NULL,

    publisher text,

    kdc_code text,

    source text NOT NULL,

    rule_version text NOT NULL,

    evidence jsonb NOT NULL,

    PRIMARY KEY (

        book_edition_id,

        author_role,

        name_key
    )
);


CREATE TABLE book_ingestion.book_author_name_candidate_v2 (

    author_candidate_id text PRIMARY KEY,

    name_key text NOT NULL UNIQUE,

    display_name text NOT NULL,

    work_count bigint NOT NULL,

    edition_count bigint NOT NULL,

    publisher_count bigint NOT NULL,

    kdc_major_count integer NOT NULL,

    kdc_majors text[] NOT NULL,

    identity_status text NOT NULL
        CHECK (
            identity_status = 'CANDIDATE'
        ),

    identity_risk text NOT NULL,

    next_hop_eligible boolean NOT NULL
        CHECK (
            NOT next_hop_eligible
        ),

    source text NOT NULL,

    rule_version text NOT NULL
);


CREATE TABLE book_ingestion.book_original_source_v2 (

    source_group_id text PRIMARY KEY,

    kmdb_id text NOT NULL,

    film_id bigint
        REFERENCES public.content(
            content_id
        ),

    existing_work_id bigint
        REFERENCES public.entity(
            entity_id
        ),

    original_title text NOT NULL,

    original_type text,

    book_matching_eligible boolean NOT NULL,

    author_keys text[] NOT NULL,

    credit_ids bigint[] NOT NULL,

    source_status text NOT NULL,

    rule_version text NOT NULL,

    evidence jsonb NOT NULL
);


CREATE TABLE book_ingestion.book_work_match_candidate_v2 (

    source_group_id text NOT NULL
        REFERENCES book_ingestion.book_original_source_v2(
            source_group_id
        ),

    content_id bigint NOT NULL
        REFERENCES public.content(
            content_id
        ),

    existing_work_id bigint
        REFERENCES public.entity(
            entity_id
        ),

    title_match_class text NOT NULL
        CHECK (
            title_match_class IN (
                'EXACT',
                'EXPANDED'
            )
        ),

    proposed_link_role text
        CHECK (
            proposed_link_role IN (
                'represents_work',
                'based_on',
                'contains_work'
            )
        ),

    decision text NOT NULL,

    edition_count integer NOT NULL
        CHECK (
            edition_count > 0
        ),

    author_match_editions integer NOT NULL,

    work_identity_candidates integer NOT NULL,

    fact_status text NOT NULL
        CHECK (
            fact_status = 'proposed'
        ),

    next_hop_eligible boolean NOT NULL
        CHECK (
            NOT next_hop_eligible
        ),

    rule_version text NOT NULL,

    evidence jsonb NOT NULL,

    PRIMARY KEY (

        source_group_id,

        content_id
    ),

    CHECK (
        author_match_editions >= 0
        AND author_match_editions <= edition_count
    )
);


CREATE INDEX idx_book_author_occurrence_name_v2

ON book_ingestion.book_author_occurrence_v2(
    name_key
);


CREATE INDEX idx_book_author_occurrence_content_v2

ON book_ingestion.book_author_occurrence_v2(
    content_id
);


CREATE INDEX idx_book_work_candidate_decision_v2

ON book_ingestion.book_work_match_candidate_v2(
    decision
);


CREATE INDEX idx_book_work_candidate_content_v2

ON book_ingestion.book_work_match_candidate_v2(
    content_id
);

"""


# =====================================================
# 12. 후보 테이블 적재
# =====================================================

def insert_results(

    cur,

    occurrences,

    author_groups,

    sources,

    candidates,

):

    cur.execute(DDL)

    print("\n=== 기여자 근거 적재 ===")

    copy_rows(

        cur,

        f"{SCHEMA}.book_author_occurrence_v2",

        (

            "book_edition_id",
            "content_id",
            "isbn13",
            "name_key",
            "author_name",
            "author_role",
            "role_basis",
            "publisher",
            "kdc_code",
            "source",
            "rule_version",
            "evidence",
        ),

        (

            (

                r["book_edition_id"],

                r["content_id"],

                r["isbn13"],

                r["name_key"],

                r["name"],

                r["role"],

                r["role_basis"],

                r["publisher"],

                r["kdc_code"],

                "data4library_book",

                RULE_VERSION,

                Jsonb(r["evidence"]),
            )

            for r in occurrences
        ),
    )

    print("\n=== 일반 저자 후보 적재 ===")

    copy_rows(

        cur,

        f"{SCHEMA}.book_author_name_candidate_v2",

        (

            "author_candidate_id",
            "name_key",
            "display_name",
            "work_count",
            "edition_count",
            "publisher_count",
            "kdc_major_count",
            "kdc_majors",
            "identity_status",
            "identity_risk",
            "next_hop_eligible",
            "source",
            "rule_version",
        ),

        (

            (

                r["author_candidate_id"],

                r["name_key"],

                r["display_name"],

                r["work_count"],

                r["edition_count"],

                r["publisher_count"],

                r["kdc_major_count"],

                r["kdc_majors"],

                r["identity_status"],

                r["identity_risk"],

                False,

                "book",

                RULE_VERSION,
            )

            for r in author_groups
        ),
    )

    print("\n=== KMDb 원작 출처 적재 ===")

    copy_rows(

        cur,

        f"{SCHEMA}.book_original_source_v2",

        (

            "source_group_id",
            "kmdb_id",
            "film_id",
            "existing_work_id",
            "original_title",
            "original_type",
            "book_matching_eligible",
            "author_keys",
            "credit_ids",
            "source_status",
            "rule_version",
            "evidence",
        ),

        (

            (

                r["source_group_id"],

                r["kmdb_id"],

                r["film_id"],

                r["existing_work_id"],

                r["original_title"],

                r["original_type"],

                r["book_matching_eligible"],

                r["author_keys"],

                r["credit_ids"],

                r["source_status"],

                RULE_VERSION,

                Jsonb({

                    "credits":
                        r["credits"],

                    "existing_relations":
                        r["existing_relations"],

                    "canonical_names":
                        r["canonical_names"],

                    "aliases":
                        r["aliases"],
                }),
            )

            for r in sources
        ),
    )

    print("\n=== WORK–도서 매칭 후보 적재 ===")

    copy_rows(

        cur,

        f"{SCHEMA}.book_work_match_candidate_v2",

        (

            "source_group_id",
            "content_id",
            "existing_work_id",
            "title_match_class",
            "proposed_link_role",
            "decision",
            "edition_count",
            "author_match_editions",
            "work_identity_candidates",
            "fact_status",
            "next_hop_eligible",
            "rule_version",
            "evidence",
        ),

        (

            (

                r["source_group_id"],

                r["content_id"],

                r["existing_work_id"],

                r["title_match_class"],

                r["proposed_link_role"],

                r["decision"],

                r["edition_count"],

                r["author_match_editions"],

                r["work_identity_candidates"],

                "proposed",

                False,

                RULE_VERSION,

                Jsonb(r["evidence"]),
            )

            for r in candidates
        ),
    )


# =====================================================
# 13. 정합성 검증
# =====================================================

def validate(cur, expected, before):

    print("\n=== 후보 테이블 정합성 검증 ===")

    for table, count in expected.items():

        actual = scalar(

            cur,

            f"SELECT count(*) "
            f"FROM {SCHEMA}.{table}"
        )

        require(

            actual == count,

            f"행 수 불일치: {table}"
        )

        print(
            f"{table}: {actual:,} | PASS"
        )

    parsed_count = scalar(cur, """
        SELECT

            COALESCE(
                sum(cardinality(credit_ids)),
                0
            )

        FROM book_ingestion.book_original_source_v2
    """)

    require(

        parsed_count == EXPECTED_PARSED_CREDITS,

        "원본 크레디트 수 불일치"
    )

    book_credit_count = scalar(cur, """
        SELECT

            COALESCE(
                sum(cardinality(credit_ids)),
                0
            )

        FROM book_ingestion.book_original_source_v2

        WHERE book_matching_eligible
    """)

    require(

        book_credit_count
        == EXPECTED_BOOK_CREDITS,

        "도서 원작 크레디트 수 불일치"
    )

    print(

        "전체 원본 크레디트:",

        parsed_count,

        "| PASS"
    )

    print(

        "도서 원작 크레디트:",

        book_credit_count,

        "| PASS"
    )

    checks = {

        "원본 크레디트 중복 없음": """
            SELECT count(*)

            FROM (

                SELECT credit_id

                FROM book_ingestion.book_original_source_v2 s

                CROSS JOIN LATERAL
                    unnest(s.credit_ids) AS x(credit_id)

                GROUP BY credit_id

                HAVING count(*) > 1

            ) d
        """,

        "저자 후보 자동 탐색 없음": """
            SELECT count(*)

            FROM book_ingestion.book_author_name_candidate_v2

            WHERE next_hop_eligible

               OR identity_status <> 'CANDIDATE'
        """,

        "WORK 후보 자동 확정 없음": """
            SELECT count(*)

            FROM book_ingestion.book_work_match_candidate_v2

            WHERE next_hop_eligible

               OR fact_status <> 'proposed'
        """,

        "저자 근거 판본 소유 관계": """
            SELECT count(*)

            FROM book_ingestion.book_author_occurrence_v2 a

            JOIN public.book_edition b
                USING (book_edition_id)

            WHERE a.content_id <> b.content_id

               OR a.isbn13
                  IS DISTINCT FROM b.isbn13
        """,

        "WORK 후보 대상 도서 확인": """
            SELECT count(*)

            FROM book_ingestion.book_work_match_candidate_v2 a

            JOIN public.content c
                USING (content_id)

            WHERE c.content_type <> 'book'

               OR c.merge_status <> 'ACTIVE'
        """,

        "후보 WORK 유형 확인": """
            SELECT count(*)

            FROM book_ingestion.book_work_match_candidate_v2 a

            JOIN public.entity e

                ON e.entity_id =
                   a.existing_work_id

            WHERE e.entity_type <> 'WORK'
        """,

        "비도서 원작 유형 매칭 없음": """
            SELECT count(*)

            FROM book_ingestion.book_work_match_candidate_v2 m

            JOIN book_ingestion.book_original_source_v2 s
                USING (source_group_id)

            WHERE NOT s.book_matching_eligible
        """,

        "원작 후보 출처 영화 ID 확인": """
            SELECT count(*)

            FROM book_ingestion.book_original_source_v2 s

            WHERE s.film_id IS NOT NULL

              AND NOT EXISTS (

                  SELECT 1

                  FROM public.content_source_map m

                  WHERE m.content_id = s.film_id

                    AND m.source_name = 'kmdb_movie'

                    AND m.source_id = s.kmdb_id
              )
        """,

        "보류 후보 관계 유형 미할당": """
            SELECT count(*)

            FROM book_ingestion.book_work_match_candidate_v2

            WHERE decision LIKE 'HOLD_%'

              AND proposed_link_role IS NOT NULL
        """,

        "선정 후보 전체 판본 저자 일치": """
            SELECT count(*)

            FROM book_ingestion.book_work_match_candidate_v2

            WHERE proposed_link_role IS NOT NULL

              AND author_match_editions <> edition_count
        """,

        "선정 후보 원작 모호성 없음": """
            SELECT count(*)

            FROM book_ingestion.book_work_match_candidate_v2

            WHERE proposed_link_role IS NOT NULL

              AND work_identity_candidates <> 1
        """,

        "저자 후보에 명시 주 기여자 근거 존재": """
            SELECT count(*)

            FROM book_ingestion.book_author_name_candidate_v2 g

            WHERE NOT EXISTS (

                SELECT 1

                FROM book_ingestion.book_author_occurrence_v2 o

                WHERE o.name_key = g.name_key

                  AND o.role_basis IN (
                      'EXPLICIT',
                      'EXPLICIT_COMPOSITE'
                  )

                  AND o.author_role IN (
                      'author',
                      'original_author',
                      'comic_creator'
                  )
            )
        """,
    }

    for label, sql in checks.items():

        actual = scalar(cur, sql)

        require(

            actual == 0,

            f"{label}: {actual}"
        )

        print(label, "| PASS")

    # -------------------------------------------------
    # 기존 엔터티 및 키워드 테이블 수량 확인
    #
    # 이번 코드는 기존 테이블에 대한
    # UPDATE, DELETE, INSERT를 수행하지 않는다.
    # -------------------------------------------------

    for table, count in before.items():

        actual = scalar(

            cur,

            f"SELECT count(*) FROM {table}"
        )

        require(

            actual == count,

            f"기존 테이블 행 수 변경: {table}"
        )

        print(

            f"기존 {table} 보존:",

            f"{actual:,}",

            "| PASS"
        )

    print("\n전체 정합성 검증: PASS")


# =====================================================
# 14. 주요 결과 출력
# =====================================================

def print_probes(candidates):

    print("\n=== 기존 WORK 전체 매칭 ===")

    for r in candidates:

        if r["existing_work_id"] is None:

            continue

        print(

            r["existing_work_id"],

            "|",

            r["original_title"],

            "|",

            r["book_title"],

            "|",

            r["content_id"],

            "|",

            r["title_match_class"],

            "|",

            r["decision"],

            "|",

            r["proposed_link_role"],
        )

    print("\n=== 신규 WORK 저자 일치 후보 ===")

    for r in candidates:

        if (

            r["source_status"]
            != "NEW_WORK_CANDIDATE"

        ):

            continue

        if not r["author_match_editions"]:

            continue

        print(

            r["original_title"],

            "|",

            r["book_title"],

            "|",

            r["source_author_keys"],

            "|",

            r["film_id"],

            "|",

            r["content_id"],

            "|",

            r["decision"],

            "|",

            r["proposed_link_role"],
        )

    print("\n=== 대표 원작 및 도서 형식 ===")

    probe_titles = {

        "전지적 독자 시점",

        "연의 편지",

        "얼굴",

        "오해",

        "술 권하는 사회",

        "크리스마스 캐럴",

        "안녕 자두야",

        "엄마 까투리",

        "비의도적 연애담",

        "이상한 과자가게 전천당",
    }

    for r in candidates:

        title = clean_wrappers(
            r["original_title"]
        )

        if title not in probe_titles:

            continue

        for e in r["evidence"][
            "edition_checks"
        ]:

            print(

                title,

                "|",

                r["content_id"],

                "|",

                e["isbn13"],

                "|",

                e["volume"],

                "|",

                e["source_format"],

                "->",

                e["book_format"],

                "|",

                e["format_basis"],

                "|",

                e["decision"],

                "| FINAL:",

                r["decision"],
            )


def print_summary(candidates):

    print("\n=== 최종 후보 요약 ===")

    print(

        "전체 WORK–도서 후보:",

        len(candidates)
    )

    print(

        "저자 일치 판본이 있는 후보:",

        sum(

            r["author_match_editions"] > 0

            for r in candidates
        )
    )

    print("\n=== 제목 매칭 경로 ===")

    for key, count in Counter(

        (

            r["title_match_class"],

            r["decision"],
        )

        for r in candidates

    ).most_common():

        print(key, count)

    selected = [

        r for r in candidates

        if r["proposed_link_role"] is not None
    ]

    print("\n=== 관계 유형별 잠정 선정 ===")

    for key, count in Counter(

        r["proposed_link_role"]

        for r in selected

    ).most_common():

        print(key, count)

    print(

        "잠정 선정 관계:",

        len(selected)
    )

    print(

        "기존 WORK 활용 잠정 관계:",

        sum(

            r["existing_work_id"] is not None

            for r in selected
        )
    )

    print(

        "신규 WORK 잠정 관계:",

        sum(

            r["source_status"]
            == "NEW_WORK_CANDIDATE"

            for r in selected
        )
    )

    print(

        "신규 WORK 잠정 출처 그룹:",

        len({

            r["source_group_id"]

            for r in selected

            if r["source_status"]
               == "NEW_WORK_CANDIDATE"
        })
    )

    print(

        "잠정 연결 도서:",

        len({

            r["content_id"]

            for r in selected
        })
    )

    print(

        "원작 모호성 보류:",

        sum(

            r["decision"]
            == "HOLD_AMBIGUOUS_WORK"

            for r in candidates
        )
    )

    print(

        "판본 충돌 보류:",

        sum(

            r["decision"]
            == "HOLD_EDITION_CONFLICT"

            for r in candidates
        )
    )

    print("\n=== 전지적 독자 시점 검증 ===")

    probes = [

        r for r in candidates

        if r["existing_work_id"] == 54968
    ]

    print(

        "전체 매칭:",

        len(probes)
    )

    print(

        Counter(

            r["decision"]

            for r in probes
        )
    )

    print("\n=== 크리스마스 캐럴 검증 ===")

    for r in candidates:

        if r["existing_work_id"] != 54944:

            continue

        print(

            r["content_id"],

            "|",

            r["book_title"],

            "|",

            r["decision"]
        )

    print("\n=== 연의 편지 검증 ===")

    for r in candidates:

        if r["existing_work_id"] != 54846:

            continue

        print(

            r["content_id"],

            "|",

            r["book_title"],

            "|",

            r["decision"]
        )


# =====================================================
# 15. 전체 실행
# =====================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(

        "--commit",

        action="store_true",
    )

    args = parser.parse_args()

    print(

        "실행 모드:",

        "COMMIT" if args.commit else "DRY_RUN"
    )

    print(

        "Rule Version:",

        RULE_VERSION
    )

    conn = psycopg.connect(

        DB_URL,

        row_factory=dict_row,
    )

    try:

        with conn.cursor() as cur:

            cur.execute("""
                SET TRANSACTION
                    ISOLATION LEVEL REPEATABLE READ
            """)

            cur.execute("""
                SELECT pg_advisory_xact_lock(
                    hashtext('book-entity-candidate-v2')
                )
            """)

            # -----------------------------------------
            # 기존 결과 덮어쓰기 방지
            # -----------------------------------------

            new_tables = (

                "book_author_occurrence_v2",

                "book_author_name_candidate_v2",

                "book_original_source_v2",

                "book_work_match_candidate_v2",
            )

            for table in new_tables:

                cur.execute(

                    "SELECT to_regclass(%s) AS relation",

                    (f"{SCHEMA}.{table}",)
                )

                exists = (

                    cur.fetchone()["relation"]
                    is not None
                )

                require(

                    not exists,

                    f"기존 결과 테이블 존재: "
                    f"{SCHEMA}.{table}"
                )

            # -----------------------------------------
            # 기존 엔터티 및 키워드 상태 보존 검사
            # -----------------------------------------

            before = {}

            protected_tables = (

                "public.entity",

                "public.entity_alias",

                "public.entity_relation",

                "public.content_entity",

                "public.content_entity_evidence",

                "dictionary_v2.term",

                "dictionary_v2.concept",

                "dictionary_v2.term_concept",

                "dictionary_v2.content_concept_v1",

                "dictionary_v2.concept_relation_v3",

                "dictionary_v2.book_content_concept_v3",

                "dictionary_v2.book_concept_relation_v1",
            )

            for table in protected_tables:

                before[table] = scalar(

                    cur,

                    f"SELECT count(*) FROM {table}"
                )

            # -----------------------------------------
            # 도서 로드
            # -----------------------------------------

            rows, books, publishers = load_books(
                cur
            )

            # -----------------------------------------
            # 기여자 보완 및 일반 저자 후보 구축
            # -----------------------------------------

            occurrences, by_edition = (

                build_author_occurrences(rows)
            )

            author_groups = build_author_groups(

                occurrences
            )

            # -----------------------------------------
            # KMDb 원작 크레디트 로드
            # -----------------------------------------

            sources = load_original_sources(
                cur
            )

            # -----------------------------------------
            # 기존·신규 WORK 매칭 후보 구축
            # -----------------------------------------

            candidates = build_work_candidates(

                sources,

                books,

                publishers,

                by_edition,
            )

            print_probes(candidates)

            print_summary(candidates)

            # -----------------------------------------
            # 후보 테이블 생성 및 COPY
            # -----------------------------------------

            insert_results(

                cur,

                occurrences,

                author_groups,

                sources,

                candidates,
            )

            # -----------------------------------------
            # 최종 정합성 검증
            # -----------------------------------------

            validate(

                cur,

                {

                    "book_author_occurrence_v2":
                        len(occurrences),

                    "book_author_name_candidate_v2":
                        len(author_groups),

                    "book_original_source_v2":
                        len(sources),

                    "book_work_match_candidate_v2":
                        len(candidates),
                },

                before,
            )

        if args.commit:

            conn.commit()

            print(
                "\n=== STEP 09_5 COMMIT 완료 ==="
            )

            print("PostgreSQL 변경: YES")

        else:

            conn.rollback()

            print(
                "\n=== STEP 09_5 DRY RUN 완료 ==="
            )

            print("ROLLBACK 완료")

            print("PostgreSQL 변경: NO")

    except BaseException:

        conn.rollback()

        print(
            "\n전체 트랜잭션 ROLLBACK"
        )

        raise

    finally:

        conn.close()


if __name__ == "__main__":

    main()