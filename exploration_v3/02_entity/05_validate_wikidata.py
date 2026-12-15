
import argparse
import csv
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict, Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STAGING = ROOT / "staging" / "entity"

SOURCE = STAGING / "04_wikidata_candidates_sample300.csv"
OUTPUT = STAGING / "05_wikidata_metadata_sample300.csv"
REPORT = STAGING / "05_wikidata_metadata_report_sample300.json"
CACHE = STAGING / "05_wikidata_cache.jsonl"

PROPERTIES = ("P31", "P279", "P361", "P527")
BATCH_SIZE = 50
CACHE_VERSION = "metadata_v2"

API_URL = "https://www.wikidata.org/w/api.php"
USER_AGENT = "ContentExplorationCapstone/0.1 (academic research)"

LANGUAGES = ("ko", "en")

# Wikidata의 비개념 관리 항목
EXCLUDED_TYPES = {
    "Q4167836",  # Wikimedia category
    "Q4167410",  # Wikimedia disambiguation page
    "Q13406463", # Wikimedia list article
}

COLUMNS = [
    "term",
    "qid",
    "status",
    "reason",
    "matched_languages",
    "search_evidence_count",
    "best_search_rank",
    "exact_label_match",
    "exact_alias_match",
    "label_ko",
    "label_en",
    "description_ko",
    "description_en",
    "aliases_ko",
    "aliases_en",
    "instance_of",
    "search_evidence",
]


def normalize(text):
    """비교할 때만 NFKC/대소문자/공백 정규화."""
    import unicodedata

    text = unicodedata.normalize("NFKC", str(text or ""))
    return re.sub(r"\s+", "", text.casefold().strip())


def load_candidates():
    grouped = defaultdict(list)

    with SOURCE.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)

        for row in reader:
            term = row.get("term", "")
            qid = row.get("qid", "")

            if not term or not re.fullmatch(r"Q[1-9]\d*", qid):
                continue

            grouped[(term, qid)].append(row)

    return grouped


def load_cache():
    cache = {}

    if not CACHE.exists():
        return cache

    with CACHE.open("r", encoding="utf-8") as f:
        for line_number, line in enumerate(f, start=1):
            if not line.strip():
                continue

            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    f"캐시 {line_number}행 손상: {exc}"
                ) from exc

            if record.get("status") == "success":
                cache[record["qid"]] = record["entity"]

    return cache


def append_cache(qid, entity):
    record = {
        "qid": qid,
        "status": "success",
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "entity": entity,
    }

    with CACHE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
        f.flush()



def request_entities(qids):
    params = {
        "action": "wbgetentities",
        "ids": "|".join(qids),
        "props": (
            "info|labels|aliases|descriptions|"
            "claims|sitelinks"
        ),
        "languages": "ko|en",
        "sitefilter": "kowiki|enwiki",
        "redirects": "yes",
        "format": "json",
        "maxlag": 5,
    }

    url = API_URL + "?" + urllib.parse.urlencode(params)

    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT},
    )

    for attempt in range(5):
        try:
            with urllib.request.urlopen(
                request, timeout=60
            ) as response:
                data = json.load(response)

            if "error" in data:
                raise RuntimeError(str(data["error"]))

            return data.get("entities", {})

        except urllib.error.HTTPError as exc:
            if exc.code == 429 or 500 <= exc.code < 600:
                retry_after = exc.headers.get("Retry-After")
                try:
                    wait = (
                        float(retry_after)
                        if retry_after
                        else 5 * (2 ** attempt)
                    )
                except ValueError:
                    wait = 5 * (2 ** attempt)

                if attempt == 4:
                    raise

                time.sleep(max(wait, 1))
                continue

            raise

        except (urllib.error.URLError, TimeoutError):
            if attempt == 4:
                raise
            time.sleep(2 ** attempt)

    raise RuntimeError("배치 조회 재시도 초과")



def extract_metadata(entity):
    labels = entity.get("labels", {})
    descriptions = entity.get("descriptions", {})
    aliases = entity.get("aliases", {})

    def label_value(language):
        return labels.get(language, {}).get("value", "")

    def description_value(language):
        return descriptions.get(language, {}).get("value", "")

    def alias_values(language):
        return [
            item.get("value", "")
            for item in aliases.get(language, [])
            if item.get("value")
        ]

    instance_of = []

    for claim in entity.get("claims", {}).get("P31", []):
        mainsnak = claim.get("mainsnak", {})
        value = mainsnak.get("datavalue", {}).get("value", {})

        if isinstance(value, dict):
            type_id = value.get("id")
            if type_id:
                instance_of.append(type_id)

    return {
        "label_ko": label_value("ko"),
        "label_en": label_value("en"),
        "description_ko": description_value("ko"),
        "description_en": description_value("en"),
        "aliases_ko": alias_values("ko"),
        "aliases_en": alias_values("en"),
        "instance_of": sorted(set(instance_of)),
    }


def classify(term, metadata, evidence):
    if metadata["instance_of"] and (
        set(metadata["instance_of"]) & EXCLUDED_TYPES
    ):
        return "REJECT", "excluded_wikimedia_type"

    if not metadata["label_ko"] and not metadata["label_en"]:
        return "REVIEW", "missing_labels"

    term_key = normalize(term)

    labels = [
        metadata["label_ko"],
        metadata["label_en"],
    ]
    aliases = (
        metadata["aliases_ko"] +
        metadata["aliases_en"]
    )

    exact_label = any(
        normalize(value) == term_key
        for value in labels if value
    )
    exact_alias = any(
        normalize(value) == term_key
        for value in aliases if value
    )

    # 04번 검색에서 발견된 별칭 언어도 보존하되
    # 정확 일치 여부는 05번의 실제 메타데이터 기준.
    if exact_label:
        return "STRONG", "exact_label"

    if exact_alias:
        return "STRONG", "exact_alias"

    return "REVIEW", "no_exact_label_or_alias"


