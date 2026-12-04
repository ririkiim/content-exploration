"""V3 의미 확장 프롬프트.

기존 semantic-expansion-v5.2의 의미 추출 정책을 유지하면서
작품별 키워드 그룹, Anchor, context 및 도서 목차를 추가한다.
"""

import json
import sys
from pathlib import Path


# 기존 topics 모듈의 import 방식을 유지한다.
TOPICS_DIR = Path(__file__).resolve().parents[1] / "topics"

if str(TOPICS_DIR) not in sys.path:
    sys.path.insert(0, str(TOPICS_DIR))


from semantic_prompt import (
    SYSTEM_PROMPT as BASE_SYSTEM_PROMPT,
    prepare_input as prepare_v1_input,
)


PROMPT_VERSION = "semantic-expansion-v3-anchor-v1"

OUTPUT_SCHEMA_VERSION = "semantic-topic-anchor-v1"

INPUT_SCHEMA_VERSION = "semantic-input-anchor-v1"


# ============================================================
# 01. 추가 프롬프트 정책
# ============================================================

ADDITIONAL_POLICY = """

[V3 추가 정책]

아래 정책은 기존 의미 토픽 추출 기준을 유지하면서
입력 자료의 범위와 출력 구조를 확장한다.

기존 정책과 충돌하는 경우 자료별 역할과 출력 형식은
아래 V3 정책을 우선한다.


[추출 순서]

1. 입력 원문에서 독립적으로 탐색할 가치가 있는
   의미 개념을 먼저 발견한다.

2. 발견한 개념의 핵심 의미를 보존하는
   간결한 한국어 토픽 이름을 작성한다.

3. 해당 작품에서 토픽이 갖는 구체적인 맥락을 기록한다.

4. 토픽을 뒷받침하는 직접 근거를 선택한다.

5. 토픽과 관련된 작품의 기존 키워드를 선택한다.

6. 다른 개념과의 연결 가능성을 위한 Anchor를 제안한다.

기존 키워드나 Anchor에 맞추기 위해 토픽의 핵심 의미를
변경하거나 지나치게 일반화하지 않는다.

기존 키워드와 연결할 수 없는 토픽이라도
독립적인 탐색 가치와 충분한 근거가 있으면 추출한다.


[작품별 맥락: context]

- 해당 작품에서 토픽이 갖는 구체적인 의미를
  1~2문장으로 작성한다.

- 작품의 사건, 행동, 관계, 갈등 또는 실제 논의 내용을
  중심으로 설명한다.

- 입력에 없는 동기, 인과관계, 가치판단을 추가하지 않는다.

- context는 토픽 이름을 반복하는 필드가 아니다.

- 토픽 이름은 다른 콘텐츠에도 적용할 수 있도록 일반화하고,
  context에는 해당 작품의 구체적인 맥락을 남긴다.


[작품별 키워드 그룹: source_keywords]

- source_keyword_candidates는 해당 작품에 실제로 연결된
  기존 개념 목록이다.

- source_keyword_candidates는 새로운 토픽을 제한하는
  목록이 아니다.

- 먼저 독립적인 의미 토픽을 추출한 후,
  해당 토픽과 관련된 기존 키워드를 선택한다.

- source_keywords에는 입력 목록에 존재하는
  concept_id만 기록한다.

- 키워드 이름이 아닌 concept_id를 반환한다.

- 동일한 concept_id를 반복하지 않는다.

- 작품에 존재한다는 이유만으로 모든 키워드를 선택하지 않는다.

- 토픽이 표현하는 상황, 갈등, 사회적 현상 또는 관심사와
  실질적으로 관련된 키워드만 선택한다.

- 같은 의미의 표현 변형을 무조건 여러 개 선택하지 않는다.

- 하나의 키워드는 서로 다른 토픽 그룹에 포함될 수 있다.

- 일반적으로 1~5개를 권장하되,
  적절한 키워드가 없으면 빈 배열을 반환한다.

- source_keywords는 작품별 탐색 그룹을 구성하기 위한
  선택 결과이며 토픽의 직접 근거가 아니다.


[연결 개념 후보: anchor_concepts]

- Anchor는 토픽에서 다른 개념으로 탐색을 확장하기 위한
  연결 후보이다.

- 토픽의 의미와 관련된 구체적이고 독립적인 개념을 제안한다.

- 기존 키워드 목록에 없는 개념도 제안할 수 있다.

- 일반적으로 1~4개의 간결한 한국어 명사구를 권장한다.

- 원본 토픽을 그대로 반복하지 않는다.

- 토픽의 구체적인 의미를 지나치게 넓은 단어로
  대체하지 않는다.

- 단순한 연상이나 표면적 단어 유사성만으로 연결하지 않는다.

- 토픽과 탐색 가치가 있는 의미 관계가 존재해야 한다.

- 적절한 연결 후보가 없으면 빈 배열을 반환한다.

- Anchor는 관계 후보이지 검증된 SAME, BROADER,
  RELATED 등의 관계를 의미하지 않는다.

- Anchor를 제안하기 위해 작품에 존재하지 않는 사건이나
  사실을 만들어서는 안 된다.


[콘텐츠 유형별 추출 방향]

영화, 드라마, 소설 등 서사 콘텐츠:

- 등장인물의 선택, 행동, 관계 및 갈등
- 인간 경험과 사회적 현상
- 작품에 나타나는 역사적·사회적 맥락
- 반복되거나 중요하게 다뤄지는 의미 개념

역사, 인문, 사회과학 등의 비문학 도서:

- 도서에서 실제로 다루는 제도, 현상, 사상, 논쟁
- 역사적 사건의 구조적·사회적 맥락
- 사회적 문제 및 개념 사이의 관계
- 도서의 소개와 목차에서 확인되는 탐색 가능한 주제

과학 및 기술 도서:

- 실제로 다루는 원리, 문제, 개념 및 응용
- 기술과 사회의 관계
- 연구 대상이나 기술적 문제의 구체적인 의미

비문학 콘텐츠에 존재하지 않는 등장인물의 감정이나
서사적 갈등을 억지로 생성하지 않는다.

단순 개체명이나 기존 키워드를 반복하기보다
입력 자료가 다루는 구체적인 탐색 의미를 우선한다.


[도서 목차: table_of_contents]

- 목차는 도서에서 다루는 주제와 논의 범위를
  확인하기 위한 자료이다.

- 목차에 명시된 구체적인 주제는 토픽의 근거로
  사용할 수 있다.

- 목차 제목에 특정 개념이 존재한다는 사실만으로
  저자의 주장, 결론, 가치판단 또는 인과관계를
  추론하지 않는다.

- 목차와 도서 소개를 함께 고려한다.

- 목차를 직접 근거로 사용하는 경우
  evidence_source를 table_of_contents로 지정한다.

- 목차의 실제 원문을 evidence_quote에 정확히 복사한다.


[최종 근거 정책]

직접 근거:

- description
- wiki_paragraphs에 포함된 실제 source_id
- table_of_contents (도서의 논의 범위에 한정)

참고 자료:

- wiki_reference_paragraphs
- known_items
- source_keyword_candidates

참고 자료만으로 의미 토픽을 생성하지 않는다.

직접 근거가 충분하지 않으면 해당 토픽을 출력하지 않는다.

evidence_quote는 선언한 직접 근거 자료에서
연속된 원문을 정확히 복사한다.

번역, 문장 재작성, 여러 구간의 임의 결합은 허용하지 않는다.


[최종 출력 형식]

기존 출력 JSON에 context, source_keywords,
anchor_concepts를 추가한다.

기존 출력 예시 대신 아래 형식을 따른다.

{
  "content_id": 123,
  "topics": [
    {
      "name": "탐색 가능한 의미 개념",
      "type": "theme",
      "context": "해당 작품에서의 구체적인 의미",
      "source_keywords": ["입력에 존재하는 concept_id"],
      "anchor_concepts": ["관련 개념 후보"],
      "evidence_quote": "실제 직접 근거 원문",
      "evidence_source": "description",
      "evidence": "토픽과 원문 근거의 연결 이유",
      "evidence_level": "inferred",
      "confidence": "high"
    }
  ]
}

- 최대 15개 토픽을 반환한다.
- type은 theme, social_issue, human_experience 중 하나다.
- evidence_level은 explicit 또는 inferred이다.
- confidence는 high 또는 medium이다.
- source_keywords와 anchor_concepts는 배열이다.
- 적절한 항목이 없으면 빈 배열을 사용한다.
- 적절한 토픽이 없으면 topics를 빈 배열로 반환한다.
- content_id는 입력값을 그대로 반환한다.
- JSON 객체 하나만 출력한다.
- 추가 설명이나 Markdown을 출력하지 않는다.

"""


