# 관계 기반 탐색 개인화 모듈

기준: 2026-11-29 / `personalization-v2`

관계 기반 후보 생성은 유지하고, 통합 후보에 사용자 선호를 반영한 재랭킹 및 관계 다양성 기반 최종 선정을 수행한다. 구조화 관계 Provider와 실제 DB 연동 및 회귀 테스트를 완료했다. 개념·토픽·맥락 Provider를 포함한 전체 엔진 연동은 후속 작업이다.

## 1. 파일 구성

| 경로 | 역할 |
|---|---|
| `config.py` | 후보 수, hop, 반감기, 개인화 가중치 설정 |
| `db.py` | 통합 DB 연결 설정, canonical ID 해석 |
| `storage/user_preference.py` | 사용자 및 초기/저장 선호 관리 |
| `storage/user_interaction.py` | 행동 기록, 세션, 최신 피드백 조회 |
| `profiles/preference_profile.py` | 저장 선호 프로필 |
| `profiles/interaction_to_preference.py` | 행동 기반 관심도, 탐색 경로 |
| `profiles/unified_preference_profile.py` | 저장 선호·행동·특성·경로 통합 |
| `features/preference_feature_mapping.py` | DB 특성 배치 조회 및 행동 신호 일반화 |
| `ranking/personalized_ranking.py` | 후보 특성 조회 및 재랭킹 |
| `ranking/candidate_selection.py` | 관계 다양성 기반 최종 선정 |
| `sql/` | 기존 사용자 관련 테이블 DDL |
| `tests/` | 단위 테스트 및 실제 DB 통합 테스트 |

기존 최상위 Python 파일은 호환용 import 경로로 유지한다. 새 코드는 위 하위 패키지 경로 사용을 권장한다. 기존 사용자 테이블 DDL은 변경하지 않았다.

## 2. DB 및 행동 기록

`.env`의 `DATABASE_URL`, `INTEGRATED_DATABASE_NAME`을 사용한다. 현재 로컬 통합 DB는 `content_exploration_shared_20261128`이다. `db.py`는 명시적 연결의 DB 이름이 통합 DB와 일치하는지 검사하고, localhost는 127.0.0.1로 해석한다. 배포 환경의 연결 설정은 별도 검토한다.

| 테이블 | 용도 |
|---|---|
| public.user_profile | external_user_key 기반 사용자 식별 |
| public.user_preference | 초기 선호 및 저장된 선호 |
| public.user_interaction | 노출·선택·조회·좋아요·싫어요 이력 |

행동 대상은 entity 또는 content이다. session_id, parent_event_id, source_content_id, selected_entity_id를 이용해 탐색 맥락을 기록한다. 인물 ID는 저장 및 조회 시 canonical ID로 해석한다. 직접 concept/topic 행동 기록은 현 DDL에서 지원하지 않는다. 후보 특성으로 concept/topic을 사용하는 것과 직접 행동 저장은 구분한다.

## 3. 선호 모델

초기/저장 선호 유형: content_type, genre, topic, keyword, entity_type, exploration_style. 장르는 movie/tv 범위로 구분한다. 탐색 성향은 creator, performer, context, theme으로 분류한다.

| 행동 | 가중치 | 정책 |
|---|---:|---|
| impression | 0 | 직접 관심도 가산 없음 |
| select | +0.3 | 누적 및 시간 감쇠 |
| view | +0.1 | 누적 및 시간 감쇠 |
| like | +1 | 최신 피드백으로 갱신, 비감쇠 |
| dislike | -1 | 최신 피드백으로 갱신, 비감쇠 |

암묵적 관심도는 `min(0.6, sum(weight * 0.5 ** (elapsed_days / 30)))`으로 계산한다. 동일 세션·탐색 맥락·대상·행동 유형의 중복 신호는 최신 기록만 사용한다. 30일 후 선택 신호 0.3은 0.15가 된다.

좋아요/싫어요는 이력을 보존하되 대상별 최신 피드백만 사용한다. 좋아요 후 싫어요를 누르면 +1에서 -1로 대체되며 합산하지 않는다. 직접 명시적 피드백은 같은 대상의 암묵적 관심도보다 우선한다. 주의: 이 비감쇠 정책은 행동 로그의 like/dislike에 대한 것이다. `preference_profile.py`의 저장 선호 effective_weight는 updated_at 기반 감쇠를 계산한다. 초기 명시적 설정까지 비감쇠할지는 별도 정책 검토 대상이다.

## 4. 특성 매핑

