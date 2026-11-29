# 관계 기반 탐색 설명 모듈 (RAG)

기준: 2026-11-30 / RAG 06 / `structured-rule-explanation-v2`

## 1. 목적 및 구현 범위

영화·드라마·도서의 관계 기반 탐색 결과에 대해 연결 이유와 근거를 제공한다. 후보 생성 및 개인화는 기존 탐색 엔진에서 수행하며, 설명 모듈은 선정된 후보와 탐색 경로를 입력받는다. 설명 결과로 후보 순위나 DB 관계를 변경하지 않는다.

현재 구조화 관계에 대한 근거 검색, 규칙 기반 설명, LLM 생성기 및 응답 검증 기반을 구현했다. RAG 06부터 구조화 관계는 LLM 없이 설명한다. 키워드·토픽·시대 등 비구조화/맥락 관계의 RAG 연동은 후속 작업이다. 벡터 DB나 임베딩 검색을 새로 구축하지 않았으며, 현재 검색은 관계 ID 기반 PostgreSQL 조회이다.

## 2. 파일 구성

| 경로 (현재 프로젝트 루트 기준) | 역할 |
|---|---|
| `service/rag/retrieval.py` | 경로·후보 검증, 노드·관계·근거 배치 조회 |
| `service/rag/context_builder.py` | 근거 압축, 참조 ID 및 context 구성 |
| `service/rag/rule_based.py` | 구조화 관계 및 직전 경로 설명 |
| `service/rag/generator.py` | 프롬프트, LLM 호출, JSON 응답 검증, 규칙 기반 fallback |
| `service/rag/service.py` | 생성 정책, 후보별 캐시, 근거 복원 및 결과 조립 |
| `service/rag/config.py` | API 환경변수, 버전 및 길이 제한 |
| `service/rag/tests/test_rag06.py` | DB·HTTP 없이 실행하는 신규 단위 테스트 |
| `service/rag/tests/evaluate_generation.py` | 실제 DB 기반 설명 회귀 평가 |
| `service/backend/explanation.py` | POST /api/explain |
| `service/backend/test_integration.py` | 검색·탐색·개인화·설명 HTTP 통합 테스트 |
| `service/common/display_title.py` | 표시용 도서 제목 정제 |
| `structured_relations/migration/07_1_structured_candidates.py` | 구조화 관계 검증 및 canonical ID 조회 의존성 |
| `service/personalization/db.py` | 통합 DB 연결 설정 |

## 3. 처리 흐름

```mermaid
flowchart TD
    A[POST /api/explore] --> B[후보 선정 및 개인화]
    B --> C[최종 후보 최대 5개]
    C --> D[POST /api/explain]
    D --> E[경로 및 후보 관계 검증]
    E --> F[DB 노드·관계·근거 검색]
    F --> G[Context 구성 및 참조 ID 부여]
    G --> H[생성 정책 결정]
    H --> I[규칙 기반 설명]
    I --> J[응답 검증 및 근거 ID 복원]
    J --> K[설명 및 근거 반환]
```

설명 API는 탐색 API와 분리되어 있으며 자동 호출되지 않는다. DB 조회는 repeatable read/read only 트랜잭션에서 수행하고, 생성 단계 전에 DB 연결을 반환한다. 설명 요청은 사용자 선호나 개인화 점수를 LLM에 전달하지 않는다.

## 4. 관계 및 근거 검색

`retrieve_explanation_context(conn, path, candidate_keys)`는 `structured-rag-v2` 결과를 반환한다. `provider_scope`는 현재 `structured_only`이다.

- 노드 키: `content:<id>`, `entity:<id>`.
- 경로는 1~3개 노드, 후보는 1~5개. 후보를 포함하여 최대 3-hop.
- PERSON을 포함한 entity는 `COALESCE(canonical_entity_id, entity_id)` 기준으로 해석하고 대표 ID의 모든 구성원 관계를 조회한다. 중복 방문 및 중복 후보를 거부한다.
- 현재 content↔entity 관계만 지원한다. 구조화 Provider의 EDGE 조건을 재사용하며 active 콘텐츠, verified/checked/next_hop_eligible/source_fact 및 허용 역할을 확인한다.
- 경로의 각 인접 쌍과 현재 노드→후보의 관계를 검증한다. 실제 최종 추천 목록에 포함되었는지까지 확인하는 것은 아니다.

