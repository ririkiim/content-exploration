# Content Exploration — um Branch

최종 갱신: 2026-12-01

영화·드라마·도서 간의 관계를 기반으로 새로운 콘텐츠를 발견하고, 사용자 선호에 따라 탐색 결과를 개인화하는 콘텐츠 탐색 시스템. 본 브랜치는 구조화 관계 데이터 구축, 관계 기반 탐색, 개인화, 백엔드 API 및 탐색 경로 설명 기능을 담당한다.

## 1. 현재 구현 현황

| 영역 | 상태 |
|---|---|
| 구조화 관계 마이그레이션 01~06 | 완료 |
| 구조화 Provider v6, canonical 및 가상 원작 | 완료 |
| 검색·상세·탐색 API, Hover 및 관계 상세 | 완료 |
| 개인화 프로필 및 강도/다양성 제어 | 구현 및 로컬 회귀 검증 완료 |
| 단일 경로 RAG v4, API 및 캐시 | 구현 및 일반/개인화 실제 호출 검증 완료 |
| 레거시 RAG 및 폐기 테스트 제거 | 완료 |
| 맥락 Provider | 팀원 담당, 통합 대기 |
| UI, 혼합 경로 RAG, 최종 사용자 평가 | 후속 작업 |

### 12/1 작업 요약

단일 경로 설명 정책 확정 및 v4 프롬프트 유지, RAG API/cache/single-flight 구현과 일반·개인화 연동 검증, 레거시 설명 API 및 fallback/폐기 테스트 제거, 공통 유틸리티 분리, 개인화 강도 0~3 및 다양성 제약 구현, 실제 DB/HTTP 회귀 검증. 맥락 Provider 통합은 팀원 코드가 준비될 때까지 보류하고 UI 작업을 앞당긴다.

## 2. 아키텍처

```text
콘텐츠 검색 → 시작 노드 선택 → 탐색 요청
    ├─ 구조화 Provider (구현 완료)
    └─ 맥락 Provider (팀원 구현 / 통합 예정)
        ↓ Provider별 독립 후보 Pool 최대 6
        ↓ 기본 후보 고정 + 개인화 강도/다양성
        ↓ 각 최대 3개, 통합 최대 6개 (현재 구조화 최대 3개)
마인드맵 UI (예정) → 실제 선택 경로 보존
    ├─ Hover / 관계 상세: 규칙 기반
    └─ 설명 요청: Retrieval → Context → Cache → LLM → 검증
```

데이터 구축은 서비스 요청과 분리한다. public 구조화 관계 및 serving_v1 조회를 활용하며 적재 스크립트는 요청 중 실행하지 않는다. 맥락 Provider는 exploration_v3/에서 개발 중이며 서비스 통합은 아직 진행하지 않았다.

## 3. 현재 파일 구조

아래는 확인 가능한 서비스 및 구조화 Provider 주요 경로이며 팀원 작업 디렉터리와 원시 데이터는 생략한다. __init__.py 및 호환 import 모듈도 일부 생략한다.

```text
README.md
.env (Git 제외)
exploration_v3/ (팀원 담당)
structured_relations/migration/
  README.md
  01~06 데이터 구축 스크립트
  07_1_structured_candidates.py
  07_2_run_structured.py
service/
  backend/
    README.md
    main.py, db.py, content.py, exploration.py
    path_explanation.py, relation_detail.py
    requirements.txt
    test_integration.py, test_strength_http.py
    test_path_explanation_http.py
  common/
    exploration_policy.py, work_identity.py, display_title.py
    README.md, tests/
  personalization/
    README.md
    config.py, db.py
    storage/, profiles/, features/, ranking/, sql/, tests/
  rag/
    README.md
    config.py, cache.py, llm_client.py, text_utils.py
    retrieval.py, path_retrieval.py, path_context_builder.py
    personalization_context.py, path_generator.py, path_service.py
    rule_based.py, short_description.py, relation_detail.py
    tests/
```

## 4. 핵심 정책

