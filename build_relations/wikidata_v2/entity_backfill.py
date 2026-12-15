
import re
import json
import unicodedata

from pathlib import Path
from psycopg.types.json import Jsonb


ROOT = Path(__file__).resolve().parents[2]

CACHE = ROOT / "data/wikidata_v2/raw/entity_cache.jsonl"


def normalize(value):
    return " ".join(
        unicodedata.normalize(
            "NFKC", str(value or "")
        ).casefold().split()
    )


def get_text(entity, field, lang):
    value = entity.get(field, {}).get(lang)

    if isinstance(value, dict):
        return value.get("value")

    return value


def find_entities(obj, wanted):
    """캐시 내부에서 실제 Wikidata 엔티티 객체 탐색."""

    if isinstance(obj, dict):

        if (
            obj.get("id") in wanted
            and isinstance(obj.get("labels"), dict)
            and isinstance(obj.get("claims"), dict)
        ):
            yield obj
            return

        for key, value in obj.items():

            if key in {
                "claims", "labels", "descriptions",
                "aliases", "sitelinks"
            }:
                continue

            if isinstance(value, (dict, list)):
                yield from find_entities(value, wanted)

    elif isinstance(obj, list):

        for value in obj:
            yield from find_entities(value, wanted)


def extract_p31(entity):
    claims = entity.get("claims", {})
    statements = claims.get("P31")

    if not isinstance(statements, list):
        return [], False

    qids = set()

    for statement in statements:

        if statement.get("rank") == "deprecated":
            continue

        value = (
            statement.get("mainsnak", {})
            .get("datavalue", {})
            .get("value", {})
        )

        if not isinstance(value, dict):
            continue

        qid = value.get("id")

        if not qid and isinstance(
            value.get("numeric-id"), int
        ):
            qid = f"Q{value['numeric-id']}"

        if qid and re.fullmatch(r"Q[1-9][0-9]*", qid):
            qids.add(qid)

    return sorted(qids), True


def restore_missing_entities(conn, missing, mappings):
    missing = set(missing)

    if not missing:
        print("누락 Wikidata 엔티티 없음")
        return

    if not CACHE.is_file():
        raise RuntimeError(f"원본 캐시 없음: {CACHE}")

    print("\n=== Wikidata 누락 엔티티 복구 ===")
    print("복구 대상:", len(missing))

    # 후보 생성 당시의 표기와 원본 캐시를 비교한다.
    expected_labels = {}

    for row in mappings:
        qid = row["qid"]

        if qid not in missing:
            continue

        labels = {
            lang: normalize(value)
            for lang, value in row["labels"].items()
            if value
        }

        if (
            qid in expected_labels
            and expected_labels[qid] != labels
        ):
            raise RuntimeError(f"후보 표기 충돌: {qid}")

        expected_labels[qid] = labels

    # 전체 캐시를 메모리에 올리지 않고
    # 한 줄씩 읽으며 필요한 QID만 찾는다.
    pattern = re.compile(
        r'"(?:' + "|".join(
            re.escape(qid) for qid in sorted(missing)
        ) + r')"'
    )

    found = {}
    source_lines = {}

    with CACHE.open(encoding="utf-8") as f:

        for line_no, line in enumerate(f, 1):

            if not pattern.search(line):
                continue

            obj = json.loads(line)

            for entity in find_entities(obj, missing):

                qid = entity["id"]

                matches = all(
                    normalize(
                        get_text(entity, "labels", lang)
                    ) == expected

                    for lang, expected
                    in expected_labels[qid].items()
                )

                if not matches:
                    continue

                # 동일 QID가 반복되면
                # 후보 표기가 일치하는 마지막 기록 사용
                found[qid] = entity
                source_lines[qid] = line_no

    unresolved = missing - set(found)

    if unresolved:
        raise RuntimeError(
            "캐시에서 복구하지 못한 QID: "
            + ", ".join(sorted(unresolved))
        )

    values = []

    for qid in sorted(missing):

        entity = found[qid]

        p31, p31_fetched = extract_p31(entity)

        is_disambiguation = (
            "Q4167410" in p31
            if p31 else None
        )

        values.append((
            qid,
            get_text(entity, "labels", "ko"),
            get_text(entity, "labels", "en"),
            get_text(entity, "descriptions", "ko"),
            get_text(entity, "descriptions", "en"),
            p31,
            p31_fetched,
            is_disambiguation,
            Jsonb(entity),
        ))

        print(
            qid,
            "|", get_text(entity, "labels", "ko"),
            "| P31:", len(p31),
            "| cache line:", source_lines[qid]
        )

    with conn.cursor() as cur:

        cur.executemany("""
            INSERT INTO dictionary_v2.wikidata_entity (
                qid,
                label_ko,
                label_en,
                description_ko,
                description_en,
                instance_of_qids,
                p31_fetched,
                is_disambiguation,
                raw_entity_json
            )
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """, values)

    actual = conn.execute("""
        SELECT COUNT(*) AS n

        FROM dictionary_v2.wikidata_entity

        WHERE qid = ANY(%s)
    """, (sorted(missing),)).fetchone()["n"]

    if actual != len(missing):
        raise RuntimeError("누락 엔티티 복구 검증 실패")

    print("복구 엔티티:", actual)
    print("Wikidata 엔티티 복구: PASS")
