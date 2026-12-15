
import argparse
import csv
import hashlib
import json
import random
import re
from collections import Counter, defaultdict
from pathlib import Path


VERSION = "07_2a_v2_hard_controls"

# 검증된 Wikidata 항목. 의미상 관련 가능성이 있으나 정답 라벨은 아님.
# 추가 항목은 --hard-controls-json 파일로 제공할 수 있다.
BUILTIN_HARD_CONTROLS = {
    "부자": [
        {"qid": "Q7565", "label_ko": "아버지", "label_en": "father",
         "description_en": "male parent", "candidate_route": "PERSON",
         "rationale": "父子와 아버지의 직접 대응/관련 대응 구분"},
        {"qid": "Q8436", "label_ko": "가족", "label_en": "family",
         "description_en": "group of people affiliated by consanguinity, affinity, or co-residence",
         "candidate_route": "TOPIC",
         "rationale": "父子와 가족의 부분/상위 개념 관계 검토"},
    ],
}


# 다의어 검증에 중요한 키워드
PRIORITY_TERMS = [
    "부자",
    "절",
    "파리",
    "art",
    "buddhism",
    "박찬욱",
]

CANDIDATE_FIELDS = [
    "qid",
    "label_ko",
    "label_en",
    "description_ko",
    "description_en",
    "match_source",
    "match_method",
    "candidate_route",
    "entity_types",
    "type_status",
    "P31",
    "P279",
    "flags",
    "review_reasons",
]

SELECTED_FIELDS = [
    "term",
    "candidate_count",
    "content_df",
    "selected_content_count",
    "sample_status",
    "context_status",
    "selection_reason",
]


def clean(value):
    return str(value or "").strip()


def read_csv(path, required):
    with path.open(
        "r",
        encoding="utf-8-sig",
        newline="",
    ) as f:
        reader = csv.DictReader(f)

        missing = set(required) - set(
            reader.fieldnames or []
        )

        if missing:
            raise ValueError(
                f"{path}: 누락 컬럼 {sorted(missing)}"
            )

        return list(reader)


def write_csv(path, rows, fields):
    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    with path.open(
        "w",
        encoding="utf-8-sig",
        newline="",
    ) as f:
        writer = csv.DictWriter(
            f,
            fieldnames=fields,
            extrasaction="ignore",
        )

        writer.writeheader()
        writer.writerows(rows)


def write_jsonl(path, rows):
    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(
                json.dumps(row, ensure_ascii=False)
                + "\n"
            )


def file_sha256(path):
    digest = hashlib.sha256()

    with path.open("rb") as f:
        for block in iter(
            lambda: f.read(1024 * 1024),
            b"",
        ):
            digest.update(block)

    return digest.hexdigest()


def file_info(path):
    return {
        "path": str(path.resolve()),
        "sha256": file_sha256(path),
    }


def parse_json_array(value):
    if not clean(value):
        return []

    try:
        result = json.loads(value)
    except json.JSONDecodeError:
        return []

    return result if isinstance(result, list) else []


def seed_for(value, seed):
    digest = hashlib.sha256(
        f"{seed}:{value}".encode("utf-8")
    ).digest()

    return int.from_bytes(digest[:8], "big")


def build_context(row, max_overview_chars):
    overview = clean(row.get("overview"))
    original_length = len(overview)

    if max_overview_chars:
        overview = overview[:max_overview_chars]

    return {
        "content_id": clean(row.get("content_id")),
        "canonical_content_id": clean(
            row.get("canonical_content_id")
        ),
        "content_type": clean(
            row.get("content_type")
        ),
        "title": clean(row.get("title")),
        "release_year": clean(
            row.get("release_year")
        ),
        "source_name": clean(
            row.get("source_name")
        ),
        "keyword_id": clean(
            row.get("keyword_id")
        ),
        "keyword_name": clean(
            row.get("keyword_name")
        ),
        "overview": overview,
        "overview_original_length": original_length,
        "overview_truncated": (
            len(overview) < original_length
        ),
        "other_keywords": parse_json_array(
            row.get("other_keywords")
        ),
        "other_keyword_count": int(
            row.get("other_keyword_count") or 0
        ),
        "keyword_mention_count": int(
            row.get("keyword_mention_count") or 0
        ),
        "mention_snippets": parse_json_array(
            row.get("mention_snippets")
        ),
    }


