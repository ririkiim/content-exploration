
import argparse
import csv
import importlib.util
import json
import re
import time
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / "exploration_v3" / "staging" / "entity"

CANDIDATES = BASE / "23_mapping_review.csv"
CONTEXT = BASE / "27_mapping_context_all.csv"
SELECTION = BASE / "27_mapping_selection.csv"
OUTPUT = BASE / "28_mapping_context_llm_v2.csv"

PROMPT_VERSION = "context_mapping_v2_2"

VALID = {
    "DIRECT_SUPPORT",
    "RELATED_ONLY",
    "CONTRADICTS",
    "INSUFFICIENT",
}

ASSESSMENTS = {
    "DIRECT_MATCH",
    "RELATED",
    "MISMATCH",
    "UNCERTAIN",
    "MIXED",
}

FIELDS = [
    "run_id", "prompt_version", "model", "temperature",
    "prompt_tokens", "completion_tokens", "total_tokens",
    "staging_id", "qid", "normalized_term", "content_df",
    "sample_count", "sampling_method", "sampling_seed",
    "direct_count", "direct_literal_count", "direct_paraphrase_count",
    "related_count", "contextual_count", "contradicts_count",
    "insufficient_count", "assessment", "summary",
    "work_evidence_json", "raw_response", "error", "created_at",
]



def load_gateway():
    path = Path(__file__).with_name("12_mapping_llm.py")

    if not path.exists():
        raise FileNotFoundError(f"게이트웨이 파일 없음: {path}")

    spec = importlib.util.spec_from_file_location(
        "mapping_gateway", path
    )

    if spec is None or spec.loader is None:
        raise RuntimeError("12_mapping_llm.py 로딩 실패")

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    return module.get_client(), module.MODEL_NAME


def read_csv(path):
    with path.open(
        encoding="utf-8-sig", newline=""
    ) as f:
        return list(csv.DictReader(f))


def write_rows(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)

    # 저장 중 중단되더라도 기존 결과를 보존
    temp_path = path.with_name(path.name + ".tmp")

    with temp_path.open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        writer = csv.DictWriter(
            f,
            fieldnames=FIELDS,
            extrasaction="ignore",
        )
        writer.writeheader()
        writer.writerows(rows)

    temp_path.replace(path)


def parse_json(raw):
    raw = raw.strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw)

    try:
        result = json.loads(raw)
    except json.JSONDecodeError:
        decoder = json.JSONDecoder()
        start = raw.find("{")

        if start < 0:
            raise ValueError("응답에 JSON 객체가 없습니다")

        result, _ = decoder.raw_decode(raw[start:])

    if not isinstance(result, dict):
        raise ValueError("응답이 JSON 객체가 아닙니다")

    return result


def merge_snippets(row):
    """
    원문 description에서 위치 범위를 찾아
    겹치는 snippet을 병합한다.
    keyword_mention_count는 수정하지 않는다.
    """
    description = row.get("description", "") or ""

    try:
        snippets = json.loads(
            row.get("mention_snippets") or "[]"
        )
    except (json.JSONDecodeError, TypeError):
        snippets = []

    if not isinstance(snippets, list):
        return []

    intervals = []

    for snippet in snippets:
        if not isinstance(snippet, str) or not snippet:
            continue

        # 같은 문자열이 여러 번 존재할 수 있으므로
        # 모든 위치를 확인한다.
        start = 0

        while True:
            pos = description.find(snippet, start)

            if pos < 0:
                break

            intervals.append(
                (pos, pos + len(snippet))
            )
            start = pos + 1

    intervals.sort()
    merged = []

    for start, end in intervals:
        if merged and start <= merged[-1][1]:
            merged[-1] = (
                merged[-1][0],
                max(merged[-1][1], end),
            )
        else:
            merged.append((start, end))

    return [
        description[start:end]
        for start, end in merged
    ]


def prepare_work(row):
    description = row.get("description", "") or ""
    mention_count = int(
        row.get("keyword_mention_count") or 0
    )

    fragments = merge_snippets(row)

    if mention_count == 0:
        excerpt = description[:650]
        fragments = []
    else:
        excerpt = description[:1000]
        fragments = [
            fragment[:450]
            for fragment in fragments[:3]
        ]

    provided_text = "\n".join(
        [excerpt] + fragments
    ).strip()

    return {
        "content_id": str(row.get("content_id", "")),
        "title": row.get("title", ""),
        "content_type": row.get("content_type", ""),
        "source_name": row.get("source_name", ""),
        "keyword_mention_count": mention_count,
        "text": provided_text,
    }