| 항목 | 확정 정책 |
|---|---|
| 관계 적격성 | verified + checked + next_hop_eligible + source_fact + ACTIVE |
| 인물 동일성 | COALESCE(canonical_entity_id, entity_id), 모든 구성원 관계 조회 |
| 원작 | 검증된 WORK↔도서 매핑은 영화↔도서 직접 1-hop, 물리 ID 양쪽 보존 |
| 미매칭 WORK | 종료 노드, 최종 최대 1개 |
| 탐색 | 최대 10-hop, 세션 실제 선택 노드 제외 |
| UI 제한 | 150 노드/300 관계, UI에서 집행 예정 |
| 후보 | Provider별 최대 6→3, 부족 후보 교차 충원 없음 |
| 개인화 | ranking=base+.2P, 반감기 30일, 직접 피드백 우선 |
| 강도 | 0~3 기본 1, Pool 3+level, 교체 최대 level |
| 다양성 | 기본 후보 방향 2개 이상이면 최종 최소 2개 유지 |
| RAG | 실제 선택 단일 경로, 1~10-hop, 정확한 edge_refs |
| RAG 개인화 | 별도 personalize 옵션, 기본 true |
| 생성 | 요청 시 1회, 한 문단 500자 이하, 태그 최대 3개 |
| 캐시 | 성공만 TTL 24h/LRU 512, 동일 키 single-flight |
| 실패 | 명시 오류, 자동 재시도/전체 경로 fallback 없음 |

### 개인화 강도 및 다양성

| 강도 | 재랭킹 Pool 최대 | 최대 교체 | 기본 후보 최소 유지 (3개 기준) |
|---:|---:|---:|---:|
| 0 | 3 | 0 | 3 |
| 1 (기본) | 4 | 1 | 2 |
| 2 | 5 | 2 | 1 |
| 3 | 6 | 3 | 0 |

Provider는 강도와 무관하게 최대 6개를 한 번 조회한다. 기본 후보를 고정하고 남은 후보를 기본 점수순으로 추가한다. 최대 20개 조합을 비교하여 선호 합과 재랭킹 점수가 개선되는 교체만 허용한다. 동점이면 기본 후보 유지 우선. 0단계는 프로필 및 Feature 조회를 생략하며, 사용자 키가 없으면 실질 강도는 0이다. 실제 교체 수는 강도보다 작을 수 있다. 지표는 `selection_metrics`로 반환하며 교체 수, 유지율, 방향 수, 매체 유형 수, 최대 그룹 비율, 평균 기본 점수를 포함한다.

### 설명 정책

Hover와 관계 상세는 저장 관계에 근거한 규칙 기반 설명이며 LLM 호출이 없다. 전체 경로 설명은 사용자가 별도로 요청한 경우에만 생성한다. 프롬프트 v4는 관계 나열보다 의미적 발견과 감상 관점 확장에 집중하며, 개인화 옵션은 탐색 강도와 독립적이다. Context 최대 24,000자, 필수 노드·관계·참조 보존, 선택적 설명 텍스트부터 축소한다. 캐시 키는 경로·근거·개인화 Context 및 프롬프트/모델 설정을 반영한다. 캐시는 프로세스 내부이며 실패는 저장하지 않는다. 생성 실패 시 그래프 유지 및 수동 재시도 UI는 후속 구현한다.

## 5. API

| Method | 경로 | 기능 |
|---|---|---|
| GET | /api/health | 서버 상태 |
| GET | /api/health/db | 통합 DB 상태 |
| GET | /api/contents/search | 콘텐츠 검색 |
| GET | /api/contents/{content_id} | 콘텐츠 상세 |
| POST | /api/explore | 탐색 및 개인화 후보 |
| POST | /api/relations/detail | 관계 근거 및 설명 |
| POST | /api/exploration/explain | 단일 경로 RAG 해석 |

기존 `/api/explain`은 폐기되어 404를 반환한다.

탐색 요청 예시:

```json
{"path":["content:49640"],"visited_node_keys":[],"external_user_key":"personalization_test_01","personalization_level":1}
```

RAG 요청 예시 (영화 → 원작 도서):

```json
{"root_key":"content:49640","paths":[{"path_id":"p1","nodes":["content:49640","content:86292"],"hops":[{"edge_refs":[{"table":"public.content_entity","id":300314},{"table":"public.content_entity","id":301716}]}]}],"personalize":false}
```