def select_pilot_terms(
    summaries,
    candidates_by_term,
    limit,
    seed,
):
    """
    우선순위 다의어를 포함하고,
    LOW_SAMPLE과 다중 QID 키워드를
    골고루 선정한다.

    무작위 표본이 아니라 진단용 파일럿이다.
    """

    summary_by_term = {
        row["term"]: row
        for row in summaries
    }

    selected = []
    reasons = {}

    def add(term, reason):
        if (
            term in summary_by_term
            and term in candidates_by_term
            and term not in reasons
            and len(selected) < limit
        ):
            selected.append(term)
            reasons[term] = reason

    for term in PRIORITY_TERMS:
        add(term, "PRIORITY_AMBIGUITY")

    rng = random.Random(seed)

    multi_candidate = [
        row["term"]
        for row in summaries
        if row["term"] not in reasons
        and len(
            candidates_by_term.get(row["term"], [])
        ) >= 2
        and int(row["content_df"]) >= 3
    ]

    low_sample = [
        row["term"]
        for row in summaries
        if row["term"] not in reasons
        and int(row["content_df"]) < 3
    ]

    single_candidate = [
        row["term"]
        for row in summaries
        if row["term"] not in reasons
        and len(
            candidates_by_term.get(row["term"], [])
        ) == 1
        and int(row["content_df"]) >= 3
    ]

    groups = [
        ("MULTI_CANDIDATE", multi_candidate),
        ("LOW_SAMPLE", low_sample),
        ("SINGLE_CANDIDATE", single_candidate),
    ]

    for _, terms in groups:
        terms.sort()
        rng.shuffle(terms)

    # 서로 다른 유형의 사례를 순환하며 뽑는다.
    while len(selected) < limit:
        progressed = False

        for reason, terms in groups:
            while terms and terms[0] in reasons:
                terms.pop(0)

            if terms:
                add(terms.pop(0), reason)
                progressed = True

            if len(selected) >= limit:
                break

        if not progressed:
            break

    return selected, reasons


def choose_control_candidate(
    term,
    candidates_by_term,
    seed,
):
    """
    다른 키워드의 QID를 대조군으로 사용한다.

    주의:
    이 후보가 실제로 틀린 의미라고
    보장하는 것은 아니다.
    """

    own_qids = {
        clean(row["qid"])
        for row in candidates_by_term[term]
    }

    own_routes = {
        clean(row.get("candidate_route"))
        for row in candidates_by_term[term]
    }

    pool = []

    for other_term, candidates in candidates_by_term.items():
        if other_term == term:
            continue

        for candidate in candidates:
            qid = clean(candidate["qid"])

            if not qid or qid in own_qids:
                continue

            route = clean(
                candidate.get("candidate_route")
            )

            # 가능한 한 유사한 후보 분류에서 선택
            if route in own_routes:
                pool.append((other_term, candidate))

    if not pool:
        for other_term, candidates in candidates_by_term.items():
            if other_term == term:
                continue

            for candidate in candidates:
                qid = clean(candidate["qid"])

                if qid and qid not in own_qids:
                    pool.append((other_term, candidate))

    if not pool:
        return None

    pool.sort(
        key=lambda item: (
            item[0],
            clean(item[1]["qid"]),
        )
    )

    rng = random.Random(
        seed_for(term, seed)
    )

    return rng.choice(pool)



