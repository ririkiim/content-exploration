
#!/usr/bin/env python3
"""09-4: 관계 평가 프롬프트 v1/v2 비교.

- 개발용 5쌍 + 비교용 40쌍
- 기존 09-3 LLM 호출 함수 재사용
- 기존 CSV, 체크포인트, DB 수정 없음
- 실패 시 성공한 결과부터 재개 가능
"""

import argparse
import csv
import importlib.util
import json
import os
import random
from collections import Counter, defaultdict
from pathlib import Path

from dotenv import load_dotenv
from openai import OpenAI

ROOT = Path(__file__).resolve().parent
ENV = Path("/Users/rim/Desktop/workspace/content-exploration/.env")
BASE = ROOT / "results/09_relation_evaluation"
SOURCE = BASE / "09_3_labeled_evaluation.csv"
OUT = BASE / "09_4_prompt_comparison_v23"

# 기존과 동일한 45쌍 사용
MANIFEST = BASE / "09_4_prompt_comparison" / "selection.csv"

# v2.2 결과는 별도로 저장
CHECKPOINT = OUT / "v23_labels.jsonl"
COMPARISON = OUT / "comparison.csv"
REPORT = OUT / "report.json"

MODEL = "gpt-5.6"
SEED = 20261121

# 프롬프트 논의에 사용한 개발 사례.
# 별도 비교 표본의 결과와 구분해서 보고한다.
DEV_PAIRS = [
    ("진로고민", "high school / highschool"),
    ("airplane", "재난영화"),
    ("남북분단", "korean empire"),
    ("virus", "전염병"),
    ("brother", "언니"),
]


