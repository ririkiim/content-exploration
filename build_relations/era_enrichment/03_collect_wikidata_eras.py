"""H03. Wikidata 시대 QID 및 상세 속성 수집.

- 기존 QID 후보 재사용
- 대표 시대 및 추가 후보 검색
- wbgetentities 배치 수집
- MAXLAG 및 요청 제한 대응
- 성공 결과 캐시 저장 및 재개 지원
- DB 변경 없음
- QID 자동 승인 없음
"""

import csv
import json
import os
import re
import time
import hashlib
import urllib.request
import urllib.parse
import urllib.error

from pathlib import Path
from datetime import datetime, timezone
from collections import defaultdict

from dotenv import load_dotenv


# ==========================================
# 01. 설정
# ==========================================

ROOT = Path(__file__).resolve().parents[2]

load_dotenv(ROOT / ".env")

OUT = ROOT / "data/enrichment/era_enrichment"

SEARCH_PLAN = OUT / "02_v2_era_search_plan.csv"

GROUPED_QIDS = (
    OUT / "02_v2_grouped_qid_candidates.csv"
)

H01_QIDS = OUT / "01_era_qid_candidates.csv"

SEARCH_CACHE = OUT / "wikidata_search_cache"
ENTITY_CACHE = OUT / "wikidata_entity_cache"

SEARCH_CACHE.mkdir(parents=True, exist_ok=True)
ENTITY_CACHE.mkdir(parents=True, exist_ok=True)

API = "https://www.wikidata.org/w/api.php"

CONTACT = os.getenv("WIKIMEDIA_CONTACT")

if not CONTACT:
    raise RuntimeError("WIKIMEDIA_CONTACT 없음")

USER_AGENT = (
    f"ContentExplorationCapstone/0.3 ({CONTACT})"
)

MAXLAG = 5
DELAY = 5
BATCH_SIZE = 50
MAX_ATTEMPTS = 5

PROPERTIES = [
    "P31",   # 유형
    "P279",  # 상위 유형
    "P580",  # 시작 시점
    "P582",  # 종료 시점
    "P571",  # 성립 시점
    "P576",  # 소멸 시점
    "P585",  # 발생 시점
    "P361",  # 상위 실체
    "P17",   # 국가
    "P276",  # 장소
    "P131",  # 행정 구역
]


# ==========================================
# 02. 추가 검토 시대
# ==========================================

# 검색 및 검토 대상일 뿐 자동 매핑하지 않음

EXTRA_GROUPS = {

    "ANCIENT_KOREA": (
        "ancient Korea", "PERIOD",
        ["ancient korea"]
    ),

    "ANCIENT_CHINA": (
        "고대 중국", "PERIOD",
        ["고대중국"]
    ),

    "STONE_AGE": (
        "Stone Age", "PERIOD",
        ["석기시대"]
    ),

    "PREHISTORY": (
        "Prehistory", "PERIOD",
        ["원시시대"]
    ),

    "JAPANESE_OCCUPATION_CHINA": (
        "Japanese occupation of China",
        "PERIOD",
        ["japanese occupation of china"]
    ),

    "KANTO_MASSACRE": (
        "간토대학살", "EVENT",
        ["간토대지진조선인학살사건"]
    ),
}


# ==========================================
# 03. 공통 함수
# ==========================================

def now():
    return datetime.now(
        timezone.utc
    ).isoformat()


def normalize(value):
    return " ".join(
        str(value or "").casefold().split()
    )


def is_qid(value):
    return bool(
        re.fullmatch(
            r"Q[1-9]\d*",
            str(value or ""),
        )
    )


def read_csv(path):

    with path.open(
        encoding="utf-8-sig",
        newline="",
    ) as f:

        return list(csv.DictReader(f))