SYSTEM_PROMPT = """
당신은 콘텐츠에 부여된 키워드와 Wikidata QID의
의미적 대응을 작품 문맥을 근거로 검토한다.

목표:
작품에 부여된 키워드가 해당 문맥에서 어떤 의미로
사용되었는지 판단하고, 그 의미가 QID의 개념과
대응하는지 평가한다.

이 시스템은 영화·드라마·도서 간 탐색 및 추천을 위한
키워드 관계 구축 시스템이다.
완벽한 개념 동일성보다 유용한 의미적 연결도 중요하지만,
QID 직접 매핑과 관련 개념 간 연결은 구분해야 한다.

작품 문맥은 키워드의 의미를 검증하기 위한 증거다.
이 작업은 새로운 콘텐츠-개념 관계를 생성하지 않는다.

작품별 verdict는 다음 네 가지 중 하나다.

DIRECT_SUPPORT:
- 작품 텍스트에서 확인되는 키워드의 의미와
  QID의 개념이 명확하게 대응한다.
- 표현 차이, 번역 차이, 일반적으로 통용되는 동의어는
  동일 개념으로 판단할 수 있다.
- 키워드 문자열이 그대로 등장하지 않더라도,
  동일 개념을 가리키는 명확한 표현이 인용문에
  존재한다면 DIRECT_SUPPORT가 가능하다.
- 단순한 주제적 관련성이나 개념적 연관성은
  DIRECT_SUPPORT의 근거가 될 수 없다.
- 상위·하위 개념이나 관련 직업·사건·장소를
  동일 개념으로 간주해서는 안 된다.
- 키워드 문자열의 등장만으로 의미 일치가
  입증되는 것은 아니다.
- QID가 특정 작품, 인물, 조직 등 고유한 대상을
  가리키는 경우에는 그 대상 자체와의 대응이
  확인되어야 한다. 같은 이름의 일반 개념이나
  관련 대상이라는 이유만으로 직접 지지하지 않는다.

RELATED_ONLY:
- 작품 문맥에서 확인되는 키워드의 의미가
  QID의 개념과 관련되지만 직접 대응하지는 않는다.
- 상위·하위 개념, 관련 직업, 관련 사건, 관련 장소,
  유사한 활동, 주제적 연관성 등이 포함된다.
- QID가 특정 플랫폼·지역·시대·대상 등으로
  한정되어 있고, 작품에서 그 세부 조건이
  확인되지 않더라도 더 넓은 관련 개념이
  확인된다면 RELATED_ONLY를 선택할 수 있다.
- 다른 플랫폼이나 관련 직업이 언급되었다는
  사실만으로 의미 충돌이라고 판단하지 않는다.
- 단, 단어의 표면적 유사성이나 막연한 연상만으로
  관련성을 인정해서는 안 된다.
- RELATED_ONLY는 QID 직접 매핑을 승인하는
  지지 근거가 아니다.
- 다만 별도의 키워드 관계 생성 및 추천 확장을
  위한 후보 근거로 활용될 수 있다.

CONTRADICTS:
- 작품 문맥에서 확인되는 키워드의 의미가
  QID의 개념과 명백히 다른 대상을 가리키거나,
  두 의미가 실제로 충돌한다는 적극적인 근거가 있다.
- 동음이의어, 잘못된 개체 식별, 일반 개념과
  동명의 특정 작품을 혼동한 경우 등이 해당한다.
- QID가 언급되지 않았거나 QID의 세부 속성이
  확인되지 않는다는 이유만으로 선택하지 않는다.
- 다른 플랫폼·직업·장소·시대가 등장하더라도
  그것이 QID와의 실제 의미 충돌을 입증하지
  않는다면 CONTRADICTS로 판단하지 않는다.
- 직접 대응하지 않는다는 사실만으로
  CONTRADICTS를 선택하지 않는다.
- 관련성이 확인된다면 RELATED_ONLY와 구분하고,
  관련성 자체도 확인되지 않으면 INSUFFICIENT를
  고려한다.

INSUFFICIENT:
- 작품 텍스트만으로 키워드의 실제 의미나
  QID와의 관계를 판단할 근거가 부족하다.
- 키워드는 줄거리와 별도로 부여된 메타데이터이므로,
  줄거리에 키워드가 없다는 사실은 반대 증거가 아니다.
- 문맥에서 의미 있는 관련성이 확인된다면
  무조건 INSUFFICIENT로 처리하지 않는다.
- 반대로 관련성을 추측만 할 수 있는 경우에는
  RELATED_ONLY로 판정하지 않는다.
- 정보 부족은 의미 충돌을 뜻하지 않는다.

필수 규칙:
1. 작품 문맥에서 확인되는 키워드의 의미를 먼저
   판단하고 QID의 개념과 비교한다.
2. 키워드 문자열의 단순 등장이나 부분 문자열 일치는
   DIRECT_SUPPORT의 충분조건이 아니다.
3. DIRECT_SUPPORT, RELATED_ONLY, CONTRADICTS에는
   입력 작품 텍스트에서 그대로 가져온 짧은
   evidence_quote가 반드시 필요하다.
4. evidence_quote를 생성하거나 수정하지 않는다.
5. 인용 가능한 근거가 없으면 INSUFFICIENT를 선택한다.
6. 문맥에 QID와 관련된 대상이 등장한다는 이유만으로
   키워드와 QID의 동일성을 추론하지 않는다.
7. QID가 가리키는 개념의 범위와 개체 유형을
   확인하고, 일반 개념과 고유한 대상을 혼동하지 않는다.
8. QID의 세부 조건이 확인되지 않는 것과
   실제로 모순되는 것을 명확하게 구분한다.
9. DIRECT_SUPPORT가 아니더라도 근거 있는
   의미적 관련성은 RELATED_ONLY로 보존한다.
10. 모든 입력 작품을 빠짐없이 평가한다.
11. 작품별 판단은 새로운 콘텐츠-개념 관계 생성이나
    QID 간 SAME 관계 생성이 아니다.
12. 판단이 불확실하면 직접 대응, 관련성,
    의미 충돌 중 무엇이 확인되지 않는지 구분하고
    근거가 없는 판단은 하지 않는다.

전체 assessment:
- DIRECT_MATCH: 직접 대응을 뒷받침하는 근거가
  확인되고 뚜렷한 의미 충돌이 없는 경우.
- RELATED: 직접 대응은 확인되지 않지만
  의미적 관련성이 확인되는 경우.
- MISMATCH: 키워드와 QID가 다른 의미를
  가리킨다는 근거가 확인되는 경우.
- UNCERTAIN: 판단 가능한 근거가 부족한 경우.
- MIXED: 작품별로 서로 다른 판단이 혼재하여
  하나의 결론으로 요약하기 어려운 경우.

전체 assessment는 작품별 verdict를 요약하는
보조 판단이며, 개별 작품의 근거를 대체하지 않는다.

JSON 객체만 반환한다.

{
  "works": [
    {
      "content_id": "123",
      "inferred_meaning": "문맥에서 확인된 키워드의 의미",
      "verdict": "DIRECT_SUPPORT",
      "evidence_quote": "입력 텍스트의 정확한 인용",
      "reason": "짧은 판단 이유"
    }
  ],
  "assessment": "DIRECT_MATCH|RELATED|MISMATCH|UNCERTAIN|MIXED",
  "summary": "후보 전체에 대한 짧은 설명"
}
"""




