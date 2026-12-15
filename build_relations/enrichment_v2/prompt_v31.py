"""V3.1 의미 토픽 추출 프롬프트."""

from .prompt_v3 import (
    SYSTEM_PROMPT as V3_SYSTEM_PROMPT,
    prepare_input as prepare_v3_input,
)

PROMPT_VERSION = "semantic-expansion-v3.1"

INPUT_SCHEMA_VERSION = "semantic-input-v3.1"

OUTPUT_SCHEMA_VERSION = "semantic-topic-v3.1"


V31_POLICY = """

[V3.1 최종 수정 정책]

아래 정책은 앞선 정책보다 우선한다.
특히 source_keywords 및 evidence의 출력 형식은
반드시 아래 최종 형식을 사용한다.


[의미 토픽 추출]

- 입력 원문 전체를 종합하여 의미 토픽을 발견한다.

- 문장이나 문단마다 토픽을 하나씩 생성하지 않는다.

- 여러 문장이 동일한 의미를 뒷받침하면
  하나의 토픽으로 구성하고 근거를 함께 기록한다.

- 서로 다른 의미는 억지로 하나로 합치지 않는다.

- 토픽 수는 실제 정보량과 탐색 가치에 따라 결정한다.

- 짧은 줄거리에는 소수의 토픽만 추출해도 된다.

- 최대 15개이며 최소 개수는 강제하지 않는다.

- 충분한 근거가 없으면 빈 배열도 허용한다.

- 토픽은 다른 작품에도 적용 가능한 구체적인
  의미 개념으로 표현한다.

- 등장인물의 이름이나 특정 작품의 설정에만
  종속되는 표현은 피한다.

- 구체적인 작품 내 상황은 context에 보존한다.

- 사전에 맞추기 위해 토픽을 일반화하지 않는다.

- Wikipedia가 없어도 description 또는 도서 목차에
  충분한 근거가 있으면 토픽을 추출한다.


[기존 키워드 그룹]

- source_keyword_candidates에는 작품에 실제로
  부여된 키워드와 선택용 정수 keyword_id가 있다.

- source_keywords에는 입력에 존재하는
  keyword_id만 정수 배열로 반환한다.

- concept_id, 키워드 문자열을 반환하지 않는다.

- 해당 토픽의 탐색에 실질적으로 기여하는
  기존 키워드만 선택한다.

- 작품에 등장한다는 이유만으로 선택하지 않는다.

- 일반적으로 1~5개를 권장하지만
  적절한 키워드가 없으면 빈 배열을 반환한다.

- 서로 다른 토픽에서 동일한 키워드를
  중복 선택할 수 있다.

- 동일한 토픽 내에서는 같은 번호를 반복하지 않는다.

- 기존 키워드와 연결되지 않는다는 이유로
  새로운 의미 토픽을 제거하지 않는다.


[Anchor]

- Anchor는 기존 사전에서 관련 개념을 찾기 위한
  보조 검색어이다.

- 독립적으로 검증된 개념이나 관계가 아니다.

- 사전 라벨과 비슷한 단위의 일반적인
  한국어 명사 또는 명사구를 사용한다.

- 검색 대상의 핵심 의미를 드러내는 표현을 선택한다.

- 지나치게 추상적이거나 대상이 불분명한
  표현을 피한다.

- 구체적인 의미를 훼손하면서까지
  글자 수를 줄이지 않는다.

- 토픽 이름을 그대로 반복하지 않는다.

- 일반적으로 1~4개를 권장한다.

- 적절한 검색어가 없으면 빈 배열을 반환한다.


[복수 근거]

- 하나의 토픽에 하나 이상의 직접 근거를
  evidence_records 배열로 기록한다.

- 근거 하나로 충분하면 하나만 기록한다.

- 여러 근거가 서로 보완하는 경우
  일반적으로 2~3개의 근거를 기록한다.

- 같은 근거를 반복하지 않는다.

- 근거 개수를 채우기 위해 관련 없는 문장을
  추가하지 않는다.

- 각 evidence_quote는 해당 evidence_source의
  연속된 원문을 정확히 복사한다.

- 서로 떨어진 원문을 임의로 합치지 않는다.

- description, 직접 Wikipedia 문단,
  도서 목차만 직접 근거로 허용한다.

- 도서 목차는 논의 범위의 근거로만 사용한다.

- 토픽이 여러 근거를 종합하여 추론된 경우
  evidence_level을 inferred로 표시한다.

- 단순히 관련 단어가 등장한다는 이유만으로
  explicit으로 표시하지 않는다.

- 참고 자료는 직접 근거로 사용하지 않는다.


[최종 출력 형식]

{
  "content_id": 123,
  "topics": [
    {
      "name": "구체적인 의미 토픽",
      "type": "theme",
      "context": "작품 내 구체적인 상황",
      "source_keywords": [1, 3],
      "anchor_concepts": ["관련 검색어"],
      "evidence_records": [
        {
          "evidence_source": "description",
          "evidence_quote": "직접 근거 원문",
          "evidence": "토픽과 원문 근거의 연결 이유"
        }
      ],
      "evidence_level": "inferred",
      "confidence": "high"
    }
  ]
}

- 위 형식의 JSON 객체 하나만 반환한다.
- 기존 최상위 evidence_quote, evidence_source,
  evidence 필드는 사용하지 않는다.
- type은 theme, social_issue,
  human_experience 중 하나이다.
- evidence_level은 explicit 또는 inferred이다.
- confidence는 high 또는 medium이다.
- source_keywords, anchor_concepts,
  evidence_records는 배열이다.
- content_id는 입력값을 그대로 반환한다.
- Markdown이나 추가 설명은 출력하지 않는다.

""".strip()


SYSTEM_PROMPT = (
    V3_SYSTEM_PROMPT + "\n\n" + V31_POLICY
)


USER_PROMPT_TEMPLATE = (
    "입력 자료 전체를 종합하여 독립적인 의미 토픽을 "
    "발견해줘. 토픽별 맥락, 원문 근거, "
    "기존 키워드 번호와 보조 검색어를 반환해줘.\n"
    "{input_json}"
)


def prepare_input(content, keyword_candidates):

    # 기존 V3의 원문 전처리 및 입력 검증 재사용
    prepared = prepare_v3_input({
        **content,
        "source_keyword_candidates": [],
    })

    prepared["source_keyword_candidates"] = (
        keyword_candidates
    )

    prepared["task"] = "semantic_expansion_v31"

    prepared["input_schema_version"] = (
        INPUT_SCHEMA_VERSION
    )

    return prepared