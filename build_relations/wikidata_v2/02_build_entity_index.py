
import csv
import json
import re
import hashlib
import tempfile
import unicodedata

from pathlib import Path
from collections import Counter, defaultdict


ROOT = Path(__file__).resolve().parents[2]

SOURCE = (
    ROOT
    / "exploration_v3/experiments/keyword_relations"
    / "results/wikidata_full/search_candidates.csv"
)

NEW_CACHE = (
    ROOT / "data/wikidata_v2/raw/entity_cache.jsonl"
)

LEGACY_CACHE = (
    ROOT / "exploration_v3/staging/entity"
    / "05_wikidata_cache.jsonl"
)

OUT = ROOT / "data/wikidata_v2/processed/entity_index_v1"

QID_PATTERN = re.compile(r"Q[1-9]\d*")

LANGUAGES = ("ko", "en")

RELATION_PROPERTIES = (
    "P31",
    "P279",
    "P361",
    "P527",
    "P1269",
    "P921",
    "P144",
)

PROPERTIES = (*RELATION_PROPERTIES, "P18")


# ==================================================
# 1. 공통 함수
# ==================================================

def valid_qid(value):
    return (
        isinstance(value, str)
        and QID_PATTERN.fullmatch(value) is not None
    )


def normalize_name(value):

    # 보수적인 문자열 정규화만 적용.
    # 공백 전체 제거, 특수문자 제거,
    # 번역, 어간 추출 등은 하지 않음.

    value = unicodedata.normalize("NFC", value)

    return " ".join(value.split()).casefold()


def sha256_file(path):
    h = hashlib.sha256()

    with path.open("rb") as f:
        for chunk in iter(
            lambda: f.read(1024 * 1024), b""
        ):
            h.update(chunk)

    return h.hexdigest()


def write_json(path, data):
    path.write_text(
        json.dumps(
            data,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        ) + "\n",
        encoding="utf-8",
    )


def write_jsonl(path, rows):
    count = 0

    with path.open("w", encoding="utf-8") as f:

        for row in rows:
            f.write(
                json.dumps(
                    row,
                    ensure_ascii=False,
                    allow_nan=False,
                ) + "\n"
            )
            count += 1

    return count


# ==================================================
# 2. 검색 대상 QID
# ==================================================

def load_targets():

    with SOURCE.open(
        encoding="utf-8-sig",
        newline="",
    ) as f:

        targets = {
            row["qid"]
            for row in csv.DictReader(f)
            if valid_qid(row["qid"])
        }

    if not targets:
        raise RuntimeError("검색 대상 QID 없음")

    return targets


# ==================================================
# 3. 필요한 Wikidata 정보만 추출
# ==================================================