def validate_works(result, works, keyword):
    received = result.get("works")

    if not isinstance(received, list):
        raise ValueError("works 배열이 없습니다")

    by_id = {
        work["content_id"]: work
        for work in works
    }

    if len(by_id) != len(works):
        raise ValueError("입력 작품 content_id 중복")

    seen = set()
    validated = []

    for item in received:
        if not isinstance(item, dict):
            raise ValueError("작품 응답 형식 오류")

        cid = str(item.get("content_id", ""))

        if cid not in by_id:
            raise ValueError(
                f"알 수 없는 content_id: {cid}"
            )

        if cid in seen:
            raise ValueError(
                f"중복 content_id: {cid}"
            )

        seen.add(cid)

        original_verdict = item.get(
            "verdict", "INSUFFICIENT"
        )
        verdict = original_verdict

        quote = str(
            item.get("evidence_quote") or ""
        ).strip()

        reason_codes = []
        work = by_id[cid]
        input_text = work["text"]

        if verdict not in VALID:
            verdict = "INSUFFICIENT"
            reason_codes.append("INVALID_VERDICT")

        if verdict != "INSUFFICIENT":
            if not quote:
                verdict = "INSUFFICIENT"
                reason_codes.append("MISSING_QUOTE")

            elif quote not in input_text:
                verdict = "INSUFFICIENT"
                reason_codes.append(
                    "QUOTE_NOT_IN_INPUT"
                )

        validated.append({
            "content_id": cid,
            "inferred_meaning": item.get(
                "inferred_meaning", ""
            ),
            "original_verdict": original_verdict,
            "verdict": verdict,
            "evidence_quote": quote,
            "reason": item.get("reason", ""),
            "reason_codes": reason_codes,
            "keyword_mention_count":
                work["keyword_mention_count"],
            "keyword_in_quote": (
                keyword.casefold() in quote.casefold()
                if quote else False
            ),
        })

    # 응답에서 누락된 작품은 자동 INSUFFICIENT
    for cid, work in by_id.items():
        if cid in seen:
            continue

        validated.append({
            "content_id": cid,
            "inferred_meaning": "",
            "original_verdict": "",
            "verdict": "INSUFFICIENT",
            "evidence_quote": "",
            "reason": "LLM 응답에 작품 누락",
            "reason_codes": ["MISSING_WORK"],
            "keyword_mention_count":
                work["keyword_mention_count"],
            "keyword_in_quote": False,
        })

    return validated


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument("--terms", nargs="+")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--delay", type=float, default=1.0)
    parser.add_argument("--model")

    # 신규: 23번 매핑 후보 CSV 선택
    parser.add_argument(
        "--candidates",
        type=Path,
        default=CANDIDATES,
        help="23번 QID 매핑 후보 CSV 경로",
    )

    parser.add_argument(
        "--input", type=Path, default=CONTEXT
    )
    parser.add_argument(
        "--output", type=Path, default=OUTPUT
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="기존 완료 결과도 재실행",
    )

    args = parser.parse_args()

    if args.limit < 0:
        parser.error("--limit는 0 이상이어야 합니다")

    if args.delay < 0:
        parser.error("--delay는 0 이상이어야 합니다")

    selection_rows = read_csv(SELECTION)

    selected_keys = {
        (row["staging_id"], row["qid"])
        for row in selection_rows
        if row["selection_status"] == "PENDING_CONTEXT_LLM"
    }

    print(f"2차 문맥 검증 대상: {len(selected_keys)}개")

    # 수정: 지정한 후보 CSV에서 QID 설명을 읽는다.
    candidates = {
        (row["staging_id"], row["qid"]): row
        for row in read_csv(args.candidates)
    }

    groups = defaultdict(list)

    for row in read_csv(args.input):
        if (
            args.terms
            and row["normalized_term"] not in args.terms
        ):
            continue

        key = (row["staging_id"], row["qid"])
        groups[key].append(row)

    existing = (
        read_csv(args.output)
        if args.output.exists()
        else []
    )

    if any(row.get("prompt_version") != PROMPT_VERSION for row in existing):
        parser.error(
            "출력 파일에 다른 프롬프트 버전의 결과가 있습니다. "
            "v2 전용 --output 경로를 지정하세요."
        )

    completed = {
        (row["staging_id"], row["qid"])
        for row in existing
        if (
            not row.get("error")
            and row.get("prompt_version")
                == PROMPT_VERSION
        )
    }

    pending = [
        key
        for key in candidates
        if key in selected_keys
        and key in groups
        and (args.force or key not in completed)
    ]

    if args.limit > 0:
        pending = pending[:args.limit]

    if not pending:
        print("처리할 후보가 없습니다.")
        return

    client, default_model = load_gateway()
    model = args.model or default_model
    run_id = uuid.uuid4().hex[:12]

    for index, key in enumerate(pending, 1):
        candidate = candidates.get(key)

        if candidate is None:
            print(f"SKIP: 후보 메타데이터 없음 {key}")
            continue

        rows = groups[key]

        works = [
            prepare_work(row)
            for row in rows
            if row.get("content_id")
        ]

        payload = {
            "keyword": candidate["normalized_term"],
            "qid": candidate["qid"],
            "qid_label_ko": candidate.get(
                "label_ko", ""
            ),
            "qid_label_en": candidate.get(
                "label_en", ""
            ),
            "qid_description_ko": candidate.get(
                "description_ko", ""
            ),
            "qid_description_en": candidate.get(
                "description_en", ""
            ),
            "qid_types": candidate.get(
                "p31_types", ""
            ),
            "works": works,
        }

        raw = ""
        error = ""
        evidence = []
        assessment = "UNCERTAIN"
        summary = ""

        prompt_tokens = ""
        completion_tokens = ""
        total_tokens = ""

        # temperature는 명시하지 않았으므로
        # 실제 제공자 기본값을 사용
        temperature = "provider_default"

        try:
            response = client.chat.completions.create(
                model=model,
                messages=[
                    {
                        "role": "system",
                        "content": SYSTEM_PROMPT,
                    },
                    {
                        "role": "user",
                        "content": json.dumps(
                            payload,
                            ensure_ascii=False,
                        ),
                    },
                ],
            )

            usage = getattr(response, "usage", None)

            if usage is not None:
                prompt_tokens = (
                    getattr(usage, "prompt_tokens", "")
                    or ""
                )
                completion_tokens = (
                    getattr(usage, "completion_tokens", "")
                    or ""
                )
                total_tokens = (
                    getattr(usage, "total_tokens", "")
                    or ""
                )

            raw = (
                response.choices[0].message.content
                or ""
            )

            parsed = parse_json(raw)

            evidence = validate_works(
                parsed,
                works,
                candidate["normalized_term"],
            )

            assessment = str(
                parsed.get(
                    "assessment", "UNCERTAIN"
                )
            )

            if assessment not in ASSESSMENTS:
                assessment = "UNCERTAIN"

            summary = str(
                parsed.get("summary", "")
            )

        except Exception as exc:
            error = (
                f"{type(exc).__name__}: {exc}"
            )

        counts = Counter(
            item["verdict"]
            for item in evidence
        )


        direct_literal_count = sum(
            1
            for item in evidence
            if item["verdict"] == "DIRECT_SUPPORT"
            and item["keyword_in_quote"]
        )

        direct_paraphrase_count = sum(
            1
            for item in evidence
            if item["verdict"] == "DIRECT_SUPPORT"
            and not item["keyword_in_quote"]
        )

        output_row = {
            "run_id": run_id,
            "prompt_version": PROMPT_VERSION,
            "model": model,
            "temperature": temperature,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "staging_id": key[0],
            "qid": key[1],
            "normalized_term":
                candidate["normalized_term"],
            "content_df": rows[0]["content_df"],
            "sample_count": rows[0]["sample_count"],
            "sampling_method":
                rows[0]["sampling_method"],
            "sampling_seed":
                rows[0].get("sampling_seed", ""),
            "direct_count": counts["DIRECT_SUPPORT"],
            "direct_literal_count": direct_literal_count,
            "direct_paraphrase_count": direct_paraphrase_count,
            "related_count": counts["RELATED_ONLY"],
            "contextual_count": 0,
            "contradicts_count":
                counts["CONTRADICTS"],
            "insufficient_count":
                counts["INSUFFICIENT"],
            "assessment": assessment,
            "summary": summary,
            "work_evidence_json": json.dumps(
                evidence,
                ensure_ascii=False,
            ),
            "raw_response": raw,
            "error": error,
            "created_at": datetime.now(
                timezone.utc
            ).isoformat(),
        }

        existing = [
            row
            for row in existing
            if (
                row["staging_id"],
                row["qid"],
            ) != key
        ]

        existing.append(output_row)
        write_rows(args.output, existing)

        status = (
            f"ERROR: {error}"
            if error
            else "OK"
        )

        print(
            f"[{index}/{len(pending)}] "
            f"{candidate['normalized_term']} "
            f"→ {key[1]} "
            f"D={counts['DIRECT_SUPPORT']} "
            f"L={direct_literal_count} "
            f"P={direct_paraphrase_count} "
            f"R={counts['RELATED_ONLY']} "
            f"X={counts['CONTRADICTS']} "
            f"I={counts['INSUFFICIENT']} "
            f"{status}"
        )

        if index < len(pending):
            time.sleep(args.delay)


if __name__ == "__main__":
    main()