def build_row(term, qid, evidence, entity):
    metadata = extract_metadata(entity)
    status, reason = classify(term, metadata, evidence)

    term_key = normalize(term)

    exact_label = any(
        normalize(v) == term_key
        for v in (
            metadata["label_ko"],
            metadata["label_en"],
        ) if v
    )

    exact_alias = any(
        normalize(v) == term_key
        for v in (
            metadata["aliases_ko"] +
            metadata["aliases_en"]
        ) if v
    )

    ranks = []
    for item in evidence:
        try:
            ranks.append(int(item["search_rank"]))
        except (ValueError, TypeError, KeyError):
            pass

    languages = sorted({
        item.get("search_language", "")
        for item in evidence
        if item.get("search_language")
    })

    return {
        "term": term,
        "qid": qid,
        "status": status,
        "reason": reason,
        "matched_languages": "|".join(languages),
        "search_evidence_count": len(evidence),
        "best_search_rank": min(ranks) if ranks else "",
        "exact_label_match": int(exact_label),
        "exact_alias_match": int(exact_alias),
        "label_ko": metadata["label_ko"],
        "label_en": metadata["label_en"],
        "description_ko": metadata["description_ko"],
        "description_en": metadata["description_en"],
        "aliases_ko": json.dumps(
            metadata["aliases_ko"], ensure_ascii=False
        ),
        "aliases_en": json.dumps(
            metadata["aliases_en"], ensure_ascii=False
        ),
        "instance_of": json.dumps(metadata["instance_of"]),
        "search_evidence": json.dumps(
            evidence, ensure_ascii=False
        ),
    }


def save_outputs(grouped, cache, failed):
    rows = []

    for (term, qid), evidence in grouped.items():
        if qid not in cache:
            continue

        entity = cache[qid]

        if entity.get("missing"):
            continue

        rows.append(build_row(term, qid, evidence, entity))

    rows.sort(key=lambda r: (r["term"], r["qid"]))

    with OUTPUT.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    counts = Counter(row["status"] for row in rows)
    all_qids = {qid for _, qid in grouped}

    report = {
        "candidate_pairs": len(grouped),
        "unique_qids": len(all_qids),
        "cached_qids": len(all_qids & cache.keys()),
        "validated_pairs": len(rows),
        "strong_pairs": counts["STRONG"],
        "review_pairs": counts["REVIEW"],
        "rejected_pairs": counts["REJECT"],
        "pending_qids": len(all_qids - cache.keys()),
        "failed_requests": failed,
    }

    with REPORT.open("w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--delay", type=float, default=2.0
    )
    args = parser.parse_args()

    if args.delay < 0:
        parser.error("--delay는 0 이상이어야 합니다.")

    STAGING.mkdir(parents=True, exist_ok=True)

    grouped = load_candidates()
    qids = sorted({qid for _, qid in grouped})
    cache = load_cache()
    failed = []

    print(f"후보 쌍: {len(grouped):,}")
    print(f"고유 QID: {len(qids):,}")
    print(f"기존 캐시: {len(cache):,}")


    last_request_at = None

    try:
        pending = [qid for qid in qids if qid not in cache]

        batches = [
            pending[i:i + BATCH_SIZE]
            for i in range(0, len(pending), BATCH_SIZE)
        ]

        print(f"추가 수집 대상: {len(pending):,}개")
        print(f"배치 수: {len(batches):,}개")

        for index, batch in enumerate(batches, start=1):
            if last_request_at is not None:
                wait = max(
                    0,
                    args.delay -
                    (time.monotonic() - last_request_at)
                )
                if wait > 0:
                    time.sleep(wait)

            last_request_at = time.monotonic()

            try:
                entities = request_entities(batch)

                for qid in batch:
                    entity = entities.get(qid)

                    if not entity or entity.get("missing"):
                        failed.append({
                            "qid": qid,
                            "error": "missing_entity",
                        })
                        continue

                    append_cache(qid, entity)
                    cache[qid] = entity

                print(
                    f"[{index}/{len(batches)}] "
                    f"{len(batch)}개 QID 배치 처리"
                )

            except Exception as exc:
                print(f"[ERROR] 배치 {index}: {exc}")

                for qid in batch:
                    failed.append({
                        "qid": qid,
                        "error": str(exc),
                    })



    except KeyboardInterrupt:
        print("\n[중단] 캐시 저장 완료분은 유지됩니다.")

    finally:
        report = save_outputs(grouped, cache, failed)

        print("\n=== 05 Wikidata 검증 결과 ===")
        print(f"후보 쌍: {report['candidate_pairs']:,}")
        print(f"고유 QID: {report['unique_qids']:,}")
        print(f"검증 완료 쌍: {report['validated_pairs']:,}")
        print(f"STRONG: {report['strong_pairs']:,}")
        print(f"REVIEW: {report['review_pairs']:,}")
        print(f"REJECT: {report['rejected_pairs']:,}")
        print(f"미수집 QID: {report['pending_qids']:,}")
        print(f"요청 실패: {len(failed):,}")


if __name__ == "__main__":
    main()