| DB 객체 | 용도 |
|---|---|
| `serving_v1.content` | 활성 콘텐츠 제목, 유형, 줄거리, 저자 정보 |
| `public.entity` | 대표 엔티티 및 구성원 해석 |
| `public.content_entity` | 검증된 구조화 관계 |
| `public.content_entity_evidence` | 관계 출처 및 근거 |
| `public.kmdb_credit`, `public.content_source_map` | 원작 유형 검증 |

지원 역할: cast, director, screenwriter, author, original_author, original_story, genre, represents_work. 근거는 물리적 관계당 최대 3개를 조회하며 quote_valid=false는 제외한다. null은 허용하므로 모든 근거가 인용문 검증을 완료했다는 의미는 아니다. 줄거리 최대 600자, 근거 텍스트 최대 300자로 제한한다.

원작 유형은 original_story 관계에 연결된 KMDb metadata evidence의 `kmdb_credit:<id>`를 통해 조회한다. 콘텐츠 출처 매핑, credit ID, evidence_location의 콘텐츠 ID·KMDb ID·원작 제목, parsed 상태를 확인한다. 제목만 같은 작품을 임의로 연결하지 않는다. 허용 유형이 단일하게 확인된 경우 소설·웹툰·만화·영화·드라마·희곡·동화·수필을 반영하며, 누락 또는 충돌 시 원작 작품으로 표현한다. 유형 근거 ID는 `original_type_sources`에 보존한다.

## 5. Context 구성 및 응답 검증

`build_explanation_context(retrieval_result)` → `structured-context-v2` bundle.

- N: 노드 참조, C: 후보 참조, R: 관계 사실 참조, E: 근거 참조.
- 동일 역할의 물리적 관계를 묶되 원본 관계 ID를 registry에 보존한다.
- 역할당 근거 최대 2개, 줄거리 최대 200자, 근거 텍스트 최대 120자, 전체 직렬화 context 최대 6,000자.
- 길이 초과 시 줄거리 및 근거 텍스트를 우선 축소하고 관계 사실은 유지한다. 그래도 초과하면 오류 처리한다.
- context_hash 및 node/candidate/evidence registry로 실제 ID를 복원한다.

LLM 생성기의 출력 계약:

```json
{"explanations":[{"candidate_ref":"C1","explanation":"설명 문장","fact_refs":["R1"],"evidence_refs":["E1"]}]}
```

`validate_answer()`는 후보 집합 일치, 중복·미등록 참조, 직접 관계 참조 포함, 인용 근거의 소속 및 노출 여부, 최대 200자 등을 검사한다. 후보 순서는 입력 순서로 복원한다. JSON 구조와 참조 유효성 검증은 자연어 의미의 정확성을 보장하지 않는다.

## 6. 설명 생성 정책 (RAG 06)

| 관계 | 현재 정책 |
|---|---|
| 구조화 단일 관계 | 규칙 기반 |
| 구조화 복수 관계 | 규칙 기반 |
| 구조화 다단계 관계 | 규칙 기반 (직접 관계 및 직전 관계 중심) |
| original_story | 검증된 원작 유형 반영 |
| represents_work | 내부 판본 표현 제외 |

`explain_candidates()`는 현재 `enable_llm=False`를 강제한다. mode=llm 또는 환경변수 활성화 요청도 구조화 서비스에서는 실제 호출로 이어지지 않는다. LLM 생성기 자체는 보존되어 있으므로 직접 호출하는 별도 코드는 이 정책의 보호 범위 밖이다.

도서 제목은 `service/common/display_title.py`로 표시용 제목만 정제한다. DB title/normalized_title은 변경하지 않는다. 저자명과 허용 서술형 접미사가 정확히 일치할 때만 제거하며 의미 있는 부제는 유지한다.

