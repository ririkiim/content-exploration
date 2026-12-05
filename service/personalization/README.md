# 관계 기반 탐색 개인화 모듈

기준: 2026-12-01 / `personalization-v2` + strength-v1

관계 기반 후보 생성은 유지하고, Provider별 후보에 사용자 선호를 반영한 재랭킹 및 관계 다양성 기반 최종 선정을 수행한다. 구조화 관계 Provider와 실제 DB 연동 및 회귀 테스트를 완료했다. 개념·토픽·맥락 Provider를 포함한 전체 엔진 연동은 후속 작업이다.

## 1. 파일 구성

| 경로 | 역할 |
|---|---|
| `config.py` | 후보 수, 반감기, 개인화 가중치 및 레거시 상수 |
| `db.py` | 통합 DB 연결 설정, canonical ID 해석 |
| `storage/user_preference.py` | 사용자 및 초기/저장 선호 관리 |
| `storage/user_interaction.py` | 행동 기록, 세션, 최신 피드백 조회 |
| `profiles/preference_profile.py` | 저장 선호 프로필 |
| `profiles/interaction_to_preference.py` | 행동 기반 관심도, 탐색 경로 |
| `profiles/unified_preference_profile.py` | 저장 선호·행동·특성·경로 통합 |
| `features/preference_feature_mapping.py` | DB 특성 배치 조회 및 행동 신호 일반화 |
| `ranking/personalized_ranking.py` | 후보 특성 조회 및 재랭킹 |
| `ranking/candidate_selection.py` | 기본 후보 다양성 선정 |
| `ranking/strength_selection.py` | 강도별 Pool 및 제약조건 기반 최종 선정 |
| `sql/` | 기존 사용자 관련 테이블 DDL |
| `tests/` | 단위 테스트 및 실제 DB 통합 테스트 |

기존 최상위 Python 파일은 호환용 import 경로로 유지한다. 새 코드는 위 하위 패키지 경로 사용을 권장한다. 기존 사용자 테이블 DDL은 변경하지 않았다.

현재 API의 hop 제한은 `service/common/exploration_policy.py`가 담당한다. config.py에 남은 MAX_HOPS=3, MAX_INTEGRATED_CANDIDATES=15, MAX_FINAL_CANDIDATES=5는 과거 상수이며 현재 탐색 API 정책으로 사용하지 않는다. 현재 Provider 상한은 STRUCTURED_POOL_LIMIT=6, PROVIDER_FINAL_LIMIT=3이다.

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

위 값은 행동 특성 신호 생성용이며 최종 재랭킹의 직접 가중치가 아니다. 토픽 confidence는 high=1, medium=.7, low=.4, inferred 근거는 추가 .7 계수를 사용한다. 특성 일반화는 상한을 적용한다(`CONTENT_FEATURE_CAP=.6`, `IMPLICIT_FEATURE_CAP=.3`, `MAX_FEATURE_SCORE=1`). 역할 매핑 예: author/director/screenwriter/original_author→creator, cast→performer, original_story/represents_work/original_work→context, genre→theme.

후보 특성은 배치 조회하며 개별 후보마다 DB 쿼리를 실행하지 않는다. 후보 entity는 canonical ID여야 한다. concept/topic 노드는 전달된 label을 사용한다. GENRE 엔티티의 매체별 선호 매핑에는 `source_content_type`이 필요하다. 개념/토픽 명칭과 관계 역할의 표준화는 통합 엔진에서 확인해야 한다. era 노드는 현재 후보 특성 로더의 지원 kind에 포함되지 않는다.

## 5. 통합 프로필 및 재랭킹

`build_unified_preference_profile(external_user_key)`는 initial_preferences, behavioral_preferences, exploration_history, feature_signals, metadata 등을 반환한다. 저장 선호와 행동 특성은 동일 기준 시각으로 계산한다.

동일 특성 키(type, value, content scope)의 우선순위: 저장 명시적 선호 > 현재 행동 기반 특성 신호 > 저장 암묵적 선호. 매체 범위가 일치하는 선호를 먼저 찾고 없으면 범위 없는 선호를 사용한다.

후보의 매칭된 특성 값을 유형별 평균한 후 유형 평균을 다시 평균하여 P를 계산한다. 매칭이 없으면 P=0이다. 직접 대상 관심도가 존재하면 일반화 특성 평균보다 우선한다(직접 암묵적 관심도도 포함). 직접 싫어요는 P=-1이다.