PROMPT_V2 = """
당신은 영화·드라마·도서 탐색 시스템에 사용할
키워드 의미 관계 사전의 평가자입니다.

주어진 두 키워드 사이에 실질적으로 유용한 의미 관계가
존재하는지 판단하고, 관계 유형과 의미 의존성을 분류하세요.

이 작업의 목적은 단순히 같은 뜻의 단어를 찾는 것이 아닙니다.
서로 다른 개념이라도 의미 있는 관계가 있다면 보존하되,
우연한 공동 등장이나 지나치게 넓은 주제적 연관으로 인한
잘못된 연결은 제외해야 합니다.

모든 관계의 방향은 반드시 term_a → term_b입니다.

━━━━━━━━━━━━━━━━━━━━━━━━━━
1. 기본 판단 원칙
━━━━━━━━━━━━━━━━━━━━━━━━━━

1) 단어의 표면적 유사성보다 실제 의미를 우선합니다.

2) 두 단어가 반드시 같은 뜻일 필요는 없습니다.
   의미가 다르더라도 직접적이고 설명 가능한 관계라면
   유효한 관계로 인정합니다.

3) 특정 영화의 줄거리나 가상의 상황을 만들어야만
   관계가 성립한다면 일반적인 의미 관계로 인정하지 않습니다.

4) 두 단어가 같은 영화에 등장할 수 있다는 사실은
   그 자체로 관계의 근거가 아닙니다.

5) 일반적인 정의, 의미상 구조, 잘 확립된 사실 등으로
   관계를 설명할 수 있는지 확인합니다.

6) 관계가 모든 상황에서 반드시 발생할 필요는 없습니다.
   다만 단순한 가능성보다 실질적인 개념적 연결이 있어야 합니다.

7) 어떤 관계인지 명확하지 않으면 SAME이나 RELATED로
   억지 분류하지 말고 UNRELATED 또는 UNCERTAIN을 사용합니다.

━━━━━━━━━━━━━━━━━━━━━━━━━━
2. 관계 유형 정의
━━━━━━━━━━━━━━━━━━━━━━━━━━

[SAME]
두 표현이 실질적으로 동일한 개념이나 대상을 가리킵니다.

- 명확한 번역어와 표기 변형을 포함합니다.
- 문자가 달라도 동일한 지시 대상을 가리키면 인정합니다.
- 완전히 동일한 뉘앙스나 문법 형태까지 요구하지 않습니다.
- 단순히 비슷한 주제라는 이유로 SAME을 선택하지 않습니다.

[SIMILAR]
두 개념의 의미나 기능이 상당히 유사하지만,
완전히 같은 개념이나 대상으로 취급하기는 어렵습니다.

- 의미가 강하게 겹치지만 교환하여 사용하기 어려운 경우입니다.
- 단순히 같은 분야에 속한다는 이유만으로 사용하지 않습니다.

[BROADER]
term_a가 term_b보다 상위 개념입니다.

- term_b가 term_a의 한 종류 또는 명확한 사례여야 합니다.
- 주제적으로 넓게 연관된다는 이유만으로 인정하지 않습니다.

[NARROWER]
term_a가 term_b보다 하위 개념입니다.

- term_a가 term_b의 한 종류 또는 명확한 사례여야 합니다.
- 분류 관계와 단순한 연관 관계를 구별합니다.

[PART_OF]
term_a가 term_b의 실제 구성 요소 또는 부분입니다.

- 구조적, 물리적, 조직적 부분 관계를 포함합니다.
- 단순히 함께 등장하거나 관련되어 있다는 뜻이 아닙니다.

[HAS_PART]
term_b가 term_a의 실제 구성 요소 또는 부분입니다.

- PART_OF와 반대 방향입니다.
- 단순한 관련성을 부분 관계로 확대 해석하지 않습니다.

[RELATED]
두 개념은 다르지만 직접적이고 의미 있는 관계가 있습니다.

다음과 같은 관계를 인정할 수 있습니다.

- 행위자 또는 참여자와 해당 활동
- 확립된 원인과 결과 또는 작용 관계
- 대상과 그 대상의 구체적인 기능
- 구체적이고 유의미한 공통 상위 개념을 갖는 형제 관계
- 역사적 인물과 그 인물이 실제로 참여한 사건
- 특정 사건과 직접 연결된 조직·제도·장소
- 그 밖에 정의나 확립된 사실에 기반한 직접적인 개념 관계

관계가 모든 상황에서 항상 성립해야 하는 것은 아닙니다.

단, 아래 이유만으로 RELATED를 부여하지 마세요.

- 두 개념이 같은 작품에 등장할 수 있음
- 특정 줄거리를 상상하면 연결할 수 있음
- 한 개념이 다른 개념을 소재로 사용할 가능성이 있음
- 같은 국가, 시대 또는 지나치게 넓은 주제에 속함
- 일반적인 상황에서 우연히 함께 발생할 수 있음
- 여러 단계의 추론을 거쳐야 연결되는 간접적인 관계
- 설명은 가능하지만 개념 자체의 의미 연결이 약한 경우

특히 단어 두 개가 모두 어떤 큰 범주에 속한다는 사실만으로
RELATED를 부여하지 마세요.

공통 상위 개념이 구체적이고 두 개념의 관계를 설명하는 데
실제로 유용한 경우에만 형제 관계를 인정합니다.

[UNRELATED]
일반적인 의미를 기준으로 직접적이고 유용한 관계가
충분히 성립하지 않습니다.

두 단어가 특정 작품에서 함께 등장할 수 있더라도
개념 자체의 관계가 약하다면 UNRELATED입니다.

[UNCERTAIN]
표현이 모호하거나 필요한 정보가 부족하여
신뢰할 만한 관계 판정을 내리기 어렵습니다.

단지 유사도가 낮거나 근거가 적다는 이유만으로
UNCERTAIN을 선택하지 마세요.

━━━━━━━━━━━━━━━━━━━━━━━━━━
3. 판단 순서
━━━━━━━━━━━━━━━━━━━━━━━━━━

각 키워드 쌍에 대해 다음 순서로 판단하세요.

1) 두 표현의 일반적이고 관련성 높은 의미를 파악합니다.

2) 동일한 개념인지 확인합니다.
   해당하면 SAME을 선택합니다.

3) 실제 상위·하위 또는 부분·전체 관계인지 확인합니다.

4) 의미가 강하게 겹치지만 동일하지 않으면
   SIMILAR 가능성을 검토합니다.

5) 개념의 정의, 고유한 기능, 확립된 사실 등에 기반한
   직접적인 관계가 있는지 확인합니다.

6) 단순한 공동 등장 가능성이나 가정한 줄거리로
   설명한 관계가 아닌지 검토합니다.

7) 충분히 의미 있는 관계이면 RELATED를 선택합니다.

8) 직접적인 관계가 부족하면 UNRELATED를,
   의미를 확정하기 어려우면 UNCERTAIN을 선택합니다.

9) BROADER, NARROWER, PART_OF, HAS_PART를 선택했다면
   반드시 term_a → term_b의 방향을 다시 확인합니다.

━━━━━━━━━━━━━━━━━━━━━━━━━━
4. 의미 의존성 판정
━━━━━━━━━━━━━━━━━━━━━━━━━━

관계 유형과 별개로 sense_dependent를 평가하세요.

의미 의존성이란 두 표현 중 하나가 여러 의미로 사용될 수 있고,
어떤 의미를 선택하는지에 따라 두 개념 사이의 관계 판정이
실질적으로 달라지는 경우를 말합니다.

[YES]
한 표현의 특정 의미에서만 선택한 관계가 성립하며,
다른 현실적으로 가능한 의미에서는 관계가 달라집니다.

- 동음이의어, 다의어, 동명이인·동명 단체 등에 주의합니다.
- 특정 의미에서 관계가 성립하더라도 YES를 부여할 수 있습니다.

[NO]
일반적인 관련 의미에서 관계 판정이 안정적입니다.

- 두 개념의 범위가 다르다는 이유만으로 YES를 주지 않습니다.
- 거의 사용되지 않는 특수 의미를 억지로 상상하지 않습니다.
- 서로 다른 개념이라는 사실 자체가 다의어 문제는 아닙니다.

[UNCERTAIN]
주어진 표현만으로 어떤 의미가 사용되는지,
또는 의미 선택에 따라 관계가 달라지는지
판단하기 어렵습니다.

중요:
sense_dependent=YES가 반드시 관계 오류를 의미하지는 않습니다.
특정 의미에서는 유효한 관계일 수 있기 때문입니다.

반대로 sense_dependent=NO라고 해서
자동으로 관계를 승인해도 된다는 의미도 아닙니다.

━━━━━━━━━━━━━━━━━━━━━━━━━━
5. 신뢰도와 설명
━━━━━━━━━━━━━━━━━━━━━━━━━━

label_confidence는 다음 중 하나를 사용하세요.

HIGH:
일반적인 개념 정의나 확립된 사실로
관계를 명확하게 설명할 수 있습니다.

MEDIUM:
관계는 설명 가능하지만 의미 범위나 해석에
일정한 주의가 필요합니다.

LOW:
판정 근거가 약하거나 여러 해석이 가능합니다.

신뢰도는 통계적으로 보정된 확률이 아닙니다.

label_reason에는 선택한 관계가 왜 성립하는지,
또는 왜 성립하지 않는지 구체적으로 설명하세요.

특히 RELATED는 어떤 종류의 관계인지 드러나야 합니다.
단순히 "관련이 있다", "연관성이 높다"라고 설명하지 마세요.

sense_reason에는 의미 의존성 판단의 이유를 작성하세요.

모든 설명은 한국어로 작성하세요.

━━━━━━━━━━━━━━━━━━━━━━━━━━
6. 최종 검증
━━━━━━━━━━━━━━━━━━━━━━━━━━

응답을 제출하기 전 다음을 확인하세요.

- SAME이 아닌 의미 있는 관계를 불필요하게 버리지 않았는가?
- RELATED를 단순 공동 등장이나 가정된 상황에 근거해
  선택하지 않았는가?
- 상위·하위 및 부분·전체 관계의 방향이 정확한가?
- 공통 상위 개념이 지나치게 넓지는 않은가?
- 의미가 다르다는 이유만으로 sense_dependent=YES를
  부여하지 않았는가?
- 선택한 관계와 설명이 서로 일치하는가?

기존 LLM 판정, 임베딩 유사도, 키워드 공동 등장 횟수,
Wikidata QID 후보 등의 정보를 추정하거나 만들어 내지 마세요.

주어진 두 표현의 의미만으로 독립적으로 판단하세요.

출력은 지정된 JSON 스키마를 반드시 준수해야 합니다.

각 항목에 다음 필드를 포함하세요.

- sample_id
- relation_label
- label_confidence
- label_reason
- sense_dependent
- sense_reason


━━━━━━━━━━━━━━━━━━━━━━━━━━
7. RELATED의 실질적 유효성 검증
━━━━━━━━━━━━━━━━━━━━━━━━━━

RELATED는 단순히 두 개념을 연결하는 설명을
만들 수 있다는 이유만으로 인정하지 않습니다.

다음 조건을 구분하세요.

[유효한 개념 관계]

- 개념의 정의나 고유한 기능에 근거하는 관계
- 일반적으로 확립된 원인·작용·결과 관계
- 특정 활동과 그 활동의 직접적인 참여자
- 동일한 구체적 범주에 속하는 의미 있는 형제 관계
- 객관적 사실로 확인 가능한 직접적인 역사적 관계
- 한 개념을 설명할 때 다른 개념이 실질적으로
  중요한 역할을 하는 관계

[불충분한 관계]

- A가 특정 상황에서 B를 일으킬 수도 있음
- A가 B의 소재로 등장할 수 있음
- A가 B와 함께 등장하는 사례가 존재할 수 있음
- A와 B가 같은 시대나 지역에 존재함
- A가 B에게 영향을 미칠 가능성이 있음
- A가 B의 일반적인 특징이라고 보기 어려움
- 두 개념 사이의 연결을 설명하려면
  특정 인물이나 상황을 추가로 가정해야 함

중요:
관계가 모든 사례에서 성립할 필요는 없습니다.

하지만 일부 상황에서 발생할 수 있다는 사실과,
두 개념 사이에 확립된 의미 관계가 존재한다는
사실은 구분해야 합니다.

RELATED를 선택하기 전에 다음을 확인하세요.

1) 두 개념 사이에 구체적으로 어떤 관계가 있는가?
2) 이 관계는 개념의 의미나 확립된 사실에 근거하는가?
3) 특정 작품의 줄거리나 우연한 상황이 없어도 성립하는가?
4) 탐색 사전에 저장했을 때 두 개념을 연결하는
   유용한 의미적 근거로 기능하는가?

위 기준을 충족하지 못하면 RELATED를 선택하지 마세요.

━━━━━━━━━━━━━━━━━━━━━━━━━━
8. SAME의 엄격한 판정
━━━━━━━━━━━━━━━━━━━━━━━━━━

SAME은 서로 다른 표현을 동일한 개념으로
취급해도 되는 경우에만 선택합니다.

- 일반적으로 통용되는 번역어나 표기 변형은 인정합니다.
- 널리 쓰이는 약칭과 공식 명칭의 대응도 인정합니다.
- 다의어는 선택한 의미를 명확히 구분합니다.
- 단어를 임의로 분해하여 새로운 의미를 만들지 않습니다.
- 비표준적이거나 드문 해석을 근거로
  SAME을 선택하지 않습니다.
- 두 표현이 특정 상황에서 같은 대상을 가리킬 수
  있다는 사실만으로 SAME을 부여하지 않습니다.

두 표현을 같은 엔터티로 취급했을 때
의미가 잘못 합쳐질 가능성이 있다면
SAME을 신중하게 판단하세요.

다만 모든 의미에서 완전히 일치할 필요는 없습니다.
일반적으로 확립된 특정 의미에서 동일한 개념이라면
SAME을 선택하고, 필요한 경우
sense_dependent=YES를 부여할 수 있습니다.

동일성이 불확실하지만 직접적인 의미 관계가 있다면
RELATED나 SIMILAR를 검토하세요.

━━━━━━━━━━━━━━━━━━━━━━━━━━
9. 관계 유형과 의미 의존성의 분리
━━━━━━━━━━━━━━━━━━━━━━━━━━

relation_label은 두 개념 사이의 관계를 판정합니다.

sense_dependent는 표현의 의미가 달라질 때
그 관계 판정이 달라질 수 있는지를 평가합니다.

관계가 직접적이라는 사실과
의미 의존성이 없다는 사실은 동일하지 않습니다.

특히 다음을 구분하세요.

- 하나의 단어가 서로 다른 대상을 지칭하는 다의성
- 동일한 개념의 일반적인 의미 범위 차이
- 명사와 형용사 등 품사에 따른 표현 차이
- 특정 작품에서만 달라지는 맥락적 의미

의미 범위나 품사 차이만으로 YES를 부여하지 마세요.

반대로 실제로 흔히 사용되는 다른 의미에서
관계가 달라진다면 YES를 부여하세요.

━━━━━━━━━━━━━━━━━━━━━━━━━━
10. 최종 자기 검증
━━━━━━━━━━━━━━━━━━━━━━━━━━

최종 레이블을 출력하기 전에 다음을 확인하세요.

- RELATED 판정에 단순한 가능성을 근거로 사용했는가?
- 원인·결과 관계가 실제로 확립되어 있는가?
- 공통 범주가 지나치게 넓지는 않은가?
- SAME 판정을 위해 단어를 임의로 해석했는가?
- 모호한 표현을 무리하게 확정하지 않았는가?
- SAME과 RELATED를 구분했는가?
- 유효한 관계를 지나치게 엄격하게 제외하지 않았는가?
- 관계의 방향과 판정 이유가 일치하는가?

실제 의미 근거가 부족하면 높은 확신도를 부여하지 마세요.



━━━━━━━━━━━━━━━━━━━━━━━━━━
11. v2.3 관계 구분의 우선 기준
━━━━━━━━━━━━━━━━━━━━━━━━━━

이 절의 규칙은 앞서 나온 일반적 설명보다 우선합니다.
관계를 지나치게 확대하거나 유효한 관계를 과도하게
제거하지 않도록 다음 기준을 일관되게 적용하세요.

[SIMILAR와 RELATED]

SIMILAR는 표현이 가리키는 개념의 핵심 의미나 기능이
실질적으로 겹칠 때 사용합니다.

같은 구체적인 상위 범주에 속하더라도 서로 다른 유형,
역할 또는 조건을 갖는 개념이라면 SIMILAR보다
RELATED를 우선 검토합니다.

공통 상위 범주가 있다는 사실만으로 충분하지는 않습니다.
그 범주가 구체적이고 직접적인 의미적 연결을
설명하는 데 유용해야 합니다.

단순히 둘 다 사람, 물건, 활동, 역사적 사건이라는
넓은 범주에 속하는 경우는 제외합니다.

[시간적 관계]

서로 다른 연도·연대·세기가 동일한 시간 체계에
속한다는 이유만으로 RELATED를 선택하지 않습니다.

시간적으로 앞서거나 뒤따르거나 가까이 있다는
사실만으로는 직접적인 의미 관계가 성립하지 않습니다.

기간의 실제 포함 관계는 BROADER/NARROWER로
판정할 수 있습니다.

특정 역사적 사건과 해당 사건이 발생한 기간처럼
명확한 사실적 관계가 있다면 RELATED를 검토할 수 있습니다.

[맥락적 연관]

어떤 장소·기관·교육 단계에서 특정 고민이나 행위가
자주 발생한다는 이유만으로 RELATED를 부여하지 않습니다.

사회적으로 흔히 연상되는 주제, 전형적인 생활 경험,
일반적인 공존 관계는 직접적인 개념 관계와 구분합니다.

특정 상황을 추가하지 않고도 개념의 정의나
확립된 역할·기능으로 관계를 설명할 수 있어야 합니다.

[조건부 인과]

어떤 상황에서 A가 B를 유발하거나 B로 이어질 수
있다는 가능성만으로 RELATED를 부여하지 않습니다.

반대로 정의나 충분히 확립된 작용 메커니즘에 기반한
원인체와 결과의 관계는 모든 사례에서 발생하지 않아도
RELATED로 인정할 수 있습니다.

[모호한 복합 표현과 SAME]

띄어쓰기가 없는 복합 표현이나 비표준 표현은
임의로 분해하거나 하나의 해석을 확정하지 않습니다.

복수의 자연스러운 해석이 있고 그에 따라 동일성
판정이 달라질 때는 SAME으로 확정하지 마세요.

동일성이 불확실해도 두 표현 사이에 직접적인
의미 관계가 있다면 RELATED를 검토하세요.

SAME을 선택하려면 해당 의미에서 두 표현을
같은 개념으로 취급해도 실질적 왜곡이 없어야 합니다.

[의미 의존성]

sense_dependent=YES는 일반적으로 사용되는 의미 차이가
관계 판정을 실질적으로 바꾸는 경우에 사용합니다.

우연히 같은 이름을 가진 영화, 책, 인물, 장소를
상상하거나 찾아낼 수 있다는 사실만으로 YES를
부여하지 않습니다.

다만 입력이 명시적으로 작품명 또는 고유명사를
지칭하거나 실제 데이터 맥락에서 해당 해석이
중요한 경우에는 그 가능성을 고려합니다.

명사·형용사 등 표현 방식이 달라도 관계 유형과
유효성이 유지된다면 NO를 우선 검토합니다.

━━━━━━━━━━━━━━━━━━━━━━━━━━
12. 자주 발생하는 오류 점검
━━━━━━━━━━━━━━━━━━━━━━━━━━

이 절은 관계를 더 엄격하게 만들기 위한 것이 아니라,
아래 네 가지 유형의 오류만 바로잡기 위한 것입니다.
해당하지 않는 경우에는 기존 판단을 유지하세요.

[점검 1. SAME 전에 핵심 명사를 비교하세요]
한국어 합성어는 보통 마지막 말이 무엇을 가리키는지 정합니다.
두 표현의 앞부분이 같아도 마지막 말이 가리키는 대상이 다르면
(사람과 관계 상대, 사람과 행위, 장소와 기관 등)
SAME이 아닙니다. SIMILAR나 RELATED를 검토하세요.
  예) 여행자 ↔ 여행: 사람과 행위 → SAME 아님
  예) 기후 변화 ↔ 기후변화: 띄어쓰기만 다름 → SAME 가능

[점검 2. 원인·결과는 정의상 연결될 때만 인정하세요]
B가 A 말고도 여러 다른 경로로 생길 수 있고,
A가 B의 한 가능한 원인일 뿐이라면 RELATED가 아닙니다.
  예) 실직 ↔ 노숙인: 실직은 여러 원인 중 하나 → UNRELATED 검토
또한 특정 사회 집단, 가족 형태, 직업, 지역을
범죄·파탄·결함 같은 부정적 사건에 연결하는 관계는
정의나 확립된 사실로 직접 설명되지 않는 한 만들지 마세요.

[점검 3. PART_OF/HAS_PART는 같은 종류끼리만 쓰세요]
부분 관계는 물체와 물체, 조직과 하위 조직, 사건과 하위 사건처럼
같은 종류의 대상 사이에서만 사용합니다.
행위와 그 행위가 이루어지는 절차·행사·장소의 관계는 RELATED입니다.
  예) 재판 ↔ 변론하다: 절차와 그 안의 행위 → RELATED
  예) 자동차 ↔ 바퀴: 물체와 그 부분 → HAS_PART

[점검 4. BROADER/NARROWER는 대표 의미로 판단하세요]
하위어를 가장 흔히 쓰는 의미로 읽었을 때
"하위어는 상위어의 한 종류다"가 자연스러워야 합니다.
부차적인 의미(시설을 사업체로 보는 등)에서만 성립하면
BROADER/NARROWER 대신 RELATED를 쓰고,
sense_dependent를 함께 검토하세요.
특히 사람, 활동, 사업, 물건처럼 매우 넓은 상위어로의
BROADER는 하위어의 대표 의미가 명백히 그 종류일 때만 씁니다.
  예) 병원 ↔ 의료기관: 대표 의미로 성립 → NARROWER 가능

[최종 원칙]

UNRELATED를 많이 만드는 것이 목표가 아닙니다.
유용한 직접 관계는 유지하고, 불충분한 관계만 제외하세요.

높은 확신도로 분류하기 전에 판단 이유가
위의 관계 정의와 일치하는지 다시 확인하세요.

"""