실제 통합 테스트 설명 예시:

- 《채식주의자》는 영화 《채식주의자》의 원작 소설입니다.
- 도서 《채식주의자》: 영화 《채식주의자》의 원작입니다.
- 한강은 영화 《채식주의자》의 원작자입니다. 한강은 도서 《채식주의자》의 저자입니다.

WORK와 도서가 동일 제목으로 반복되는 경우가 남아 있다. 가상 movie→book 원작 edge는 구현하지 않았으며 기존 hop 및 관계 구조를 유지한다.

## 7. LLM 생성기 및 캐시 (후속 통합용)

`generate_explanations(bundle, use_llm=False, ...)`는 명시적으로 활성화된 경우에만 LLM을 호출한다. 최대 5개 후보를 한 요청으로 처리하고, timeout 30초, 자동 재시도 없음. API 오류·응답 검증 실패·키 누락 시 규칙 기반 fallback을 사용한다. 현재 fallback은 구조화 관계 전용이므로 새로운 관계 유형에 그대로 적용하지 않는다.

환경변수: `SOMSOM_API_KEY`, `SOMSOM_MODEL_NAME`(선택), `RAG_LLM_ENABLED=false`(현재 권장). API 키는 커밋하지 않는다. DB는 `DATABASE_URL`, `INTEGRATED_DATABASE_NAME`을 사용한다. 현재 로컬 검증 DB는 `content_exploration_shared_20261128`이다.

후보별 LRU 캐시 구현은 최대 512개, TTL 24시간, 프로세스 메모리 기반이다. 경로·후보·검색 근거·context·정책/프롬프트/생성기 버전·API/model 설정을 키에 반영한다. 성공한 LLM 설명을 캐시하는 구조이며 현재 구조화 정책에서는 사용되지 않는다. 워커 간 공유, 영속화, 동시 동일 요청 병합은 구현하지 않았다.

## 8. API 명세

`POST /api/explain` (Content-Type: application/json)

```json
{"path":["content:49640","entity:120"],"candidate_keys":["content:86292"],"mode":"auto"}
```

mode: auto (기본), rule_based, llm. 현재 세 모드 모두 규칙 기반.

응답 주요 필드:

| 필드 | 의미 |
|---|---|
| service_version, policy_version, prompt_version | 구현 및 정책 버전 |
| path, current_key | canonical 처리된 경로 및 현재 노드 |
| mode, llm_enabled, generation_source | 요청 모드 및 실제 생성 방식 |
| explanations[] | 입력 후보 순서에 대응하는 설명 |
| explanations[].candidate_key, explanation | 후보 키 및 설명 |
| explanations[].facts | from_key, to_key, role, content_entity_ids, original_type, original_type_sources |
| explanations[].evidence | evidence_id, evidence_type, source_name, source_ref, source_group, evidence_text, quote_valid |
| explanations[].generation_source, policy_reason, cache_hit, model, fallback_reason | 생성 방식 및 진단 정보 |
| metrics | 후보 수, 호출 수, 캐시, 토큰 및 소요 시간 |

HTTP 422: 잘못된 경로·후보·요청 형식. 503: DB/풀 오류. 500: 내부 처리 오류. 현재 로컬 개발 API이며 운영 인증·요청 제한은 별도 구현해야 한다.

## 9. 테스트 및 실행

현재 프로젝트 루트에서 실행한다. 아래 경로는 service 폴더 이동 전 기준이다.

```powershell
python -m compileall -q service
python -X utf8 -m unittest service.rag.tests.test_rag06 -v
python -X utf8 -m service.rag.tests.evaluate_generation
```

RAG 06 평가에서는 `--live`를 사용하지 않는다(코드에서 거부).

터미널 1:

```powershell
$env:RAG_LLM_ENABLED = "false"
python -m uvicorn service.backend.main:app --host 127.0.0.1 --port 8000
```

터미널 2:

```powershell
python -X utf8 -m service.backend.test_integration --verbose
```

