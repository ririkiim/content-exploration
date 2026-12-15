import json
import statistics
from pathlib import Path
from collections import Counter


# ============================================================
# 01. 실험 설정
# ============================================================

OLD_ROOT = Path("data/enrichment/pilot_v321/results")
NEW_ROOT = Path("data/enrichment/pilot_v321_wiki/results")
OUT_ROOT = Path("data/enrichment/pilot_v321_final")

CONFIG_HASH = (
    "6f3807b156a7301af9c0e321d80a9a4021a3de7edd229f1ac50b0006258a38da"
)

CONTENTS = {
    42286: "D.P.",
    42590: "우리들의 블루스",
    42687: "악의 마음을 읽는 자들",
    42811: "눈꽃",
    44465: "미생",
    44575: "시그널",
    44654: "도깨비",
    44830: "나의 아저씨",
    53102: "변호인",
    53255: "암살",
    75481: "졸음",
    76520: "스마일리 데이",
    77504: "살인의 추억",
    78059: "추격자",
    78732: "명량",
    79246: "1987",
    79301: "기생충",
    80245: "서울의 봄",
    80485: "둘, 다시 하나",
    82212: "햄스터 이야기",
}

WIKI_UPDATED = {
    42590,
    42687,
    44654,
    44830,
    53255,
    44465,
    78059,
    80245,
}


# ============================================================
# 02. 실행 결과 로드
# ============================================================

def read_json(path):
    return json.loads(
        path.read_text(encoding="utf-8")
    )


def load_run(root, cid):

    paths = list(
        (root / CONFIG_HASH / str(cid)).glob(
            "*/*/result.json"
        )
    )

    successful = []

    for path in paths:

        result = read_json(path)

        if result.get("status") != "SUCCESS":
            continue

        if result.get("config_hash") != CONFIG_HASH:
            continue

        if result.get("content_id") != cid:
            continue

        successful.append((path, result))

    if not successful:
        raise RuntimeError(
            f"SUCCESS 결과 없음: {cid} / {root}"
        )

    path, result = max(
        successful,
        key=lambda x: (
            x[1].get("completed_at") or "",
            str(x[0]),
        ),
    )

    input_path = path.parent / "input.json"

    if not input_path.exists():
        raise FileNotFoundError(input_path)

    input_data = read_json(input_path)

    if input_data["input_hash"] != result["input_hash"]:
        raise ValueError(
            f"입력 해시 불일치: {cid}"
        )

    if input_data["content_id"] != cid:
        raise ValueError(
            f"입력 작품 ID 불일치: {cid}"
        )

    return path, result, input_data


# ============================================================
# 03. 검증된 결과 집계
# ============================================================