SYSTEM_PROMPT = BASE_SYSTEM_PROMPT + ADDITIONAL_POLICY


# ============================================================
# 02. 키워드 후보 정리
# ============================================================

def prepare_keyword_candidates(rows):
    """실제 작품 개념 목록을 LLM 선택 목록으로 변환한다."""

    if not isinstance(rows, list):
        raise ValueError(
            "source_keyword_candidates must be a list"
        )

    candidates = []
    seen = set()

    for row in rows:

        if not isinstance(row, dict):
            raise ValueError(
                "Invalid keyword candidate"
            )

        concept_id = row.get("concept_id")

        label = (
            row.get("label")
            or row.get("concept_label")
        )

        if not isinstance(concept_id, str):
            raise ValueError(
                "Invalid concept_id"
            )

        if not isinstance(label, str):
            raise ValueError(
                "Invalid concept label"
            )

        concept_id = concept_id.strip()
        label = label.strip()

        if not concept_id or not label:
            raise ValueError(
                "Empty keyword candidate"
            )

        if concept_id in seen:
            continue

        seen.add(concept_id)

        candidates.append({
            "concept_id": concept_id,
            "label": label,
        })

    # 동일 입력의 순서가 매번 바뀌지 않도록 고정한다.
    return sorted(
        candidates,
        key=lambda row: row["concept_id"],
    )


