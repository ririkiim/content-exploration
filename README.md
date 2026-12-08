# 통합 DB 및 서비스 사용 가이드

**기준: 2026.12.06 / kim 브랜치**

## 1. 현재 DB 구성

구조적 관계, 개념, 토픽, 시대 관계를 하나의 DB에서 탐색할 수 있도록 통합함.

| Schema | 역할 |
|---|---|
| `public` | 콘텐츠 원본, 엔터티, 구조적 관계, 개인화 데이터 |
| `book_ingestion` | 도서 수집 및 정제 |
| `dictionary_v2` | 개념 사전 및 관계 검증 |
| `dictionary_quality_v1` | 개념 정규화 및 품질 관리 |
| `enrichment_v2` | LLM 토픽·시대 정보 등 콘텐츠 보강 |
| `content_policy_v1` | 콘텐츠 및 관계의 서비스 사용 기준 |
| `graph_store_v1` | 통합 그래프 노드 및 관계 |
| `serving_integration_v1` | 통합 서비스 및 랭킹 데이터 |
| `service_api_v1` | 백엔드에서 사용하는 조회용 View |

기존 데이터와 중간 처리 결과는 보존한 상태이며, 레거시 테이블 및 코드 정리는 추후 진행 예정.

### 현재 데이터 규모

| 항목 | 건수 |
|---|---:|
| 영화 | 39,715 |
| 드라마 | 2,963 |
| 도서 | 40,391 |
| 서비스 대상 콘텐츠 | 83,069 |
| 통합 그래프 노드 | 206,175 |
| 통합 그래프 관계 | 752,484 |

전체 물리 그래프의 관계가 모두 탐색에 노출되는 것은 아니며, 서비스 사용 기준을 통과한 관계만 조회함.

## 2. 주요 변경사항

### DB 및 서비스 계층

- 구조적 관계와 맥락적 관계를 공통 그래프 구조로 통합
- 원본 테이블과 서비스 조회용 View 분리
- 콘텐츠 검색, 관계 조회 및 탐색 쿼리 최적화
- 서비스 조회 계정과 개인화 저장 계정 분리
- 제외된 콘텐츠 및 관계가 서비스에 노출되지 않도록 공통 정책 적용

백엔드는 원본 테이블을 직접 조회하기보다 `service_api_v1`의 View를 사용하도록 구성함.

### 탐색 Provider

기존 Structured Provider와 신규 Contextual Provider 통합.

| Provider | 탐색 관계 |
|---|---|
| Structured | 인물, 감독, 작가, 장르, 원작 등 |
| Contextual | 개념, 관련 개념, LLM 토픽, 유사 토픽, 시대 |

두 Provider에서 후보를 각각 조회하고 개인화 및 후보 선택 정책을 적용한 후 통합 응답을 반환함.

기존 `/api/explore`를 그대로 사용하면 되며, 프론트엔드에서 Provider별로 API를 따로 호출할 필요 없음.

### 맥락적 관계 랭킹

개념과 토픽의 탐색 품질 개선을 위해 다음 정책 적용.

- 작품의 토픽을 활용한 개념의 맥락 적합도 반영
- 의미가 유사한 후보의 중복 노출 제한
- 지나치게 포괄적이거나 탐색에 부적절한 개념의 노출 제한
- 기존 방문 노드 및 반복 탐색 방지
- 관계 유형별 후보 선택 및 다양성 고려

랭킹 산출물의 재생성 및 적재 스크립트도 작성 완료.

현재 랭킹 정책은 유지하고, 추가 토픽 추출 이후 필요한 부분을 개선할 예정.

### 개인화

기존 개인화 구조를 맥락적 관계에도 적용함.

- 개념 및 토픽 관계는 주제 선호와 연동
- 기존 개인화 강도 0~3 유지
- 시대 관계에는 개인화 가중치를 적용하지 않음
- 사용자 정보가 없는 경우 기본 탐색 결과 제공

기존 개인화 사용 방식 유지.

### RAG

기존 RAG에 개념·토픽·시대 관계를 추가로 연동함.

구조적 관계만 포함된 경로뿐 아니라 다음과 같은 경로도 해석 가능.

- 미스 리플리 → 진실 → Chaos
- 계백 → 백제 → 가야의 집
- 작품 → 토픽 → 유사 토픽
- 영화 → 원작 소설 → 개념

기존 프롬프트, 응답 검증 및 캐시 정책은 유지함.