def summarize_content(cid, title):

    updated = cid in WIKI_UPDATED

    root = NEW_ROOT if updated else OLD_ROOT

    path, result, input_data = load_run(root, cid)

    validation = result["validation"]

    topics = validation["topics"]
    settings = validation["historical_settings"]

    passed = [
        t for t in topics
        if t.get("validation_status") == "PASSED"
    ]

    passed_settings = [
        s for s in settings
        if s.get("validation_status") == "PASSED"
    ]

    usage = result["token_usage"]

    flags = Counter()

    for topic in topics:

        for flag in topic.get("review_flags", []):
            key = (
                flag if isinstance(flag, str)
                else json.dumps(
                    flag,
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )

            flags[key] += 1

    raw_topics = validation["parsed_response"]["topics"]

    raw_wiki_topics = sum(
        any(
            e["evidence_source"].startswith("wikipedia:")
            for e in t["evidence_records"]
        )
        for t in raw_topics
    )

    raw_evidence = sum(
        len(t["evidence_records"])
        for t in raw_topics
    )

    raw_wiki_evidence = sum(
        e["evidence_source"].startswith("wikipedia:")
        for t in raw_topics
        for e in t["evidence_records"]
    )

    wiki_paragraphs = (
        input_data["input_payload"]["wiki_paragraphs"]
    )

    source_kinds = Counter(
        p.get("source_kind", "UNKNOWN")
        for p in wiki_paragraphs
    )

    cached = (
        usage.get("prompt_tokens_details") or {}
    ).get("cached_tokens", 0) or 0

    reasoning = (
        usage.get("completion_tokens_details") or {}
    ).get("reasoning_tokens", 0) or 0

    return {
        "content_id": cid,
        "title": title,
        "result_origin": (
            "WIKI_UPDATED" if updated else "BASELINE"
        ),
        "result_path": str(path),
        "run_id": result["run_id"],
        "config_hash": result["config_hash"],
        "input_hash": result["input_hash"],
        "response_model": result.get("response_model"),

        "description_chars": input_data["description_chars"],
        "wiki_chars": input_data["wiki_chars"],
        "toc_chars": input_data["toc_chars"],
        "wiki_paragraph_count": len(wiki_paragraphs),
        "wiki_source_kinds": dict(source_kinds),

        "raw_topic_count": len(raw_topics),
        "topic_count": len(topics),
        "passed_topic_count": len(passed),
        "topic_status_counts": dict(
            Counter(
                t.get("validation_status")
                for t in topics
            )
        ),

        "raw_evidence_count": raw_evidence,
        "raw_wiki_topic_count": raw_wiki_topics,
        "raw_wiki_evidence_count": raw_wiki_evidence,

        "flagged_topic_count": sum(
            bool(t.get("review_flags"))
            for t in topics
        ),
        "review_flags": dict(flags),

        "setting_count": len(settings),
        "passed_setting_count": len(passed_settings),

        "input_tokens": usage["prompt_tokens"],
        "output_tokens": usage["completion_tokens"],
        "total_tokens": usage["total_tokens"],
        "cached_tokens": cached,
        "uncached_input_tokens": (
            usage["prompt_tokens"] - cached
        ),
        "reasoning_tokens": reasoning,
        "elapsed_seconds": result["elapsed_seconds"],

        "topics": topics,
        "historical_settings": settings,
    }


# ============================================================
# 04. 전체 통계
# ============================================================

def aggregate(rows):

    sum_fields = [
        "description_chars",
        "wiki_chars",
        "toc_chars",
        "raw_topic_count",
        "topic_count",
        "passed_topic_count",
        "raw_evidence_count",
        "raw_wiki_topic_count",
        "raw_wiki_evidence_count",
        "flagged_topic_count",
        "setting_count",
        "passed_setting_count",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "cached_tokens",
        "uncached_input_tokens",
        "reasoning_tokens",
        "elapsed_seconds",
    ]

    totals = {
        field: sum(r[field] for r in rows)
        for field in sum_fields
    }

    flags = Counter()
    statuses = Counter()

    for row in rows:
        flags.update(row["review_flags"])
        statuses.update(row["topic_status_counts"])

    counts = [
        r["passed_topic_count"]
        for r in rows
    ]

    n = len(rows)

    return {
        "content_count": n,
        "wiki_content_count": sum(
            r["wiki_chars"] > 0
            for r in rows
        ),
        "wiki_used_content_count": sum(
            r["raw_wiki_topic_count"] > 0
            for r in rows
        ),
        "wiki_updated_count": sum(
            r["result_origin"] == "WIKI_UPDATED"
            for r in rows
        ),

        **totals,

        "avg_passed_topics": statistics.mean(counts),
        "median_passed_topics": statistics.median(counts),
        "min_passed_topics": min(counts),
        "max_passed_topics": max(counts),
        "topic_count_distribution": dict(
            sorted(Counter(counts).items())
        ),
        "zero_topic_contents": sum(
            count == 0 for count in counts
        ),

        "topic_status_counts": dict(statuses),
        "review_flags": dict(flags),

        "flagged_topic_ratio": (
            totals["flagged_topic_count"]
            / max(totals["topic_count"], 1)
        ),
        "prompt_cache_ratio": (
            totals["cached_tokens"]
            / max(totals["input_tokens"], 1)
        ),
        "avg_total_tokens": (
            totals["total_tokens"] / n
        ),
        "avg_elapsed_seconds": (
            totals["elapsed_seconds"] / n
        ),
    }


# ============================================================
# 05. 결과 저장 및 출력
# ============================================================

def main():

    rows = []

    for cid, title in CONTENTS.items():

        row = summarize_content(cid, title)
        rows.append(row)

        print(
            f"{cid} | {title} | "
            f"{row['result_origin']} | "
            f"토픽 {row['passed_topic_count']}"
            f"/{row['topic_count']} | "
            f"위키 {row['wiki_chars']}자 | "
            f"시대 {row['passed_setting_count']} | "
            f"플래그 {row['flagged_topic_count']}"
        )

    summary = aggregate(rows)

    groups = {}

    for name, subset in [
        (
            "WITH_WIKI",
            [r for r in rows if r["wiki_chars"] > 0],
        ),
        (
            "WITHOUT_WIKI",
            [r for r in rows if r["wiki_chars"] == 0],
        ),
        (
            "WIKI_UPDATED",
            [
                r for r in rows
                if r["result_origin"] == "WIKI_UPDATED"
            ],
        ),
    ]:
        if subset:
            groups[name] = aggregate(subset)

    report = {
        "evaluation_version": "final-pilot-v321",
        "config_hash": CONFIG_HASH,
        "semantic_quality_evaluated": False,
        "selection_policy": (
            "8 wiki-updated runs replace baseline; "
            "12 baseline runs retained"
        ),
        "summary": summary,
        "groups": groups,
        "contents": rows,
    }

    OUT_ROOT.mkdir(parents=True, exist_ok=True)

    out_path = OUT_ROOT / "final_pilot_report.json"

    out_path.write_text(
        json.dumps(
            report,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    print("\n=== 최종 20편 집계 ===")
    print(
        json.dumps(
            summary,
            ensure_ascii=False,
            indent=2,
        )
    )

    print("\n=== Wikipedia 유무별 비교 ===")

    for name, group in groups.items():

        print(f"\n[{name}]")

        for key in [
            "content_count",
            "passed_topic_count",
            "avg_passed_topics",
            "avg_total_tokens",
            "avg_elapsed_seconds",
            "prompt_cache_ratio",
        ]:
            print(f"{key}: {group[key]}")

    print("\n=== 시대정보 ===")

    for row in rows:

        for setting in row["historical_settings"]:
            print(
                row["title"],
                "|",
                setting.get("original_label"),
                "|",
                setting.get("role"),
                "|",
                setting.get("validation_status"),
            )

    print("\n=== Wiki 활용이 없는 보완 작품 ===")

    for row in rows:

        if (
            row["result_origin"] == "WIKI_UPDATED"
            and row["raw_wiki_topic_count"] == 0
        ):
            print(
                row["title"],
                "| 위키 문자:", row["wiki_chars"],
                "| 문단:", row["wiki_paragraph_count"],
                "| 유형:", row["wiki_source_kinds"],
            )

    print("\n저장:", out_path)
    print("DB 변경 없음 / LLM 호출 없음")


if __name__ == "__main__":
    main()