def compact_entity(
    row,
    source_kind,
    path,
    line_no,
    skipped,
):

    requested = row["qid"]

    entity = row.get("entity") or {}

    canonical = entity.get("id")

    if (
        row.get("status") != "success"
        or not valid_qid(canonical)
        or "missing" in entity
        or not isinstance(
            entity.get("claims"), dict
        )
    ):
        raise RuntimeError(
            f"유효하지 않은 개체: {requested}"
        )

    if row.get("resolved_qid") not in (
        None, canonical
    ):
        raise RuntimeError(
            f"resolved_qid 불일치: {requested}"
        )

    labels = {}
    descriptions = {}
    aliases = {}
    sitelinks = {}

    for lang in LANGUAGES:

        label = (
            entity.get("labels", {})
            .get(lang, {})
            .get("value")
        )

        description = (
            entity.get("descriptions", {})
            .get(lang, {})
            .get("value")
        )

        if label:
            labels[lang] = label

        if description:
            descriptions[lang] = description

        aliases[lang] = sorted({
            a["value"]
            for a in entity.get(
                "aliases", {}
            ).get(lang, [])
            if a.get("value")
        })

        site = entity.get(
            "sitelinks", {}
        ).get(f"{lang}wiki")

        if site and site.get("title"):
            sitelinks[f"{lang}wiki"] = site["title"]

    claims = []

    for prop in PROPERTIES:

        for statement in entity["claims"].get(
            prop, []
        ):

            rank = statement.get("rank")

            if rank not in ("normal", "preferred"):

                skipped[
                    f"{prop}:{rank}"
                ] += 1

                continue

            snak = statement.get("mainsnak", {})

            if snak.get("snaktype") != "value":

                skipped[
                    f"{prop}:NON_VALUE"
                ] += 1

                continue

            value = snak.get(
                "datavalue", {}
            ).get("value")

            if prop == "P18":

                if (
                    not isinstance(value, str)
                    or not value.strip()
                ):
                    skipped[
                        f"{prop}:INVALID_VALUE"
                    ] += 1
                    continue

                target = None
                image = value

            else:

                target = (
                    value.get("id")
                    if isinstance(value, dict)
                    else None
                )

                if not valid_qid(target):

                    skipped[
                        f"{prop}:INVALID_QID"
                    ] += 1

                    continue

                image = None

            claims.append({
                "property": prop,
                "raw_target_qid": target,
                "image_filename": image,
                "statement_id": statement.get("id"),
                "rank": rank,

                # 상세 qualifier/reference는 원본 보존.
                "has_qualifiers": bool(
                    statement.get("qualifiers")
                ),

                "reference_count": len(
                    statement.get("references", [])
                ),
            })

    profile = {
        "qid": canonical,
        "labels": labels,
        "descriptions": descriptions,
        "aliases": aliases,
        "sitelinks": sitelinks,

        "p31": sorted({
            c["raw_target_qid"]
            for c in claims
            if c["property"] == "P31"
        }),

        "images": sorted({
            c["image_filename"]
            for c in claims
            if c["property"] == "P18"
        }),

        "lastrevid": (
            entity.get("lastrevid")
            or row.get("lastrevid")
        ),

        "source_kind": source_kind,
        "source_requested_qid": requested,
        "source_file": str(path.relative_to(ROOT)),
        "source_line": line_no,
        "saved_at": row.get("saved_at"),
    }

    return profile, claims


# ==================================================
# 4. 신규 및 레거시 캐시 통합
# ==================================================

def load_entities(targets):

    profiles = {}

    entity_claims = {}

    request_map = {}

    selected_priority = {}

    source_counts = Counter()

    skipped = Counter()

    canonical_collisions = 0

    source_hashes = {}

    for path, source_kind in (
        (NEW_CACHE, "CURRENT"),
        (LEGACY_CACHE, "LEGACY"),
    ):

        print("\n읽는 중:", path.name)

        digest = hashlib.sha256()
        seen = set()

        before = path.stat()

        # 한 줄씩 처리하여 640MB 원본을
        # 통째로 메모리에 올리지 않음.

        with path.open("rb") as f:

            for line_no, raw in enumerate(f, 1):

                digest.update(raw)

                if not raw.strip():
                    continue

                row = json.loads(raw)

                requested = row.get("qid")

                if requested not in targets:
                    continue

                if requested in seen:
                    raise RuntimeError(
                        f"캐시 중복 요청: {requested}"
                    )

                seen.add(requested)

                # 신규 캐시가 이미 확보한 요청은 우선함.
                if requested in request_map:
                    continue

                profile, claims = compact_entity(
                    row,
                    source_kind,
                    path,
                    line_no,
                    skipped,
                )

                canonical = profile["qid"]

                request_map[requested] = {
                    "requested_qid": requested,
                    "canonical_qid": canonical,
                    "source_kind": source_kind,

                    "is_redirect": (
                        requested != canonical
                    ),
                }

                source_counts[source_kind] += 1

                # 동일 canonical QID의 레코드가
                # 여러 개면 우선순위에 따라 하나 선택.
                priority = (
                    int(source_kind == "CURRENT"),

                    int(
                        profile["lastrevid"] or 0
                    ),

                    int(requested == canonical),

                    profile["saved_at"] or "",

                    -line_no,
                )

                if canonical in profiles:

                    canonical_collisions += 1

                    if (
                        priority
                        <= selected_priority[canonical]
                    ):
                        continue

                profiles[canonical] = profile

                entity_claims[canonical] = claims

                selected_priority[canonical] = priority

        after = path.stat()

        if (
            before.st_size != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns
        ):
            raise RuntimeError(
                f"처리 도중 원본 파일 변경: {path}"
            )

        source_hashes[
            str(path.relative_to(ROOT))
        ] = digest.hexdigest()

        print(
            "처리 완료:",
            source_kind,
            source_counts[source_kind],
        )

    missing = targets - set(request_map)

    if missing:
        raise RuntimeError(
            f"유효 상세 정보 누락: {len(missing)}개 "
            f"{sorted(missing)[:10]}"
        )

    # 이미 canonical로 선택한 ID가 다른 QID로
    # 다시 redirect되는 충돌이 있으면 중단.

    for canonical in profiles:

        mapping = request_map.get(canonical)

        if (
            mapping
            and mapping["canonical_qid"] != canonical
        ):
            raise RuntimeError(
                f"canonical redirect 충돌: {canonical}"
            )

    print("\n[PASS] 전체 검색 대상 QID 유효성")
    print("요청 QID:", len(request_map))
    print("Canonical QID:", len(profiles))
    print("중복 canonical 레코드:", canonical_collisions)

    return (
        profiles,
        entity_claims,
        request_map,
        source_counts,
        skipped,
        source_hashes,
        canonical_collisions,
    )