| 특성 | 데이터 출처 | 행동 일반화 가중치 |
|---|---|---:|
| content_type | serving_v1.content | .15 |
| genre | public.content_entity + entity (검증된 장르) | .25 |
| topic | serving_v1.topic (활성 릴리스) | .30 |
| keyword | serving_v1.content_concept (general_traversal_eligible) | .10 |
| entity_type | serving_v1.entity | .15 |
| exploration_style | 관계 역할 매핑 | .20 |

위 값은 행동 특성 신호 생성용이며 최종 재랭킹의 직접 가중치가 아니다. 토픽 confidence는 high=1, medium=.7, low=.4, inferred 근거는 추가 .7 계수를 사용한다. 특성 일반화는 상한을 적용한다(`CONTENT_FEATURE_CAP=.6`, `IMPLICIT_FEATURE_CAP=.3`, `MAX_FEATURE_SCORE=1`). 역할 매핑 예: author/director/screenwriter/original_author→creator, cast→performer, original_story/represents_work→context, genre→theme.

후보 특성은 배치 조회하며 개별 후보마다 DB 쿼리를 실행하지 않는다. 후보 entity는 canonical ID여야 한다. concept/topic 노드는 전달된 label을 사용한다. GENRE 엔티티의 매체별 선호 매핑에는 `source_content_type`이 필요하다. 개념/토픽 명칭과 관계 역할의 표준화는 통합 엔진에서 확인해야 한다. era 노드는 현재 후보 특성 로더의 지원 kind에 포함되지 않는다.

## 5. 통합 프로필 및 재랭킹

`build_unified_preference_profile(external_user_key)`는 initial_preferences, behavioral_preferences, exploration_history, feature_signals, metadata 등을 반환한다. 저장 선호와 행동 특성은 동일 기준 시각으로 계산한다.

동일 특성 키(type, value, content scope)의 우선순위: 저장 명시적 선호 > 현재 행동 기반 특성 신호 > 저장 암묵적 선호. 매체 범위가 일치하는 선호를 먼저 찾고 없으면 범위 없는 선호를 사용한다.

후보의 매칭된 특성 값을 유형별 평균한 후 유형 평균을 다시 평균하여 P를 계산한다. 매칭이 없으면 P=0이다. 직접 대상 관심도가 존재하면 일반화 특성 평균보다 우선한다(직접 암묵적 관심도도 포함). 직접 싫어요는 P=-1이다.

```text
base    : 통합 엔진이 보정한 기본 탐색 점수 [0,1]
P       : 사용자 선호 점수 [-1,1]
alpha   : 0.2 (초기 실험값)
ranking : base + alpha * P
final   : max(0, min(1, ranking))
```

실제 정렬과 최종 선정은 `score.ranking`을 사용한다. `score.final`은 표시용 제한 점수로, 포화될 수 있다. `ranking`은 기본 alpha에서 [-.2,1.2] 범위를 갖는다. 동점은 base 내림차순, node.key 오름차순으로 결정한다. 신규 사용자 또는 매칭 선호가 없는 후보는 ranking=base이다. 점수는 DB에 적재하지 않는다.

| base | P | ranking | final |
|---:|---:|---:|---:|
| .90 | 1 | 1.10 | 1.00 |
| .86 | 1 | 1.06 | 1.00 |
| .90 | 0 | .90 | .90 |
| .90 | -1 | .70 | .70 |

싫어요는 점수 하향 정책이지 절대 제외 조건은 아니다.

## 6. 통합 엔진 연동

권장 순서: Provider별 후보 생성 → canonical 중복 제거 및 근거 병합 → Provider 간 기본 점수 보정 → 통합 후보 최대 15개 → 특성 조회 및 통합 프로필 생성 → 개인화 재랭킹 → 최종 최대 5개.

초기 Provider 상한은 관계별 10개(콘텐츠→배우 5명)이다. 통합 후보 선정은 팀원 엔진의 책임이며 개인화 함수는 15개 초과 입력을 거부한다. 통합 단계에서 다양성을 고려하되 최종 50% 제한을 미리 강제하여 후보를 불필요하게 제거하지 않는다.

```python
from service.personalization.profiles.unified_preference_profile import (
    build_unified_preference_profile,
)
from service.personalization.ranking.personalized_ranking import (
    load_candidate_features, rerank_candidates,
)
from service.personalization.ranking.candidate_selection import select_candidates

# integrated_candidates: 검증·중복 제거·점수 보정 완료, 최대 15개
# 각 후보의 score.base는 필수 (0~1)
profile = build_unified_preference_profile(external_user_key)
features = load_candidate_features(integrated_candidates)
ranked = rerank_candidates(integrated_candidates, profile, features)
final_candidates = select_candidates(ranked, limit=5)
```