# ============================================================
# 03. V3 입력 생성
# ============================================================

def prepare_input(content):
    """기존 입력 검증을 재사용하고 V3 필드를 추가한다."""

    prepared = prepare_v1_input(content)

    content_type = str(
        content.get("content_type", "")
    ).strip().lower()

    if content_type not in {
        "movie", "tv", "book"
    }:
        raise ValueError(
            f"Unsupported content_type: {content_type}"
        )

    prepared["content_type"] = content_type

    prepared["source_keyword_candidates"] = (
        prepare_keyword_candidates(
            content.get(
                "source_keyword_candidates", []
            )
        )
    )

    toc = content.get("table_of_contents") or ""

    if not isinstance(toc, str):
        raise ValueError(
            "table_of_contents must be a string"
        )

    prepared["table_of_contents"] = (
        toc if content_type == "book" else ""
    )

    prepared["task"] = "semantic_expansion_v3"

    prepared["input_schema_version"] = (
        INPUT_SCHEMA_VERSION
    )

    return prepared


# ============================================================
# 04. User Prompt
# ============================================================

USER_PROMPT_TEMPLATE = (
    "기존 개념을 단순 반복하지 말고 "
    "입력 원문에서 독립적인 의미 토픽을 발견해줘. "
    "토픽을 먼저 추출한 후 작품별 키워드 그룹과 "
    "Anchor를 구성해줘.\n"
    "{input_json}"
)


def build_prompt(content):

    prepared = prepare_input(content)

    input_json = json.dumps(
        prepared,
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
        allow_nan=False,
    )

    return USER_PROMPT_TEMPLATE.format(
        input_json=input_json
    )