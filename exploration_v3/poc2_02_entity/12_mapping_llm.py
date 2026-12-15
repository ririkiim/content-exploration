
import json
import os
import re

from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

MODEL_NAME = os.getenv("OPENAI_MODEL", "gpt-5.6")
BASE_URL = os.getenv(
    "SOMSOM_BASE_URL",
    "https://factchat-cloud.mindlogic.ai/v1/gateway",
)

PROMPT_VERSION = "mapping-v1"

SYSTEM_PROMPT = """
당신은 한국어 콘텐츠 키워드와 Wikidata 개념의
의미 일치 여부를 검증하는 평가자입니다.

목표:
키워드가 실제로 의미하는 개념과 주어진 QID의 개념이
일치하는지 판단합니다.

판정:
APPROVE: 같은 개념이라는 근거가 충분함
REJECT: 의미가 명확하게 다름
HOLD: 다의어이거나 판단 근거가 부족함

규칙:
1. 한국어 키워드의 의미를 우선 고려합니다.
2. Wikidata 라벨, 설명, P31은 참고 근거입니다.
3. LABEL/ALIAS 매칭이라는 이유만으로 승인하지 않습니다.
4. P31이 비어 있다는 이유만으로 제외하지 않습니다.
5. 짧은 키워드라는 이유만으로 제외하지 않습니다.
6. 작품 문맥이 없고 여러 의미가 가능하면 HOLD합니다.
7. 키워드와 QID의 매핑만 검증합니다.
8. QID 사이의 P279/P361 관계는 판단하지 않습니다.
9. 입력에 없는 작품 정보나 Wikidata 사실을 만들어내지 않습니다.
10. 근거가 불충분하면 HOLD합니다.

반드시 다음 JSON 객체만 반환합니다.
{
  "decision": "APPROVE|REJECT|HOLD",
  "confidence": "high|medium|low",
  "reason": "한국어로 간결하게",
  "keyword_meaning": "판단한 키워드 의미",
  "qid_meaning": "판단한 QID 의미",
  "needs_content_context": true
}
"""

def get_client():
    api_key = os.environ["OPENAI_API_KEY"]

    return OpenAI(
        api_key=api_key,
        timeout=120.0,
        max_retries=2,
    )



def build_prompt(row):
    fields = [
        "staging_id",
        "qid",
        "normalized_term",
        "label_ko",
        "label_en",
        "description_ko",
        "description_en",
        "p31_types",
        "match_evidence",
    ]

    data = {key: row.get(key, "") for key in fields}

    return (
        "다음 매핑을 검증하세요.\n"
        + json.dumps(data, ensure_ascii=False, indent=2)
    )


def parse_response(raw):
    text = raw.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)

    data = json.loads(text)

    if not isinstance(data, dict):
        raise ValueError("JSON 객체가 아닙니다.")

    if data.get("decision") not in {
        "APPROVE", "REJECT", "HOLD"
    }:
        raise ValueError("유효하지 않은 decision")

    if data.get("confidence") not in {
        "high", "medium", "low"
    }:
        raise ValueError("유효하지 않은 confidence")

    if not isinstance(
        data.get("needs_content_context"), bool
    ):
        raise ValueError("needs_content_context는 bool이어야 합니다.")

    for key in ("reason", "keyword_meaning", "qid_meaning"):
        if not isinstance(data.get(key), str):
            raise ValueError(f"{key} 필드 오류")

    return data


def validate_mapping(row, client, model_name=MODEL_NAME):
    request = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": build_prompt(row)},
        ],
        "stream": False,
    }

    response = client.chat.completions.create(**request)
    raw = response.choices[0].message.content

    if not raw:
        raise ValueError("빈 LLM 응답")

    result = parse_response(raw)
    usage = response.usage

    return {
        **result,
        "model": response.model,
        "prompt_version": PROMPT_VERSION,
        "input_tokens": (
            usage.prompt_tokens if usage else None
        ),
        "output_tokens": (
            usage.completion_tokens if usage else None
        ),
    }