SOMSOM 호출 방식은 OpenAI 호환 API로 변경했으며, 비용 절감을 위해 `gpt-6-luna` 사용.

실제 개념·토픽·시대·혼합 경로의 설명 생성 및 입력 근거 대조 완료.

## 3. DB 복원 (Windows)

구글 드라이브에서 공유한 압축파일 다운로드 후 압축 해제.

| 파일 | 역할 |
|---|---|
| `database.dump` | 통합 DB 백업 (약 882MB) |
| `SHA256SUMS` | 백업 무결성 확인 |
| `restore.ps1` | Windows용 DB 복원 스크립트 |
| `setup_roles.sql` | DB 역할 및 로그인 계정 생성 |
| `verify_restore.sql` | 복원 결과 및 접근 권한 검증 |
| `env.r09.example` | 환경변수 설정 예시 |

현재 DB에는 통합 그래프, 서비스 View, 랭킹 결과까지 포함되어 있음.

**복원 후 관계 구축이나 임베딩 작업을 다시 실행할 필요 없음.**

### 3.1. 복원 준비

- Docker Desktop 실행
- 기존 PostgreSQL 컨테이너 실행 (PostgreSQL 18)
- 모든 공유 파일을 동일한 폴더에 배치

PostgreSQL 컨테이너 이름 확인:

```powershell
docker ps --format "{{.Names}}"
```

### 3.2. 자동 복원

압축을 해제한 폴더에서 PowerShell을 열고 실행.

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\restore.ps1
```

스크립트에서 다음 작업을 순서대로 진행함.

1. 백업 파일 SHA256 검증
2. PostgreSQL 버전 및 복원 대상 확인
3. 필요한 DB 역할 및 로그인 계정 생성
4. 신규 로그인 계정 비밀번호 설정
5. 별도 DB 생성 및 백업 복원
6. 주요 데이터 건수 및 접근 권한 검증

비밀번호 입력 시 화면에 표시되지 않는 것이 정상임.
기존 로그인 계정이 있다면 기존 비밀번호를 재사용함.

기본 복원 DB 이름은 `content_exploration_r09`이며,
기존 DB를 삭제하거나 덮어쓰지 않음.

컨테이너 이름이나 복원 DB 이름을 변경해야 하는 경우:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\restore.ps1 -Container "컨테이너이름" -Database "content_exploration_r09_v2"
```

마지막에 `R09 RESTORE PASS`가 출력되면 아래 환경변수 설정 진행.

기존 로컬 환경에서 DB 백업 및 복원 검증은 완료했으나,
Windows 자동 복원 스크립트는 실제 Windows 환경에서 추가 확인 필요.
오류 발생 시 기존 DB를 삭제하지 말고 오류 내용 공유.

## 4. 환경변수 변경사항

기존 `.env`에서 아래 설정을 추가하거나 변경.

### 4.1. DB

```dotenv
INTEGRATED_DATABASE_NAME=content_exploration_r09

SERVICE_READ_DSN=postgresql://service_read_login:READ_PASSWORD@127.0.0.1:5433/content_exploration_r09

SERVICE_WRITE_DSN=postgresql://service_write_login:WRITE_PASSWORD@127.0.0.1:5433/content_exploration_r09
```

- 비밀번호는 각자 설정한 값으로 변경
- DSN의 DB 이름은 실제 복원한 DB 이름과 일치해야 함
- 비밀번호에 URL 예약 문자가 포함된 경우 URL 인코딩 필요
- 기존 `ENRICHMENT_DB_DSN`은 데이터 구축 및 관리용으로 유지하되 작업 대상 DB에 맞게 설정
- 서비스 실행 시에는 Reader·Writer 계정 사용

| 계정 | 용도 |
|---|---|
| Reader | 콘텐츠 검색, 그래프 탐색, 관계 및 근거 조회 |
| Writer | 사용자 행동, 선호, 프로필 데이터 저장 및 갱신 |
| 관리자 | 데이터 수집, 관계 구축, 그래프 및 랭킹 갱신 |

### 4.2. SOMSOM

```dotenv
RAG_LLM_ENABLED=true
SOMSOM_BASE_URL=
SOMSOM_API_KEY=
SOMSOM_LLM_MODEL=gpt-6-luna
```

기존에 사용하던 SOMSOM API 주소와 키를 설정하면 됨.

기존 `SOMSOM_MODEL_NAME`보다 `SOMSOM_LLM_MODEL`을 우선 사용함.

