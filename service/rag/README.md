# 선택 경로 RAG 서비스

기준: 2026-12-01 / prompt path-interpretation-v4. 구조화 관계 및 가상 원작 경로 지원 완료. 맥락 Provider 통합은 후속 작업.

## 1. 처리 흐름

사용자가 실제 선택한 단일 경로 → 물리 관계 검증 및 근거 조회 → Context 구성 → 선택적 선호 압축 → 캐시 확인 → LLM 생성 및 JSON 검증 → 설명 반환. Hover와 관계 상세는 별도 규칙 기반이며 LLM 호출 없음.

| 파일 | 역할 |
|---|---|
| retrieval.py / path_retrieval.py | 배치 조회, canonical 및 실제 edge 검증 |
| path_context_builder.py | 경로/노드/관계/근거 참조 및 길이 제한 |
| personalization_context.py | 선호 압축, raw 로그 및 사용자 ID 제외 |
| path_generator.py | v4 프롬프트 및 응답 검증 |
| llm_client.py / text_utils.py / config.py | HTTP 호출, JSON, 문자열 및 환경 설정 |
| path_service.py / cache.py | 성공 캐시, single-flight, 명시적 오류 |
| rule_based.py / short_description.py / relation_detail.py | Hover 및 관계 상세 |

## 2. API 계약

POST /api/exploration/explain

```json
{"root_key":"content:49640","paths":[{"path_id":"p1","nodes":["content:49640","content:86292"],"hops":[{"edge_refs":[{"table":"public.content_entity","id":300314},{"table":"public.content_entity","id":301716}]}]}],"personalize":true}
```

external_user_key 선택 입력, personalize strict bool 기본 true. 경로 1개, 1~10-hop, hop별 최대 64개 물리 참조. 실제 선택된 edge ID 사용(원작 가상 관계 양쪽 필요). 동일 canonical 노드 반복 금지. 현재 검증은 DB 적격성 및 연결 확인이며 실제 UI 노출을 증명하지 않는다. POST /api/relations/detail은 관계 단위 조회. 기존 /api/explain 폐기(404).

### 관계 상세 및 Retrieval 계약

`POST /api/relations/detail` 요청은 `from_key`, `to_key`, `edge_refs`로 구성한다. Provider의 참조에서 `table`, `id`만 전달하고 `original_entity_id`는 제외한다. 가상 원작 관계는 양쪽 물리 ID가 필요하다. 반환값은 canonical 양 끝 노드, 방향, 노드 메타데이터, 역할별 라벨 및 규칙 기반 설명, 물리 관계와 제한된 근거이다. 422는 잘못된 관계, 503은 DB 오류, 500은 내부 오류이다.

Retrieval은 dict-row 연결 및 read-only repeatable-read 트랜잭션에서 수행한다. 결과는 root_key, paths(순서가 있는 nodes와 relation_refs), nodes, relations, metrics로 구성한다. 동일 방향·동일 edge 집합은 중복 제거하고 방향이나 선택 edge가 다르면 구분한다. 근거는 물리 ID별 한 번 조회하며 없으면 빈 배열로 유지한다. 원작 유형 메타데이터도 보존한다. UI는 실제 선택 경로를 보관하며 최단 경로를 추정하지 않는다. 영구 경로 저장은 아직 없다.

## 3. Context 및 생성 정책

Context 최대 24,000자, 노드 최대 11개/관계 최대 10개. 핵심 노드와 관계·근거 참조 유지, 선택적 overview/근거 본문부터 축소하고 핵심이 초과하면 오류. overview 최대 200자, 근거 발췌 최대 120자. Context 및 provenance hash 분리. 선호 Context 최대 1,000자, 유형별 최대 3개 양의 선호. 도서 연도는 판본 출판연도.

한 문단 최대 500자, 선택적 취향 태그 최대 3개(각 30자). 단순 관계 나열 대신 시작부터 도착까지 의미 있는 흐름과 발견을 설명한다. 모든 hop을 문장에 강제로 열거하지 않는다. 일반 지식은 해석 관점으로만 활용하고 새로운 구체 사실/관계/창작 의도를 근거 없이 생성하지 않는다. 개인화는 실제 선호 기반의 가능성으로 표현하며 노출을 취향으로 단정하지 않는다. JSON 참조 검증은 의미적 사실성 자체를 보장하지 않는다. v4는 혼합 경로 통합 후 최종 개선 예정.

`build_path_context(retrieval_result, max_chars=24000)`는 검증된 selected-path-v2 결과를 입력받는 순수 변환 함수이다. P(경로), N(노드), R(방향 관계), F(역할별 사실), E(근거) 참조를 사용한다. 원작 가상 관계는 F 하나로 표현하며 서버 registry에 양쪽 물리 ID와 WORK ID를 보존한다. 원작 유형은 허용 목록 및 일관된 근거가 있을 때만 포함한다. 내부 WORK 노드는 노출하지 않는다. 모델 입력은 context_json과 압축 선호이며, registry에는 조회된 근거와 provenance를 보존한다(전체 DB 근거가 아님). 근거 본문은 신뢰할 수 없는 데이터로 취급한다. 24,000자는 Unicode 문자 기준의 잠정 상한이며 토큰 또는 게이트웨이 한도와 동일하지 않다. context_hash는 모델 입력, provenance_hash는 선택 관계·노드 메타데이터 및 path_id까지 포함하며 시간 측정값은 제외한다.