def load_hard_controls(path):
    """선택적 JSON 리스트: [{term,qid,label_ko,label_en,description_en,rationale,...}]."""
    result = defaultdict(list)
    for term, items in BUILTIN_HARD_CONTROLS.items():
        result[term].extend(dict(x) for x in items)
    if path:
        with Path(path).open(encoding="utf-8") as f:
            custom = json.load(f)
        if not isinstance(custom, list):
            raise ValueError("--hard-controls-json은 JSON 배열이어야 합니다.")
        for item in custom:
            if not isinstance(item, dict) or not clean(item.get("term")):
                raise ValueError("hard controls 항목에는 term이 필요합니다.")
            result[clean(item["term"])].append(item)
    for term, items in result.items():
        for item in items:
            if not re.fullmatch(r"Q[1-9][0-9]*", clean(item.get("qid"))):
                raise ValueError(f"잘못된 QID: {term} {item.get('qid')}")
            if not (clean(item.get("label_ko")) or clean(item.get("label_en"))):
                raise ValueError(f"QID 후보 라벨 없음: {term} {item['qid']}")
    return result


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--candidates",
        default=(
            "staging/entity/06_2/"
            "06_2_ranked_candidates.csv"
        ),
    )
    parser.add_argument(
        "--contexts",
        default=(
            "staging/entity/07_1/"
            "07_1_keyword_contexts.csv"
        ),
    )
    parser.add_argument(
        "--summary",
        default=(
            "staging/entity/07_1/"
            "07_1_term_summary.csv"
        ),
    )
    parser.add_argument(
        "--output-dir",
        default="staging/entity/07_2/pilot",
    )
    parser.add_argument(
        "--pilot-terms",
        type=int,
        default=40,
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
    )
    parser.add_argument(
        "--max-overview-chars",
        type=int,
        default=1500,
    )
    parser.add_argument(
        "--no-controls",
        action="store_true",
    )
    parser.add_argument(
        "--hard-controls-json",
        default=None,
        help="추가로 사람이 확인한 관련 QID를 담은 JSON 배열",
    )
    parser.add_argument(
        "--no-hard-controls",
        action="store_true",
        help="검증된 어려운 대조군 추가 비활성화",
    )
    parser.add_argument(
        "--hard-controls-per-term",
        type=int,
        default=2,
    )

    args = parser.parse_args()
    if args.hard_controls_per_term < 0:
        parser.error("--hard-controls-per-term은 0 이상이어야 합니다.")
    hard_controls = load_hard_controls(args.hard_controls_json)

    if args.pilot_terms < 1:
        parser.error("--pilot-terms는 1 이상이어야 합니다.")

    if args.max_overview_chars < 0:
        parser.error(
            "--max-overview-chars는 0 이상이어야 합니다."
        )

    candidate_path = Path(args.candidates)
    context_path = Path(args.contexts)
    summary_path = Path(args.summary)
    output_dir = Path(args.output_dir)

    candidates = read_csv(
        candidate_path,
        {"term", "qid"},
    )
    contexts = read_csv(
        context_path,
        {"term", "content_id", "title", "overview"},
    )
    summaries = read_csv(
        summary_path,
        {
            "term",
            "candidate_count",
            "content_df",
            "selected_content_count",
            "sample_status",
            "context_status",
        },
    )

    candidates_by_term = defaultdict(list)
    contexts_by_term = defaultdict(list)

    for row in candidates:
        term = clean(row["term"])
        qid = clean(row["qid"])

        if term and qid:
            candidates_by_term[term].append(row)

    for row in contexts:
        term = clean(row["term"])

        if term:
            contexts_by_term[term].append(row)

    # 입력 데이터의 기본 일관성 검사
    for row in summaries:
        term = clean(row["term"])

        if term not in candidates_by_term:
            raise ValueError(
                f"후보가 없는 키워드: {term}"
            )

        expected = int(
            row["selected_content_count"]
        )
        actual = len(
            contexts_by_term[term]
        )

        if expected != actual:
            raise ValueError(
                f"문맥 수 불일치: {term} "
                f"summary={expected}, contexts={actual}"
            )

    selected_terms, reasons = select_pilot_terms(
        summaries,
        candidates_by_term,
        args.pilot_terms,
        args.seed,
    )

    summary_by_term = {
        row["term"]: row
        for row in summaries
    }

    selected_rows = []
    requests = []
    request_ids = set()

    for term in selected_terms:
        summary = summary_by_term[term]

        selected_rows.append({
            "term": term,
            "candidate_count": len(
                candidates_by_term[term]
            ),
            "content_df": summary["content_df"],
            "selected_content_count": summary[
                "selected_content_count"
            ],
            "sample_status": summary["sample_status"],
            "context_status": summary["context_status"],
            "selection_reason": reasons[term],
        })

        term_contexts = [
            build_context(
                row,
                args.max_overview_chars,
            )
            for row in contexts_by_term[term]
        ]

        # 재현 가능한 순서
        term_contexts.sort(
            key=lambda row: row["canonical_content_id"]
        )

        own_qids_for_term = {clean(x["qid"]) for x in candidates_by_term[term]}

        def add_request(candidate, is_control, source_term, control_type=None, control_rationale=None):
            qid = clean(candidate["qid"])

            request_id = hashlib.sha256(
                (
                    f"{VERSION}|{term}|{qid}|"
                    f"{int(is_control)}"
                ).encode("utf-8")
            ).hexdigest()[:16]

            if request_id in request_ids:
                return

            request_ids.add(request_id)

            candidate_data = {
                field: clean(candidate.get(field))
                for field in CANDIDATE_FIELDS
            }

            requests.append({
                "request_id": request_id,
                "term": term,
                "candidate": candidate_data,
                "contexts": term_contexts,
                "context_count": len(term_contexts),
                "content_df": int(
                    summary["content_df"]
                ),
                "sample_status": summary["sample_status"],
                "context_status": summary["context_status"],
                "selection_reason": reasons[term],
                "is_control": is_control,
                "control_source_term": source_term,
                "control_type": control_type,
                "control_rationale": control_rationale,
                "validation_status": "PENDING",
            })

        for candidate in candidates_by_term[term]:
            add_request(
                candidate,
                False,
                None,
            )

        # 실제 키워드 후보와 구별되는 '관련 개념'을 추가한다.
        # 기대 판정은 LLM 입력에 주지 않는다. 사람의 최종 검토가 필요하다.
        if not args.no_hard_controls:
            added_hard = 0
            for hard in hard_controls.get(term, []):
                qid = clean(hard["qid"])
                if qid in own_qids_for_term:
                    continue
                if added_hard >= args.hard_controls_per_term:
                    break
                if any(r["term"] == term and r["candidate"]["qid"] == qid for r in requests):
                    continue
                add_request(
                    hard, True, None,
                    control_type="CURATED_RELATED",
                    control_rationale=clean(hard.get("rationale")),
                )
                added_hard += 1

        if not args.no_controls:
            control = choose_control_candidate(
                term,
                candidates_by_term,
                args.seed,
            )

            if control:
                source_term, candidate = control

                if not any(
                    r["term"] == term and r["candidate"]["qid"] == clean(candidate["qid"])
                    for r in requests
                ):
                    add_request(
                        candidate,
                        True,
                        source_term,
                        control_type="RANDOM_OTHER_TERM",
                        control_rationale="동일 route 우선 추출. 무관함이 검증된 것은 아님.",
                    )

    if (output_dir / "07_2a_validation_inputs.jsonl").exists():
        raise FileExistsError(
            f"기존 파일 보호: {output_dir}. --output-dir로 새 폴더를 지정하세요."
        )

    write_csv(
        output_dir / "07_2a_selected_terms.csv",
        selected_rows,
        SELECTED_FIELDS,
    )

    write_jsonl(
        output_dir / "07_2a_validation_inputs.jsonl",
        requests,
    )

    report = {
        "pipeline_step": "07_2a",
        "version": VERSION,
        "inputs": {
            "candidates": file_info(candidate_path),
            "contexts": file_info(context_path),
            "summary": file_info(summary_path),
        },
        "selection_method": (
            "PRIORITY_PLUS_BALANCED_DIAGNOSTIC_PILOT"
        ),
        "selection_seed": args.seed,
        "requested_pilot_terms": args.pilot_terms,
        "selected_terms": len(selected_terms),
        "real_candidate_requests": sum(
            not row["is_control"]
            for row in requests
        ),
        "control_requests": sum(
            row["is_control"]
            for row in requests
        ),
        "total_validation_requests": len(requests),
        "selected_low_sample_terms": sum(
            row["sample_status"] == "LOW_SAMPLE"
            for row in selected_rows
        ),
        "selected_multi_candidate_terms": sum(
            row["candidate_count"] > 1
            for row in selected_rows
        ),
        "selection_reason_counts": dict(
            Counter(
                row["selection_reason"]
                for row in selected_rows
            )
        ),
        "max_overview_chars": args.max_overview_chars,
        "truncated_context_rows": sum(
            row["overview_truncated"]
            for term in selected_terms
            for row in [
                build_context(
                    context,
                    args.max_overview_chars,
                )
                for context in contexts_by_term[term]
            ]
        ),
        "control_policy": (
            "SYNTHETIC_OTHER_TERM_QID"
        ),
        "control_labels_verified": False,
        "hard_controls_verified_qids": ["Q7565", "Q8436"],
        "hard_controls_count": sum(r.get("control_type") == "CURATED_RELATED" for r in requests),
        "random_controls_count": sum(r.get("control_type") == "RANDOM_OTHER_TERM" for r in requests),
        "control_expectations_are_ground_truth": False,
        "hash_chain_verified": False,
        "hash_chain_status": "NOT_CHECKED",
        "llm_calls": 0,
        "auto_approved_qids": 0,
    }

    output_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    report_path = (
        output_dir / "07_2a_report.json"
    )

    with report_path.open(
        "w",
        encoding="utf-8",
    ) as f:
        json.dump(
            report,
            f,
            ensure_ascii=False,
            indent=2,
        )

    print("\n=== 07-2A 의미 검증 입력 준비 ===")
    print("선정 키워드:", len(selected_terms))
    print(
        "실제 후보 요청:",
        report["real_candidate_requests"],
    )
    print(
        "대조군 요청:",
        report["control_requests"],
    )
    print(
        "전체 요청:",
        report["total_validation_requests"],
    )
    print(
        "LOW_SAMPLE 키워드:",
        report["selected_low_sample_terms"],
    )
    print("LLM 호출: 0")
    print("저장:", output_dir.resolve())


if __name__ == "__main__":
    main()