```text
base    : Provider 내부 기본 탐색 점수 [0,1] (현재 구조화 raw)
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

## 6. 개인화 강도 및 다양성 (12/1)

POST /api/explore의 personalization_level은 strict integer 0~3, 기본 1. 사용자 키가 없으면 실질 강도 0. 0에서도 사용자 키 유효성 검증은 유지하고 프로필·Feature 조회는 생략한다. RAG의 personalize 옵션은 독립적이다.

| 강도 | Provider 조회 상한 | 재랭킹 Pool 상한 | 최대 교체 | 최대 조합 |
|---:|---:|---:|---:|---:|
| 0 | 6 | 3 | 0 | 1 |
| 1 | 6 | 4 | 1 | 4 |
| 2 | 6 | 5 | 2 | 10 |
| 3 | 6 | 6 | 3 | 20 |

1. Provider의 다양성 확보 Pool을 한 번 조회한다. 구조화 raw를 base로 사용한다.
2. 중립 점수로 기존 coverage-first select_candidates를 실행해 기본 후보 B(최대 3)를 고정한다. 나머지는 base 순으로 추가해 3+level까지 확장한다.
3. 프로필 1회, 필요한 후보 특성 배치 조회 후 ranking=base+.2P 적용.
4. 기본 후보 수를 유지하는 조합 중 교체 수가 level 이하이고 방향 수가 min(2, 기본 방향 수) 이상이며 WORK 최대 1개인 조합을 비교한다. 교체는 기본 후보 대비 선호 합 개선이 필요하며, ranking 합을 최대화한다. ranking 동점에서는 기본 후보 유지가 우선된다. 양의 강도에서 선호 신호가 있으면 표시 순서도 바뀔 수 있다.

강도별 기본 후보 일관성은 동일 데이터 및 방문 상태를 전제로 한다. 선호가 없으면 교체하지 않는다. 실제 교체 수가 강도만큼 증가할 필요는 없다. 기본 후보 선정은 coverage-first이며 전체 DB 전역 최적화가 아니다. 역방향 단일 역할은 매체 그룹을 활용한다. 맥락 Provider도 독립적으로 최대 6→3 정책 적용 예정이며 부족 후보를 서로 충원하지 않는다.

### 응답 진단 지표

baseline_count, retained_count, replacement_count, direction_count, content_type_count, max_group_share, baseline_retention, mean_base_score. content_type_count는 콘텐츠 후보의 매체 수이므로 엔티티만 반환하면 0이다. 빈 집합의 비율/평균은 null. 추가 DB/LLM/임베딩 호출 없음. 평균 기본 점수는 품질 대리지표이지 정확도나 만족도가 아니다.

## 7. 검증 결과

| 대상 | 강도 | 교체 | 방향 수 | 매체 수 | 평균 base |
|---|---:|---:|---:|---:|---:|
| 영화 49640 | 0 | 0 | 3 | 1 | .940 |
| 영화 49640 | 1 | 1 | 2 | 1 | .905 |
| 영화 49640 | 2 | 2 | 2 | 0 | .845 |
| 영화 49640 | 3 | 2 | 2 | 0 | .845 |
| 한강 120 | 0 | 0 | 2 | 2 | .900 |
| 한강 120 | 1 | 1 | 2 | 2 | .887 |
| 한강 120 | 2 | 2 | 2 | 2 | .873 |
| 한강 120 | 3 | 2 | 2 | 2 | .873 |

단위 24/24(기존 17+신규 7), 실제 HTTP 8/8, 잘못된 강도 5/5, 기존 회귀 테스트 통과(사용자 보고). 두 사례만으로 최적 강도나 선호 개선의 일반화를 입증하지 않는다. 향후 평균 선호 점수 개선량, 사용자 평가 추가 예정.

```powershell
python -X utf8 -m unittest service.personalization.tests.test_strength_selection service.personalization.tests.test_ranking -v
python -X utf8 -m service.backend.test_strength_http
python -X utf8 -m service.backend.test_integration
```

실제 DB 통합 테스트 `python -X utf8 -m service.personalization.tests.run_integration_test`는 전용 테스트 사용자 personalization_test_01의 데이터를 초기화할 수 있으므로 일반 사용자에게 실행하지 않는다. 배포 전 테스트 데이터 정리 필요.

## 8. 후속 작업

UI 슬라이더, 행동 기록 연동, 맥락 Provider 특성 매핑, concept/topic 직접 행동 지원 여부, 의미적 다양성 및 약한 간접 피드백 전파는 후속 검토. 현재 DB DDL 변경 없음. 인증·권한 검증은 공개 배포 전 필요.

[구조화 Provider](../../structured_relations/migration/README.md) · [전체 README](../../README.md)