## 4. 캐시 및 오류

프로세스 로컬 TTL 24시간, LRU 최대 512개, 성공한 검증 결과만 저장. 키는 context/provenance/personalization hash, prompt 버전 및 실제 본문 hash, API URL/model. 동일 키 동시 요청은 Future 공유, 최대 8개 서로 다른 진행 중 생성, follower 대기 35초. HTTPX timeout 30초(엄격한 전체 응답 기한 아님). DB 조회는 매 요청 수행하며 LLM 전에 연결 반환. 프로필은 별도 읽기 스냅샷. 자동 재시도·전체 경로 fallback·DB 쓰기 없음. 422 잘못된 요청, 503 비활성/설정/DB/과부하, 502 upstream/응답 검증, 504 timeout. UI는 그래프 유지 및 수동 재시도.

캐시는 앱 lifespan에서 초기화된다. 안정적인 path_id를 유지하면 재사용에 유리하다. 동일 압축 선호는 사용자 간에도 같은 결과를 재사용할 수 있으며 선호 감쇠나 DB 변경은 miss를 유발할 수 있다. 설정이 동일한 상태에서 게이트웨이 모델이 변경되면 TTL 또는 재시작 전까지 감지하지 못할 수 있다. `metrics.api_calls`는 해당 요청의 자체 성공 호출 수이며 `original_generation_metrics`는 원래 생성의 시간 및 usage를 보존한다.

## 5. 12/1 작업 및 검증

- 단일 경로 API 및 캐시, 일반/개인화 실제 LLM 연동 완료.
- 레거시 후보별 설명 및 fallback 제거. 공통 cache/llm_client/text_utils 분리. 폐기 테스트 evaluate_generation.py, test_rag06.py 제거. 현재 회귀 테스트 유지.
- 오프라인 CLI는 Context/프롬프트까지만 검증, --live에서만 실제 생성.

| 실제 검증 | 결과 |
|---|---|
| 단일/다중 hop/3-hop/역방향 | 4/4, 1.909초, LLM 0회 |
| 백엔드 통합 | 13/13, 6.578초, HTTP 23회 |
| 관계 상세/Hover/원작 | 12/12, 4.257초 |
| 잘못된 설명 요청 | 3/3 |
| 일반 RAG miss → hit | 6.750 → .317초, LLM 1→0회 |
| 개인화 RAG miss → hit | 8.063 → .910초, LLM 1→0회 |

단일 로컬 경로 측정값이며 평균 서비스 성능은 아니다. 실제 결과는 관계 나열을 넘어 감상 관점을 제시했으나 소개문 차이를 작품 차이로 해석할 가능성 및 문체 일부 미준수는 후속 평가 대상이다. 실제 10-hop DB 경로 및 혼합 경로 검증은 미완료.

## 6. 실행 및 테스트

.env에 RAG_LLM_ENABLED=true, SOMSOM_API_KEY 설정(비밀값 커밋 금지). 서버 재시작 필요. SOMSOM_MODEL_NAME은 환경 설정에 따름.

```powershell
python -X utf8 -m unittest discover -s service/rag/tests -p "test_*.py" -v
python -X utf8 -m service.rag.tests.run_path_retrieval
python -X utf8 -m service.rag.tests.run_path_generator --case all
python -X utf8 -m service.rag.tests.run_relation_detail
python -X utf8 -m service.backend.test_path_explanation_http
python -X utf8 -m service.backend.test_path_explanation_http --live
python -X utf8 -m service.backend.test_path_explanation_http --user personalization_test_01 --live
```

HTTP 테스트는 서버 실행 후 수행. --live는 실제 API 비용 발생 가능. 테스트 ID는 현재 통합 DB 기준. 인증·rate limit 및 다중 프로세스 캐시는 미구현. 공개 배포 금지.

### CLI 세부 옵션

`run_path_generator`의 `--case`는 single, multi-hop, long-path, reverse-long, all을 지원한다. all은 독립 요청이다. `--paths-file`은 단일 중첩 노드 배열에서 테스트용 관계 ID를 찾고, `--request-file`은 정확한 요청의 edge ID를 유지한다. 운영 UI에서는 테스트용 자동 ID 탐색을 사용하지 않는다. `--live`는 사례당 최대 한 번 생성하며 실패는 명시적으로 반환한다. `--user personalization_test_01`로 개인화 검증이 가능하다. HTTP live smoke는 최대 두 번 호출하며 일반적으로 cold cache 1회, warm cache 0회이다. 선호 감쇠로 키가 달라질 수 있다.

Context 단독 검증: `python -X utf8 -m service.rag.tests.run_path_context_builder` (서버 불필요). 오프라인 단위 테스트는 실제 SQL 실행을 검증하지 않는다. fixture ID 변경 시 실제 관계를 먼저 확인한다.

[전체 README](../../README.md) · [백엔드](../backend/README.md) · [공통 정책](../common/README.md)
