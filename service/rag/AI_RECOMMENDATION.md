# AI Recommendation

기존 그래프의 탐색 후보가 부족한 경우 LLM을 활용하여
새로운 작품으로 탐색을 확장하는 기능이다.

## 활성화

기존 서비스 실행 환경에 다음 환경변수를 설정한다.

`AI_RECOMMENDATION_ENABLED=true`

기존 LLM API 및 DB 연결 설정을 재사용한다.
별도의 DB 마이그레이션은 필요하지 않다.

## API

- Endpoint: `POST /api/ai-recommendation`
- 요청 형식: 기존 `ExploreRequest`와 동일
- 요청 필드: `path`, `visited_node_keys`, `personalization_level`
- 개인화 사용자 식별은 기존 서비스 방식을 재사용한다.

### 응답 상태

| 상태 | 설명 |
|---|---|
| `ok` | 추천 성공 |
| `unavailable` | 검증된 추천 작품 없음 |
| `not_offered` | 추천 제공 조건 미충족 |

### 주요 응답 필드

- `recommendation.content`: 추천 작품 정보
- `recommendation.reason`: 추천 이유
- `recommendation.source`: AI 추천 구분
- `recommendation.start_new_exploration`: 새 탐색 시작 여부
- `recommendation.prompt_version`: 프롬프트 버전
- `cache_hit`: 캐시 사용 여부

## 추천 정책

- 기존 탐색 후보가 6개 미만이고 최대 탐색 깊이에
  도달하지 않은 경우에만 제공한다.
- 현재 탐색 경로와 개인화 정보를 활용한다.
- 영화와 드라마를 대상으로 최대 3개 후보를 생성한다.
- 작품명, 유형, 공개 연도를 기준으로 DB에서 검증한다.
- 연도 오차는 ±1년까지 허용하며 모호한 작품은 제외한다.
- 기존 탐색 작품 및 후보와 중복되지 않는 작품 1개를 반환한다.
- 동일한 문맥 및 선호도의 생성 결과를 10분간 캐싱한다.

## 프론트엔드 연동

1. 제공 조건을 만족하면 별도의 AI 추천 노드를 표시한다.
2. AI 추천 노드 클릭 시 API를 호출한다.
3. 추천 작품과 추천 이유를 표시한다.
4. 작품 선택 시 해당 작품에서 새로운 탐색을 시작한다.

AI 추천은 기존 그래프 관계 및 탐색 경로에 추가하지 않는다.
추천 실패나 API 오류 시에도 기존 탐색 기능은 유지한다.

## 관련 파일

- `service/backend/ai_recommendation.py`: API 및 캐시 관리
- `service/rag/ai_recommendation.py`: 추천 생성 및 작품 검증
- `service/rag/ai_recommendation_prompt.py`: 프롬프트 관리

프롬프트 내용 변경 시 프롬프트 버전도 함께 갱신한다.