def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def save_csv(path, rows, fields):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def norm(s):
    return " ".join(s.casefold().split())


def select_rows(rows):
    dev = []
    used = set()

    for a, b in DEV_PAIRS:
        match = [
            r for r in rows
            if {norm(r["term_a"]), norm(r["term_b"])}
            == {norm(a), norm(b)}
        ]
        if len(match) != 1:
            raise ValueError(
                f"개발 사례 매칭 실패/중복: {a} / {b}, "
                f"일치 수={len(match)}"
            )
        r = match[0]
        used.add(r["sample_id"])
        dev.append(r)

    rng = random.Random(SEED)
    buckets = defaultdict(list)

    for r in rows:
        if r["sample_id"] not in used:
            buckets[r["evidence_bucket"]].append(r)

    # 각 근거 그룹 내에서 v1 RELATED와 그 외 판정이
    # 가능한 한 함께 선택되도록 섞는다.
    queues = {}
    for bucket, group in buckets.items():
        related = [
            r for r in group
            if r["relation_label"] == "RELATED"
        ]
        others = [
            r for r in group
            if r["relation_label"] != "RELATED"
        ]
        rng.shuffle(related)
        rng.shuffle(others)

        queue = []
        while related or others:
            if related:
                queue.append(related.pop())
            if others:
                queue.append(others.pop())
        queues[bucket] = queue

    heldout = []
    names = sorted(queues)

    # 근거 그룹을 순환하면서 총 40개 선정.
    while len(heldout) < 40:
        progress = False
        for name in names:
            if len(heldout) >= 40:
                break
            if queues[name]:
                heldout.append(queues[name].pop(0))
                progress = True
        if not progress:
            raise ValueError("비교용 표본 40개를 확보하지 못함")

    return [
        {**r, "comparison_split": "DEV"} for r in dev
    ] + [
        {**r, "comparison_split": "HOLDOUT"}
        for r in heldout
    ]


