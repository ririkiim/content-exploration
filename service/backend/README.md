# 백엔드 API

기준: 2026-12-01. FastAPI 기반 로컬 서비스. 구조화 Provider 연동 완료, 맥락 Provider 및 UI 연동 예정.

## 모듈

| 파일 | 역할 |
|---|---|
| main.py | 앱 lifespan, 라우터, health |
| db.py | 통합 DB 확인, 연결 Pool(min 1/max 4, 대기 10초) |
| content.py | 검색 및 상세 조회 |
| exploration.py | 경로·방문 검증, 후보 조회, 개인화 및 표시 정보 |
| relation_detail.py | 선택 관계 근거 및 규칙 기반 설명 |
| path_explanation.py | 단일 경로 RAG API |
| requirements.txt | 실행 의존성 |
| test_integration.py / test_strength_http.py / test_path_explanation_http.py | HTTP 회귀 검증 |

## API

| Method | Endpoint | 기능 |
|---|---|---|
| GET | /api/health | 서버 상태 |
| GET | /api/health/db | DB 상태 |
| GET | /api/contents/search | q(1~100자), content_type 선택, limit 1~50(기본 20), offset 0~10000 |
| GET | /api/contents/{content_id} | 상세 조회 |
| POST | /api/explore | 관계 후보 및 개인화 |
| POST | /api/relations/detail | 관계 상세 |
| POST | /api/exploration/explain | 단일 경로 설명 |

폐기된 /api/explain은 404. 탐색 요청은 path, visited_node_keys, external_user_key(선택), personalization_level(0~3, 기본 1). 응답은 canonical path/current_key, current_depth, max_hops, visited_node_keys, provider_scope, personalized, 요청/실질 강도, selection_metrics, pool_count, candidate_count, candidates, terminal_reason을 포함한다. 10-hop 도달 시 hop_limit, 후보 소진 시 no_structured_candidates. 사용자 키가 없으면 실질 강도 0.

관계 조회와 표시 정보 조회는 read-only repeatable-read 트랜잭션을 사용하며 개인화와 별도 스냅샷일 수 있다. LLM 호출 전에 DB 연결을 반환한다. 서버는 stateless이며 실제 UI 방문 이력이나 노출 여부를 증명하지 않는다. 인증 및 행동 기록 API는 아직 미구현. 공개 배포 전 인증·권한·rate limit 필요.

## 실행 및 검증

프로젝트 루트에서 [전체 README](../../README.md)의 환경변수 및 UTF-8 설정 후 실행한다.

```powershell
python -X utf8 -m uvicorn service.backend.main:app --host 127.0.0.1 --port 8000
```

API 문서: http://127.0.0.1:8000/docs. 별도 터미널에서:

```powershell
python -X utf8 -m service.backend.test_integration
python -X utf8 -m service.backend.test_strength_http
python -X utf8 -m service.backend.test_path_explanation_http
```

12/1 실제 통합 13/13, 강도 요청 8/8 및 잘못된 입력 5/5, 설명 잘못된 요청 3/3 통과. 실제 LLM 검증은 RAG README 참조.

[공통 탐색 정책](../common/README.md) · [개인화](../personalization/README.md) · [RAG](../rag/README.md)