# ==================================================
# 5. 명칭 역색인
# ==================================================

def build_name_index(profiles):

    index = defaultdict(list)

    evidence_count = Counter()

    for qid, entity in sorted(profiles.items()):

        for lang in LANGUAGES:

            names = []

            if lang in entity["labels"]:

                names.append((
                    "LABEL",
                    entity["labels"][lang],
                ))

            names.extend(
                ("ALIAS", name)
                for name in entity["aliases"][lang]
            )

            for kind, surface in names:

                key = normalize_name(surface)

                if not key:
                    continue

                index[key].append({
                    "qid": qid,
                    "language": lang,
                    "kind": kind,
                    "surface": surface,
                })

                evidence_count[
                    f"{kind}_{lang}"
                ] += 1

    ambiguous = 0

    for key, hits in index.items():

        distinct_qids = {
            h["qid"] for h in hits
        }

        if len(distinct_qids) > 1:
            ambiguous += 1

        hits.sort(
            key=lambda h: (
                h["qid"],
                h["language"],
                h["kind"],
                h["surface"],
            )
        )

    return index, evidence_count, ambiguous


# ==================================================
# 6. 관계 인덱스
# ==================================================

def build_relation_index(
    profiles,
    entity_claims,
    request_map,
):

    relations = []

    stats = defaultdict(Counter)

    for qid, claims in sorted(
        entity_claims.items()
    ):

        for claim in claims:

            prop = claim["property"]

            if prop == "P18":
                continue

            raw_target = claim["raw_target_qid"]

            mapping = request_map.get(raw_target)

            target = (
                mapping["canonical_qid"]
                if mapping
                else raw_target
            )

            available = target in profiles

            relations.append({
                "from_qid": qid,
                "property": prop,
                "to_qid": target,
                "raw_target_qid": raw_target,

                "target_profile_available": available,

                "statement_id": claim["statement_id"],
                "rank": claim["rank"],

                "has_qualifiers": (
                    claim["has_qualifiers"]
                ),

                "reference_count": (
                    claim["reference_count"]
                ),

                "source_file": (
                    profiles[qid]["source_file"]
                ),

                "source_line": (
                    profiles[qid]["source_line"]
                ),

                "source_lastrevid": (
                    profiles[qid]["lastrevid"]
                ),

                "status": "SOURCE_STATEMENT_ONLY",
            })

            stats[prop]["statements"] += 1

            if available:

                stats[prop][
                    "target_available"
                ] += 1

            else:

                stats[prop][
                    "target_unavailable"
                ] += 1

            if qid == target:

                stats[prop]["self_loop"] += 1

    return relations, stats


# ==================================================
# 7. Main
# ==================================================