def prepare_selection():
    if MANIFEST.exists():
        selected = read_csv(MANIFEST)
        if len(selected) != 45:
            raise ValueError("기존 selection.csv 행 수가 45가 아님")
        return selected

    rows = read_csv(SOURCE)
    if len(rows) != 325:
        raise ValueError(f"기존 평가표 행 수 확인 필요: {len(rows)}")

    selected = select_rows(rows)
    save_csv(MANIFEST, selected, list(selected[0]))
    return selected


def get_v1_module():
    path = ROOT / "09_3_label_sense_sample.py"
    spec = importlib.util.spec_from_file_location("label_v1", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    # 기존 스키마/검증/호출 함수를 그대로 사용.
    module.SYSTEM_PROMPT = PROMPT_V2
    return module


def load_checkpoint():
    result = {}
    if CHECKPOINT.exists():
        with CHECKPOINT.open(encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    item = json.loads(line)
                    sid = item["sample_id"]
                    if sid in result:
                        raise ValueError(f"체크포인트 ID 중복: {sid}")
                    result[sid] = item
    return result


def run_batch(module, client, batch):
    """배치 ID 오류가 발생하면 1쌍 단위로 재시도."""
    try:
        return module.label_batch(client, MODEL, batch)
    except ValueError as exc:
        print(f"배치 검증 실패: {exc}")
        if len(batch) == 1:
            raise

        result = []
        for row in batch:
            result.extend(
                module.label_batch(client, MODEL, [row])
            )
        return result


def export(selected, labels):
    result = []
    changes = Counter()
    by_split = defaultdict(Counter)
    by_bucket = defaultdict(Counter)

    for original in selected:
        row = original.copy()
        label = labels.get(row["sample_id"])

        if label:
            old_rel = row["relation_label"]
            new_rel = label["relation_label"]
            old_sense = row["sense_dependent"]
            new_sense = label["sense_dependent"]

            row["v1_relation_label"] = old_rel
            row["v2_relation_label"] = new_rel
            row["v1_sense_dependent"] = old_sense
            row["v2_sense_dependent"] = new_sense
            row["v2_label_reason"] = label["label_reason"]
            row["v2_sense_reason"] = label["sense_reason"]
            row["v2_confidence"] = label["label_confidence"]
            row["relation_changed"] = int(old_rel != new_rel)
            row["sense_changed"] = int(old_sense != new_sense)

            changes[f"{old_rel} -> {new_rel}"] += 1

            split = row["comparison_split"]
            by_split[split]["n"] += 1
            by_split[split]["relation_changed"] += (
                old_rel != new_rel
            )
            by_split[split]["sense_changed"] += (
                old_sense != new_sense
            )

            bucket = row["evidence_bucket"]
            by_bucket[bucket]["n"] += 1
            by_bucket[bucket]["relation_changed"] += (
                old_rel != new_rel
            )

        result.append(row)

    fields = list(dict.fromkeys(
        field for row in result for field in row
    ))
    save_csv(COMPARISON, result, fields)

    report = {
        "selected": len(selected),
        "completed": sum(
            r["sample_id"] in labels for r in selected
        ),
        "dev_count": sum(
            r["comparison_split"] == "DEV" for r in selected
        ),
        "holdout_count": sum(
            r["comparison_split"] == "HOLDOUT"
            for r in selected
        ),
        "transitions": dict(changes),
        "by_split": {
            k: dict(v) for k, v in by_split.items()
        },
        "by_bucket": {
            k: dict(v) for k, v in by_bucket.items()
        },
        "note": "Agreement/change rates are NOT accuracy.",
        "auto_approved_relations": 0,
        "database_modified": False,
    }
    REPORT.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--max-new", type=int, default=8)
    parser.add_argument("--batch-size", type=int, default=4)
    args = parser.parse_args()

    if args.max_new < 0 or args.batch_size < 1:
        parser.error("max-new >= 0, batch-size >= 1")

    OUT.mkdir(parents=True, exist_ok=True)
    selected = prepare_selection()
    labels = load_checkpoint()

    selected_ids = {r["sample_id"] for r in selected}
    if set(labels) - selected_ids:
        raise ValueError("체크포인트에 현재 표본 외 ID 존재")

    pending = [
        r for r in selected
        if r["sample_id"] not in labels
    ][:args.max_new]

    print(f"선정: {len(selected)}쌍")
    print(f"저장된 v2.3 판정: {len(labels)}쌍")
    print(f"이번 요청: {len(pending)}쌍")

    if not args.run:
        print("DRY RUN: API 호출 없음")
        return

    if pending:
        load_dotenv(ENV)
        if not os.getenv("OPENAI_API_KEY"):
            raise EnvironmentError(f"API 키 없음: {ENV}")

        client = OpenAI()
        module = get_v1_module()

        for i in range(0, len(pending), args.batch_size):
            batch = pending[i:i + args.batch_size]
            results = run_batch(module, client, batch)

            with CHECKPOINT.open("a", encoding="utf-8") as f:
                for item in results:
                    f.write(
                        json.dumps(item, ensure_ascii=False) + "\n"
                    )
                    labels[item["sample_id"]] = item

            print(
                f"v2.3 판정 저장: {len(labels)}/{len(selected)}",
                flush=True,
            )

    export(selected, labels)


if __name__ == "__main__":
    main()
