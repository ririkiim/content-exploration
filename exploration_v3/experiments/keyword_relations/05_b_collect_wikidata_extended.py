#!/usr/bin/env python3

"""기존 키워드 및 LLM 앵커 Wikidata 확장 검색."""

import csv
import json
import shutil
import hashlib
import runpy
import unicodedata

from pathlib import Path
from collections import Counter, defaultdict


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]

SOURCE_SCRIPT = (
    HERE / "05_collect_wikidata_full.py"
)

SOURCE_OUT = (
    HERE / "results/wikidata_full"
)

OUT = (
    HERE / "results/wikidata_extended_v1"
)

ANCHOR_FILE = (
    ROOT
    / "data/wikidata_v2/processed"
    / "mapping_candidates_v1"
    / "anchor_qid_candidates.jsonl"
)

# 기존 수집 코드 로드.
# __main__으로 실행하지 않으므로
# 이 단계에서는 API를 호출하지 않음.

module = runpy.run_path(str(SOURCE_SCRIPT))

main = module["main"]
config = main.__globals__

original_load_terms = config["load_terms"]

key = config["key"]

preferred_language = config[
    "preferred_language"
]


def normalized(value):

    return key(
        unicodedata.normalize("NFC", value)
    ).casefold()


def read_jsonl(path):

    with path.open(encoding="utf-8") as f:

        return [
            json.loads(line)
            for line in f
            if line.strip()
        ]


def sha256(path):

    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


# ==================================================
# 1. 기존 키워드 및 앵커 검색 대상 구성
# ==================================================

def build_targets():

    terms = original_load_terms()

    anchors = read_jsonl(ANCHOR_FILE)

    dictionary_keys = {
        (
            key(r["term"]),
            r["language"],
        )
        for r in terms
    }

    normalized_keys = {
        (
            normalized(r["term"]),
            r["language"],
        )
        for r in terms
    }

    groups = defaultdict(list)

    for r in anchors:

        surface = key(r["surface"])

        if not surface:
            continue

        language = preferred_language(
            surface
        )

        groups[
            (surface, language)
        ].append(r)

    extra = []
    skipped = Counter()

    for (surface, language), rows in sorted(
        groups.items()
    ):

        lookup = (surface, language)

        if lookup in dictionary_keys:

            skipped["EXISTING_TERM"] += 1
            continue

        if (
            normalized(surface), language
        ) in normalized_keys:

            skipped["NORMALIZED_DUPLICATE"] += 1
            continue

        qids = {
            c["qid"]
            for r in rows
            for c in r["candidates"]
            if c.get("exact_name_match")
        }

        if qids:

            skipped["EXISTING_QID_CANDIDATE"] += 1
            continue

        topic_ids = sorted({
            r["topic_id"]
            for r in rows
        })

        digest = hashlib.sha256(
            (
                language + ":" + surface
            ).encode("utf-8")
        ).hexdigest()[:24]

        extra.append({

            "term_id": "ANCHOR_" + digest,

            "term": surface,
            "language": language,

            # 앵커의 작품 DF는 아직 계산하지 않음.
            # 토픽 빈도를 작품 DF로 위장하지 않음.

            "content_df": 0,

            "topic_count": len(topic_ids),

            "anchor_count": len(rows),

            "topic_ids": topic_ids,

            "anchor_source_ids": sorted({
                r["source_id"]
                for r in rows
            }),

            "source_type": "ANCHOR",

        })

    # 자주 사용되는 앵커 우선

    extra.sort(
        key=lambda r: (
            -r["topic_count"],
            -r["anchor_count"],
            r["term"],
        )
    )

    high_priority = [
        r for r in extra
        if r["topic_count"] >= 2
    ]

    low_priority = [
        r for r in extra
        if r["topic_count"] == 1
    ]

    terms = [
        {
            **r,
            "source_type": "DICTIONARY",
        }
        for r in terms
    ]

    targets = (
        high_priority
        + terms
        + low_priority
    )

    lookup_keys = {
        (
            key(r["term"]),
            r["language"],
        )
        for r in targets
    }

    assert len(lookup_keys) == len(targets)

    assert len({
        r["term_id"]
        for r in targets
    }) == len(targets)

    print("=== 확장 검색 대상 ===")

    print("기존 키워드:", len(terms))
    print("전체 앵커:", len(anchors))
    print("고유 앵커:", len(groups))

    print("추가 앵커:", len(extra))

    print(
        "우선 검색 앵커:",
        len(high_priority)
    )

    print(
        "후순위 앵커:",
        len(low_priority)
    )

    print("제외 사유:", dict(skipped))

    print("전체 대상:", len(targets))

    return targets


# ==================================================
# 2. 기존 캐시 복사 및 확장 실행 준비
# ==================================================

def prepare():

    OUT.mkdir(
        parents=True,
        exist_ok=True,
    )

    source_cache = (
        SOURCE_OUT / "search_cache.jsonl"
    )

    target_cache = (
        OUT / "search_cache.jsonl"
    )

    if not source_cache.is_file():

        raise FileNotFoundError(
            source_cache
        )

    # 최초 실행 시에만 복사.
    # 이후에는 확장 수집 캐시를 그대로 사용.

    if not target_cache.exists():

        temp = OUT / "search_cache.jsonl.tmp"

        shutil.copy2(
            source_cache,
            temp,
        )

        temp.replace(target_cache)

        print("기존 검색 캐시 복사 완료")

    else:

        print("기존 확장 검색 캐시 재사용")

    targets = build_targets()

    plan = {

        "version": "wikidata_extended_v1",

        "source_script_sha256":
            sha256(SOURCE_SCRIPT),

        "anchor_input_sha256":
            sha256(ANCHOR_FILE),

        "target_count": len(targets),

        "dictionary_count": sum(
            r["source_type"] == "DICTIONARY"
            for r in targets
        ),

        "anchor_count": sum(
            r["source_type"] == "ANCHOR"
            for r in targets
        ),

        "target_sha256": hashlib.sha256(
            json.dumps(
                targets,
                ensure_ascii=False,
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest(),

    }

    plan_path = OUT / "collection_plan.json"

    if plan_path.exists():

        previous = json.loads(
            plan_path.read_text()
        )

        if previous != plan:

            raise RuntimeError(
                "기존 수집 계획과 현재 입력이 다릅니다. "
                "수집 버전을 확인하세요."
            )

    else:

        plan_path.write_text(
            json.dumps(
                plan,
                ensure_ascii=False,
                indent=2,
            ) + "\n"
        )

    target_path = OUT / "collection_targets.jsonl"

    target_path.write_text(
        "".join(
            json.dumps(
                r,
                ensure_ascii=False
            ) + "\n"
            for r in targets
        )
    )

    print("\n수집 계획:", plan_path)
    print("검색 대상:", target_path)

    return targets


# ==================================================
# 3. 기존 수집 로직 재사용
# ==================================================

if __name__ == "__main__":

    targets = prepare()

    config.update({

        "OUT": OUT,

        "CACHE_FILE":
            OUT / "search_cache.jsonl",

        "ERROR_FILE":
            OUT / "search_errors.jsonl",

        "CANDIDATES_FILE":
            OUT / "search_candidates.csv",

        "STATUS_FILE":
            OUT / "search_status.csv",

        "REPORT_FILE":
            OUT / "search_report.json",

        "load_terms":
            lambda: targets,

    })

    print("\n=== 확장 Wikidata 검색 시작 ===")

    main()