def write_json(path, data):

    temp = path.with_suffix(".json.tmp")

    temp.write_text(
        json.dumps(
            data,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    temp.replace(path)


def read_json(path):

    return json.loads(
        path.read_text(encoding="utf-8")
    )


def save_csv(path, rows, fields):

    temp = path.with_suffix(".csv.tmp")

    with temp.open(
        "w",
        encoding="utf-8-sig",
        newline="",
    ) as f:

        writer = csv.DictWriter(
            f,
            fieldnames=fields,
        )

        writer.writeheader()
        writer.writerows(rows)

    temp.replace(path)


# ==========================================
# 04. Wikidata API
# ==========================================

class CollectionPaused(Exception):
    pass


def retry_wait(headers, fallback):

    try:

        value = float(
            headers.get("Retry-After", "")
        )

        return max(value, fallback)

    except (TypeError, ValueError):

        return fallback


def api_request(params):

    params = {
        **params,
        "format": "json",
        "maxlag": MAXLAG,
    }

    url = API + "?" + urllib.parse.urlencode(
        params
    )

    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
    )

    for attempt in range(MAX_ATTEMPTS):

        try:

            with urllib.request.urlopen(
                request,
                timeout=45,
            ) as response:

                data = json.load(response)

            if "error" in data:

                error = data["error"]
                code = error.get("code")

                if code == "maxlag":

                    wait = max(
                        10, DELAY * 2 ** attempt
                    )

                    print(
                        f"[MAXLAG] {wait}초",
                        flush=True,
                    )

                elif code == (
                    "cirrussearch-too-busy-error"
                ):

                    raise CollectionPaused(
                        "Wikidata 검색 서버 과부하"
                    )

                else:

                    raise RuntimeError(error)

            else:

                time.sleep(DELAY)
                return data

        except urllib.error.HTTPError as exc:

            if exc.code == 429:

                raise CollectionPaused(
                    "HTTP 429 요청 제한. "
                    f"Retry-After: "
                    f"{exc.headers.get('Retry-After')}"
                ) from exc

            if not 500 <= exc.code < 600:
                raise

            wait = retry_wait(
                exc.headers,
                max(15, DELAY * 2 ** attempt),
            )

            print(
                f"[HTTP {exc.code}] {wait}초",
                flush=True,
            )

        except (
            urllib.error.URLError,
            TimeoutError,
        ) as exc:

            wait = max(
                10, DELAY * 2 ** attempt
            )

            print(
                f"[NETWORK] {exc} / {wait}초",
                flush=True,
            )

        if attempt + 1 < MAX_ATTEMPTS:
            time.sleep(wait)

    raise CollectionPaused("최대 재시도 초과")


# ==========================================
# 05. 시대 검색 계획 로드
# ==========================================

def load_groups():

    groups = {}

    for row in read_csv(SEARCH_PLAN):

        code = row["era_code"]

        groups[code] = {
            "era_code": code,
            "era_kind": row["era_kind"],
            "search_query": row["search_query"],
            "expected_aliases": [
                x.strip()
                for x in row["expected_aliases"].split("|")
            ],
            "group_source": "H02",
        }

    for code, (query, kind, aliases) in (
        EXTRA_GROUPS.items()
    ):

        if code in groups:
            raise ValueError(f"중복 시대: {code}")

        groups[code] = {
            "era_code": code,
            "era_kind": kind,
            "search_query": query,
            "expected_aliases": [
                query, *aliases
            ],
            "group_source": "EXTRA_REVIEW",
        }

    return groups


# ==========================================
# 06. 기존 QID 후보 로드
# ==========================================

def load_existing_qids(groups):

    candidates = defaultdict(
        lambda: defaultdict(set)
    )

    for row in read_csv(GROUPED_QIDS):

        code = row["era_code"]
        qid = row["qid"]

        if code in groups and is_qid(qid):

            candidates[code][qid].add(
                "H02_EXISTING_CACHE"
            )

    # 추가 검토 대상의 H01 캐시도 재사용

    extra_index = {}

    for code, (_, _, aliases) in (
        EXTRA_GROUPS.items()
    ):

        for alias in aliases:

            extra_index[
                normalize(alias)
            ] = code

    for row in read_csv(H01_QIDS):

        label = normalize(
            row["concept_label"]
        )

        code = extra_index.get(label)
        qid = row["qid"]

        if code and is_qid(qid):

            candidates[code][qid].add(
                "H01_EXISTING_CACHE"
            )

    return candidates


# ==========================================
# 07. 대표 시대 검색
# ==========================================

def search_wikidata(query, language):

    cache_key = hashlib.sha256(
        json.dumps(
            [query, language, 10],
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()

    path = SEARCH_CACHE / (
        f"{cache_key}.json"
    )

    if path.exists():

        record = read_json(path)

        return record["results"], True

    data = api_request({
        "action": "wbsearchentities",
        "search": query,
        "language": language,
        "uselang": language,
        "type": "item",
        "limit": 10,
    })

    results = data.get("search")

    if not isinstance(results, list):

        raise ValueError(
            f"검색 응답 오류: {query}"
        )

    write_json(path, {
        "query": query,
        "language": language,
        "collected_at": now(),
        "results": results,
    })

    return results, False


def collect_search_results(
    groups,
    candidates,
):

    for i, (code, group) in enumerate(
        groups.items(), 1
    ):

        query = group["search_query"]

        language = (
            "ko"
            if re.search(r"[가-힣]", query)
            else "en"
        )

        results, cached = search_wikidata(
            query,
            language,
        )

        for result in results:

            qid = result.get("id")

            if is_qid(qid):

                candidates[code][qid].add(
                    "REPRESENTATIVE_SEARCH"
                )

        print(
            f"[SEARCH {i}/{len(groups)}] "
            f"{query} | "
            f"신규 검색 결과 {len(results)} | "
            f"전체 후보 {len(candidates[code])} | "
            f"{'CACHE' if cached else 'API'}",
            flush=True,
        )


# ==========================================
# 08. QID 상세정보 배치 수집
# ==========================================

def collect_entities(qids):

    pending = sorted({
        qid for qid in qids
        if is_qid(qid)
        and not (
            ENTITY_CACHE / f"{qid}.json"
        ).exists()
    })

    print(
        f"전체 요청 대상: {len(qids)} / "
        f"미수집: {len(pending)}",
        flush=True,
    )

    for offset in range(
        0, len(pending), BATCH_SIZE
    ):

        batch = pending[
            offset:offset + BATCH_SIZE
        ]

        data = api_request({
            "action": "wbgetentities",
            "ids": "|".join(batch),
            "props": (
                "labels|descriptions|aliases|claims"
            ),
            "languages": "ko|en",
        })

        entities = data.get("entities")

        if not isinstance(entities, dict):

            raise ValueError(
                "entities 응답 없음"
            )

        for qid in batch:

            entity = entities.get(qid)

            if entity is None:

                # 응답 누락을 성공으로 저장하지 않음

                print(
                    f"[UNRESOLVED] {qid}",
                    flush=True,
                )

                continue

            write_json(
                ENTITY_CACHE / f"{qid}.json",
                {
                    "requested_qid": qid,
                    "collected_at": now(),
                    "entity": entity,
                },
            )

        print(
            f"[ENTITY] "
            f"{min(offset + BATCH_SIZE, len(pending))}"
            f"/{len(pending)}",
            flush=True,
        )


def load_entity(qid):

    path = ENTITY_CACHE / f"{qid}.json"

    if not path.exists():
        return None

    return read_json(path)["entity"]


# ==========================================
# 09. Wikidata statement 처리
# ==========================================

def get_statements(entity, pid):

    if not entity:
        return []

    return [
        row
        for row in entity.get(
            "claims", {}
        ).get(pid, [])
        if row.get("rank") != "deprecated"
    ]


def get_value(statement):

    snak = statement.get("mainsnak", {})

    if snak.get("snaktype") != "value":
        return None

    return snak.get(
        "datavalue", {}
    ).get("value")


def item_values(entity, pid):

    values = set()

    for statement in get_statements(
        entity, pid
    ):

        value = get_value(statement)

        if isinstance(value, dict):

            qid = value.get("id")

            if is_qid(qid):
                values.add(qid)

    return sorted(values)


def language_values(entity, field):

    if not entity:
        return []

    values = []

    for value in entity.get(
        field, {}
    ).values():

        if isinstance(value, list):

            values.extend(
                item["value"]
                for item in value
                if "value" in item
            )

        elif isinstance(value, dict):

            if "value" in value:

                values.append(
                    value["value"]
                )

    return sorted(set(values))


def time_values(entity, pid):

    result = []

    for statement in get_statements(
        entity, pid
    ):

        value = get_value(statement)

        if not isinstance(value, dict):
            continue

        if "time" not in value:
            continue

        result.append({
            "statement_id": statement.get("id"),
            "rank": statement.get("rank"),
            "time": value["time"],
            "precision": value.get("precision"),
            "calendar_model": value.get(
                "calendarmodel"
            ),
            "before": value.get("before"),
            "after": value.get("after"),
            "references": statement.get(
                "references", []
            ),
            "qualifiers": statement.get(
                "qualifiers", {}
            ),
        })

    return result


# ==========================================
# 10. 후보 검토표 생성
# ==========================================

def build_review_rows(
    groups,
    candidates,
):

    rows = []

    for code, group in groups.items():

        expected = {
            normalize(value)
            for value in group["expected_aliases"]
        }

        for qid, sources in sorted(
            candidates[code].items()
        ):

            entity = load_entity(qid)

            if entity is None:

                entity_status = "NOT_COLLECTED"

            elif "missing" in entity:

                entity_status = "MISSING"

            else:

                entity_status = "COLLECTED"

            labels = language_values(
                entity, "labels"
            )

            aliases = language_values(
                entity, "aliases"
            )

            descriptions = language_values(
                entity, "descriptions"
            )

            matched_names = sorted({
                value
                for value in labels + aliases
                if normalize(value) in expected
            })

            p31 = item_values(
                entity, "P31"
            )

            p31_names = []

            for type_qid in p31:

                type_entity = load_entity(
                    type_qid
                )

                names = language_values(
                    type_entity, "labels"
                )

                p31_names.append(
                    f"{type_qid}:"
                    f"{' / '.join(names)}"
                )

            times = {
                pid: time_values(
                    entity, pid
                )
                for pid in [
                    "P580", "P582",
                    "P571", "P576",
                    "P585",
                ]
            }

            rows.append({
                "era_code": code,
                "era_kind": group["era_kind"],
                "search_query": group[
                    "search_query"
                ],
                "group_source": group[
                    "group_source"
                ],
                "qid": qid,
                "entity_status": entity_status,
                "labels": " | ".join(labels),
                "descriptions": " | ".join(
                    descriptions
                ),
                "matched_names": " | ".join(
                    matched_names
                ),
                "label_validation": (
                    "EXACT_NAME_MATCH"
                    if matched_names
                    else "NO_EXACT_MATCH"
                ),
                "p31": " | ".join(p31),
                "p31_labels": " | ".join(
                    p31_names
                ),
                "p279": " | ".join(
                    item_values(entity, "P279")
                ),
                "p361": " | ".join(
                    item_values(entity, "P361")
                ),
                "p17": " | ".join(
                    item_values(entity, "P17")
                ),
                "p276": " | ".join(
                    item_values(entity, "P276")
                ),
                "p131": " | ".join(
                    item_values(entity, "P131")
                ),
                **{
                    pid: json.dumps(
                        [
                            {
                                "time": t["time"],
                                "rank": t["rank"],
                                "precision": t[
                                    "precision"
                                ],
                            }
                            for t in values
                        ],
                        ensure_ascii=False,
                    )
                    for pid, values in times.items()
                },
                "has_time_information": any(
                    times.values()
                ),
                "candidate_sources": " | ".join(
                    sorted(sources)
                ),
                "wikidata_url": (
                    f"https://www.wikidata.org/wiki/{qid}"
                ),
                "type_validation": "NOT_CHECKED",
                "review_status": "PENDING",
            })

    return rows


# ==========================================
# 11. 실행
# ==========================================

def main():

    groups = load_groups()

    candidates = load_existing_qids(groups)

    initial_qids = {
        qid
        for group in candidates.values()
        for qid in group
    }

    print(
        f"대표 시대: {len(groups)}"
    )

    print(
        f"기존 QID: {len(initial_qids)}"
    )

    try:

        # A. 대표 검색어 검색

        collect_search_results(
            groups,
            candidates,
        )

        all_qids = {
            qid
            for group in candidates.values()
            for qid in group
        }

        # B. 역사 개념 상세정보

        print("\n=== QID 상세정보 수집 ===")

        collect_entities(all_qids)

        # C. P31 유형 상세정보

        type_qids = set()

        for qid in all_qids:

            entity = load_entity(qid)

            type_qids.update(
                item_values(entity, "P31")
            )

        print("\n=== P31 유형 정보 수집 ===")

        collect_entities(type_qids)

    except CollectionPaused as exc:

        print(f"\n[PAUSED] {exc}")

        print(
            "성공한 검색 및 상세정보는 저장됨."
        )

        print(
            "동일한 명령어로 재실행 가능."
        )

        return

    except KeyboardInterrupt:

        print("\n[중단] 성공 캐시 보존")

        return

    # D. 검토 결과 저장

    rows = build_review_rows(
        groups,
        candidates,
    )

    if not rows:
        raise ValueError("QID 검토 후보 없음")

    save_csv(
        OUT / "03_era_qid_review.csv",
        rows,
        list(rows[0]),
    )

    group_summary = []

    for code, group in groups.items():

        members = [
            row for row in rows
            if row["era_code"] == code
        ]

        group_summary.append({
            "era_code": code,
            "search_query": group[
                "search_query"
            ],
            "group_source": group[
                "group_source"
            ],
            "qid_candidates": len(members),
            "exact_name_matches": sum(
                r["label_validation"]
                == "EXACT_NAME_MATCH"
                for r in members
            ),
            "with_time_information": sum(
                r["has_time_information"]
                for r in members
            ),
            "not_collected": sum(
                r["entity_status"]
                == "NOT_COLLECTED"
                for r in members
            ),
            "selected_qid": "",
            "review_status": "PENDING",
        })

    save_csv(
        OUT / "03_era_group_summary.csv",
        group_summary,
        list(group_summary[0]),
    )

    report = {
        "completed_at": now(),
        "representative_groups": len(groups),
        "initial_unique_qids": len(
            initial_qids
        ),
        "final_unique_qids": len(all_qids),
        "new_unique_qids": len(
            all_qids - initial_qids
        ),
        "p31_type_qids": len(type_qids),
        "candidate_rows": len(rows),
        "collected_candidate_rows": sum(
            r["entity_status"] == "COLLECTED"
            for r in rows
        ),
        "exact_name_match_rows": sum(
            r["label_validation"]
            == "EXACT_NAME_MATCH"
            for r in rows
        ),
        "candidate_rows_with_time": sum(
            r["has_time_information"]
            for r in rows
        ),
        "groups_without_exact_match": [
            r["era_code"]
            for r in group_summary
            if r["exact_name_matches"] == 0
        ],
        "groups_without_time": [
            r["era_code"]
            for r in group_summary
            if r["with_time_information"] == 0
        ],
        "approved_qids": 0,
    }

    write_json(
        OUT / "03_collection_report.json",
        report,
    )

    print("\n=== Wikidata 시대정보 수집 결과 ===")

    print(json.dumps(
        report,
        ensure_ascii=False,
        indent=2,
    ))

    print("\nDB 변경 없음")


if __name__ == "__main__":
    main()