def main():

    if OUT.exists():
        raise FileExistsError(
            f"기존 인덱스 보존: {OUT}"
        )

    source_hash = sha256_file(SOURCE)

    targets = load_targets()

    print("검색 대상 QID:", len(targets))

    (
        profiles,
        entity_claims,
        request_map,
        source_counts,
        skipped,
        source_hashes,
        collisions,
    ) = load_entities(targets)

    if sha256_file(SOURCE) != source_hash:

        raise RuntimeError(
            "검색 대상 CSV 변경 감지"
        )

    source_hashes[
        str(SOURCE.relative_to(ROOT))
    ] = source_hash

    index, evidence_counts, ambiguous = (
        build_name_index(profiles)
    )

    relations, relation_stats = (
        build_relation_index(
            profiles,
            entity_claims,
            request_map,
        )
    )

    OUT.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    temp = Path(tempfile.mkdtemp(
        prefix=".entity_index_v1_",
        dir=OUT.parent,
    ))

    # 개체 사전

    profile_count = write_jsonl(
        temp / "entity_profiles.jsonl",
        (
            profiles[qid]
            for qid in sorted(profiles)
        ),
    )

    # 검색 요청 ID → canonical QID

    mapping_count = write_jsonl(
        temp / "qid_request_map.jsonl",
        (
            request_map[qid]
            for qid in sorted(request_map)
        ),
    )

    # 명칭 → QID 역색인

    name_count = write_jsonl(
        temp / "name_index.jsonl",
        (
            {
                "normalized_name": key,

                "qid_count": len({
                    h["qid"]
                    for h in index[key]
                }),

                "matches": index[key],
            }
            for key in sorted(index)
        ),
    )

    relation_count = write_jsonl(
        temp / "relation_statements.jsonl",
        relations,
    )

    # 최종 검증

    if profile_count != len(profiles):

        raise RuntimeError("개체 수 불일치")

    if mapping_count != len(targets):

        raise RuntimeError("요청 매핑 수 불일치")

    for mapping in request_map.values():

        if mapping["canonical_qid"] not in profiles:

            raise RuntimeError(
                "canonical 개체 누락"
            )

    files = [
        "entity_profiles.jsonl",
        "qid_request_map.jsonl",
        "name_index.jsonl",
        "relation_statements.jsonl",
    ]

    summary = {
        "index_version": "wikidata_entity_index_v1",

        "requested_qid_count": len(targets),

        "canonical_qid_count": len(profiles),

        "request_source_counts": dict(
            source_counts
        ),

        "profile_source_counts": dict(Counter(
            p["source_kind"]
            for p in profiles.values()
        )),

        "canonical_collisions": collisions,

        "redirect_count": sum(
            m["is_redirect"]
            for m in request_map.values()
        ),

        "missing_revision_count": sum(
            not p["lastrevid"]
            for p in profiles.values()
        ),

        "name_index_key_count": name_count,

        "name_evidence_counts": dict(
            evidence_counts
        ),

        "ambiguous_name_count": ambiguous,

        "unique_qid_name_count": (
            name_count - ambiguous
        ),

        "entities_with_p31": sum(
            bool(p["p31"])
            for p in profiles.values()
        ),

        "entities_with_images": sum(
            bool(p["images"])
            for p in profiles.values()
        ),

        "relation_statement_count": relation_count,

        "relation_property_stats": {
            prop: dict(counts)
            for prop, counts
            in sorted(relation_stats.items())
        },

        "skipped_statement_counts_before_dedup": dict(
            skipped
        ),

        "normalization": (
            "NFC_WHITESPACE_CASEFOLD"
        ),

        "input_sha256": source_hashes,

        "output_sha256": {
            name: sha256_file(temp / name)
            for name in files
        },

        "concept_mapping_completed": False,

        "relation_validation_completed": False,

        "db_changed": False,

        "external_api_called": False,
    }

    write_json(
        temp / "summary.json",
        summary,
    )

    temp.rename(OUT)

    print("\n=== Wikidata 경량 사전 구축 완료 ===")

    print(json.dumps(
        summary,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n저장 위치:", OUT)

    print("DB 변경 없음")
    print("외부 API 호출 없음")


if __name__ == "__main__":
    main()