RAG를 사용하지 않을 경우 `RAG_LLM_ENABLED=false`로 설정.

환경변수 변경 후 서버 재시작 필요.

실제 DB 비밀번호 및 API 키가 포함된 `.env`는 Git에 커밋하지 않도록 주의.

## 5. 백엔드 사용 방법

기존 FastAPI 실행 방식 유지.

프로젝트 루트에서 실행.

```bash
uv sync
uv run python -X utf8 -m uvicorn service.backend.main:app --host 127.0.0.1 --port 8000
```

실행 후 확인:

- API 문서: http://127.0.0.1:8000/docs
- 서버 상태: http://127.0.0.1:8000/api/health
- DB 상태: http://127.0.0.1:8000/api/health/db

### 기존 API

| Method | Endpoint | 기능 |
|---|---|---|
| GET | `/api/contents/search` | 콘텐츠 검색 |
| GET | `/api/contents/{content_id}` | 콘텐츠 상세 |
| POST | `/api/explore` | 탐색 후보 조회 |
| POST | `/api/relations/detail` | 관계 상세 및 근거 조회 |
| POST | `/api/exploration/explain` | 탐색 경로 해석 |

### 프론트엔드 연동 시 참고

기존 API를 유지하되 맥락적 관계가 추가되었으므로 다음 항목 확인 필요.

| 항목 | 설명 |
|---|---|
| `candidates` | 통합 탐색 후보 |
| `provider` | structured / contextual 구분 |
| `node.key` | 탐색 노드 식별자 |
| `node.kind` | 콘텐츠, 엔터티, 개념, 토픽, 시대 등 노드 유형 |
| `is_expandable` | 추가 탐색 가능 여부 |
| `edge_refs` | 관계 상세 및 RAG 요청에 사용하는 관계 참조 |
| `terminal_reason` | 탐색 종료 사유 |

- 기존 엔터티 외에 개념, 토픽, 시대 노드가 반환될 수 있음
- 구조적 관계 참조 ID는 정수, 맥락적 관계 참조 ID는 문자열일 수 있으므로 타입 변환에 주의
- 관계 상세 및 RAG 요청 시 실제 탐색 응답에서 반환된 관계 참조 사용
- 기존 최대 탐색 범위인 10-hop 유지
- 개인화 강도 0~3 유지
- RAG 설명은 2-hop 이상에서 제공하는 방향으로 UI 정책 협의 예정

## 6. 검증 결과

| 검증 항목 | 결과 |
|---|---|
| 기존 데이터 회귀 검증 | 5/5 PASS |
| 통합 코드 테스트 | 52개 PASS |
| RAG API 변경 후 테스트 | 25개 및 서브테스트 9개 PASS |
| 실제 개념·토픽·시대·혼합 경로 RAG 생성 | 4/4 PASS |
| Reader·Writer 접근 권한 검증 | PASS |
| 랭킹 산출물 재현 및 실제 적재 | PASS |
| DB 백업 및 별도 DB 복원 | PASS |
| 복원 DB 탐색 경로 재현 | 4/4 PASS |

실제 RAG 생성 테스트:

- 사용 모델: `gpt-6-luna`
- 2-hop 통합 경로 4건 평균 생성 시간: 4.48초
- 전체 실제 생성 테스트 8회 사용량: 3.661크레딧
- 기존 프롬프트 유지

공유 DB의 사용자 행동, 선호 및 프로필 테이블은 모두 비어 있음.

현재 로컬 환경에서 백업 및 복원 검증을 완료한 상태이며, 실제 UI 연동은 추가 확인 필요.

## 7. 이후 작업

현재 통합 DB와 백엔드 기준으로 프론트엔드 연동 진행 가능.

추가 진행 예정:

- LLM 토픽 적용 작품 확대
- 개념 및 키워드 품질 개선
- 레거시 테이블 및 코드 정리
- 신규 데이터 갱신 파이프라인 정리
- 배포 환경 구성

현재 DB 및 랭킹 정책은 유지하고 추가 개선은 별도로 진행할 예정.

모듈별 상세 문서는 전체 프로젝트 정리 이후 갱신 예정.
## 공용 데이터베이스 및 운영 문서

- [GCP 공용 PostgreSQL 접속 및 권한 관리](docs/deployment/gcp-postgresql.md)
- [콘텐츠 전처리 및 LLM 토픽 추출 실행 가이드](docs/guides/enrichment-worker.md)