입력 후보 예시(형식 설명용, 실제 관계 근거는 Provider 반환값 유지):

```python
candidate = {
    'node': {'key': 'content:86292', 'kind': 'content',
             'id': 86292, 'label': '채식주의자', 'content_type': 'book'},
    'score': {'base': 0.90, 'features': {'primary_role': 'author'}},
    'relations': [{'role': 'author'}],
    'diversity_group': 'author',
}
```

`node.key`는 유일해야 하며 entity는 대표 ID를 사용한다. `relations`에는 실제 관계 및 근거를 유지한다. 통합 엔진은 Provider별 관계 유형을 일관된 `diversity_group`으로 지정할 수 있다. 없으면 `score.features.primary_role`을 사용한다. 기본 점수 없이 raw만 전달하면 오류가 발생한다. 통합 테스트에서 raw를 base로 복사한 것은 단일 Provider 테스트용이며 실제 다중 Provider 보정 방식이 아니다.

### 최종 다양성 선정

목표 수는 min(5, 후보 수). 관계 그룹별 상한은 max(1, floor(목표 수 * .5))이다. 미대표 그룹을 우선 선정하고, 이후 점수순으로 채운다. 상한 내 후보가 소진되면 제한을 완화하고 적게 대표된 그룹을 우선한다. 후보는 지정된 대표 그룹 하나에 집계한다(Provider의 복수 관계 상한 집계와 다름). `selection.rank`, `selection.share_relaxed`, `selection.group_cap`을 반환한다. 반환 순서는 다양성 선정 순서이며 전체 점수 내림차순과 다를 수 있다.

관계가 한 종류뿐인 경우 매체 다양성을 확보하려면 통합 엔진에서 적절한 그룹 지정 또는 별도 정책이 필요하다. 현재 최종 선정 함수가 매체 다양성을 자동 보장하지는 않는다. 개인화 없이 기본 점수만으로 선정하려면 `select_candidates(candidates, score_field='base')`를 사용한다.

## 7. 테스트 및 결과

```powershell
python -m compileall -q .\service\personalization
python -m unittest discover -s service/personalization/tests -v
python -m service.personalization.tests.run_integration_test
```

최종 점수 패치 단위 테스트 13개 통과. 실제 DB 통합 테스트 8개 단계 통과: Cold Start, 초기 선호, 행동 관심도, canonical 저장, 최신 피드백, 시간 감쇠, 재랭킹, 다양성 선정.

통합 테스트는 전용 사용자 `personalization_test_01`의 선호·행동 데이터를 초기화한다. 현재 로컬 ID는 5이며 DB마다 달라질 수 있다. 실행 전 테스트 코드의 ID와 실제 사용자를 일치시키고 안전 검사를 유지한다. 일반 사용자에게 실행하지 않는다.

최종 회귀 테스트: 한강의 적격 관계 17개 → Provider 후보 12개(author 10 / original_author 2) → 최종 5개(도서 3 / 영화 2). 두 관계만으로 5개를 채우기 위해 50% 제한을 완화했다. 직접 싫어요 대상은 .90→.70으로 하락하여 이번 최종 후보에서 제외됐다.

| 측정 항목 | 최종 실행 |
|---|---:|
| 후보 조회 | 59.5ms |
| 후보 특성 조회 | 124.3ms |
| 최종 프로필 생성 | 312.1ms |
| 재랭킹 | 1.271ms |
| 최종 선정 | 1.706ms |
| 전체 통합 테스트 | 2.6577s |

단일 탐색 단계 합산 약 0.499초이며 API 전체 지연이나 동시 사용자 부하를 측정한 값은 아니다.

## 8. 후속 통합 작업

- 개념·토픽·맥락 Provider의 점수 보정 및 공통 노드/관계 계약 확정.
- 모든 Provider를 고려한 확장 가능 여부, 경로 검증 및 중복 제거.
- 통합 후보 15개 제한과 다양성 확보, 개념/토픽/시대 특성 및 행동 기록 정책 검토.
- API 및 UI에서 세션·행동·피드백 연결. 표시 순서는 selection.rank, 실제 점수 비교는 ranking 사용.
- DB 후보가 부족할 때 LLM 보완은 별도 기능으로 구현(자동 verified 관계 적재 금지).
- 사용자 평가를 통한 가중치 및 다양성 정책 검증. 현재 .2, 30일 등은 초기 정책값이며 최적값으로 입증되지 않았다.

구조화 관계 구축 및 Provider는 [migration README](../structured_relations/migration/README.md)를 참고한다.