사용자 키는 현재 인증된 신원이 아니며 공개 배포 전 인증 및 rate limit 필요.

## 6. 개발 환경 및 실행

Python 3.12, PostgreSQL 18, Docker, FastAPI. 로컬 통합 DB content_exploration_shared_20261128(팀원 백업의 복원본). .env의 DATABASE_URL, INTEGRATED_DATABASE_NAME 설정. RAG_LLM_ENABLED=true 및 SOMSOM_API_KEY 설정 시 실제 생성 가능. 비밀값은 커밋하지 않는다.

```dotenv
DATABASE_URL=<PostgreSQL connection URL>
INTEGRATED_DATABASE_NAME=<Integrated database name>
RAG_LLM_ENABLED=true
SOMSOM_API_KEY=<API key>
```

LLM을 사용하지 않는 검색·탐색·Hover·관계 상세 기능은 API 키 없이 실행할 수 있다. API 문서: http://127.0.0.1:8000/docs

```powershell
chcp 65001
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8
python -X utf8 -m pip install -r service/backend/requirements.txt
python -X utf8 -m uvicorn service.backend.main:app --host 127.0.0.1 --port 8000
```

새 터미널에서 UTF-8 설정 후 아래 검증 실행. 실제 LLM 호출은 --live 명시 시 수행.

```powershell
python -X utf8 -m unittest discover -s service/rag/tests -p "test_*.py" -v
python -X utf8 -m unittest service.personalization.tests.test_strength_selection service.personalization.tests.test_ranking -v
python -X utf8 -m service.rag.tests.run_path_retrieval
python -X utf8 -m service.rag.tests.run_path_generator --case all
python -X utf8 -m service.backend.test_integration
python -X utf8 -m service.backend.test_strength_http
python -X utf8 -m service.rag.tests.run_relation_detail
python -X utf8 -m service.backend.test_path_explanation_http
```

실제 LLM 및 캐시 검증 (필요할 때만 실행):

```powershell
python -X utf8 -m service.backend.test_path_explanation_http --live
python -X utf8 -m service.backend.test_path_explanation_http --user personalization_test_01 --live
```

통합 테스트는 기존 테스트 사용자와 지정 콘텐츠·엔티티 ID가 있는 DB를 필요로 한다.

## 7. 12/1 검증 요약

| 항목 | 결과 |
|---|---|
| 레거시 정리 단위/회귀 | 89/89 (패치 작성 환경) |
| RAG 오프라인 경로 | 4/4, 1.909초 |
| 백엔드 통합 | 13/13, 6.578초 |
| 관계 상세 | 12/12, 4.257초 |
| 개인화 강도 단위 | 24/24 |
| 실제 강도 요청 / 잘못된 입력 | 8/8 / 5/5 |
| 일반 RAG miss/hit | 6.750/.317초 |
| 개인화 RAG miss/hit | 8.063/.910초 |

나머지 로컬 회귀 테스트도 통과한 것으로 보고되었다. 강도별 두 사례에서 교체 수 0/1/2/2, 최소 방향 2개 유지. 실제 RAG 캐시 hit는 LLM 호출 0회. 단일 로컬 측정이며 부하/사용자 만족도 평가가 아니다.

## 8. 다음 작업 및 역할

구조화 Provider·개인화·백엔드 통합·RAG·UI는 um 브랜치 담당, 맥락 Provider 및 맥락 기본 점수화는 팀원 담당. UI 검색/그래프/실제 경로 상태/슬라이더/설명 패널을 먼저 구현하고 팀원 Provider 계약 및 최신 DB를 받아 통합한다. 이후 혼합 경로 검증, 맥락 Hover/근거, RAG Context 확장, 통합 프롬프트 개선 및 최종 평가. 직접 concept/topic 행동 기록, 간접 피드백 전파, 인증, 실제 10-hop 및 동시 부하 검증은 미완료.

## 9. 상세 문서

- [구조화 마이그레이션 및 Provider](structured_relations/migration/README.md)
- [개인화](service/personalization/README.md)
- [RAG](service/rag/README.md)
- [공통 탐색 정책](service/common/README.md)
- [백엔드](service/backend/README.md)