통합 테스트는 기존 `personalization_test_01` 사용자 및 선호, 고정 콘텐츠/엔티티 ID를 사용한다. DB 쓰기 요청은 없다.

| 검증 | 결과 |
|---|---|
| RAG 06 신규 단위 테스트 | 4/4 |
| RAG 06 실제 DB 회귀 평가 | 10/10, 0.409176초, 실제 HTTP 0 |
| 백엔드 HTTP 통합 테스트 | 17/17, 24요청, 7.6797초, 보고된 LLM 호출 0 |
| 표시용 제목 단위 테스트 | 20/20 |
| 실제 도서 제목 처리 | 42,717건, 접미사 제거 1,677건, 표기 변경 17,869건 |

RAG 05 이전 실호출 평가에서는 4회 호출, 8개 LLM 설명, API 총 11.503초가 측정되었다. 8개 중 1개에서 WORK/판본 의미 혼동이 발견되었고 다단계 설명도 직접 관계 중심에 머물렀다. 이를 근거로 RAG 06에서는 구조화 관계에 규칙 기반 설명을 적용했다. 토큰 사용량은 게이트웨이에서 보고되지 않았다. 이 평가는 제한된 사례에 대한 검증이며 전체 의미 정확성·동시 요청 성능을 보장하지 않는다.

## 10. 팀원 엔진 통합 시 작업 사항 (미구현)

1. 통합 엔진의 실제 노드 키, 관계 유형, 경로 형식, 근거 식별자를 확인한다. 기존 후보 선정 및 개인화는 유지하고 최종 후보를 설명 API에 전달한다.
2. retrieval의 구조화 전용 경로 검증을 concept/topic/era 및 해당 관계에 맞게 확장한다. `serving_v1.content_concept`, `concept_relation`, `content_topic`, `topic_relation`, `content_era` 등 실제 서비스 정책과 근거 컬럼을 확인한다. 모든 관계를 탐색 가능한 edge로 취급하지 않는다.
3. context_builder의 structured_only 제한과 역할별 사실/registry를 확장한다. 물리적 근거 ID 및 출처를 보존하고, 새로운 관계의 직접 참조 검증과 fallback을 구현한다.
4. 생성 정책을 관계별로 분리한다. 동일 키워드·명시적 시대 연결은 규칙 기반 우선, 의미적으로 연결된 개념·토픽은 충분한 근거가 있을 때 RAG 적용을 검토한다. 시대 배경과 시대 연관성을 구분하며 출판연도만으로 배경을 추정하지 않는다. 인과관계는 근거 없이 생성하지 않는다.
5. 구조화 관계의 LLM 차단을 유지하면서 검증된 비구조화 관계에만 호출을 허용한다. 현재 service의 전역 차단을 단순 제거하지 않는다. 혼합 후보 그룹 및 캐시 버전을 검토한다.
6. 실제 최종 후보와 설명 후보 일치, canonical ID, 최대 3-hop, 근거 추적, 후보 순서, API 호출 예산, 실패 fallback을 회귀 테스트한다.

LLM은 설명을 보조하며 새로운 관계를 확정하거나 DB에 자동 적재하지 않는다. `rag_document` materialized view 활용 여부는 통합 시 검토한다. 현재 retrieval은 해당 view를 사용하지 않는다.

## 11. 버전 및 남은 한계

- retrieval: structured-rag-v2 / context: structured-context-v2
- rule-based-v3 / rag-generator-v3 / rag-explanation-v2
- rag-service-v2 / structured-rule-explanation-v2
- 구조화 관계 외 설명은 아직 미지원. 전체 경로를 항상 요약하지 않으며 직전 관계 중심이다.
- 설명 API는 관계 적격성을 검증하지만 실제 탐색 응답에서 선정된 후보인지는 검증하지 않는다.
- 서비스 폴더 이동 시 import, 동적 import 문자열, PROJECT_ROOT/parents 인덱스, 테스트 실행 명령 및 README를 함께 갱신해야 한다.
