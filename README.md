# Content Exploration — um Branch

영화·드라마·도서 간의 관계를 기반으로 새로운 콘텐츠를 발견하고, 사용자 선호에 따라 탐색 결과를 개인화하는 콘텐츠 탐색 시스템.

본 브랜치는 구조화 관계 데이터 구축, 관계 기반 탐색, 개인화, 백엔드 API 및 탐색 경로 설명 기능을 담당한다.

## 1. 프로젝트 구조

```text
content-exploration/
├── structured_relations/      # 구조화 관계 데이터 구축 및 탐색
│   └── migration/            # 데이터 통합 및 구조화 관계 후보 선정
├── service/                  # 서비스 실행 모듈
│   ├── backend/              # FastAPI 기반 백엔드
│   ├── personalization/      # 사용자 선호 및 개인화
│   ├── rag/                  # 관계 근거 검색 및 설명 생성
│   └── common/               # 공통 유틸리티
├── exploration_v3/           # 개념·토픽·시대 기반 탐색
└── .env                      # 환경변수 설정 (Git 제외)
```

## 2. 기능별 가이드

| 구분 | 주요 기능 | 상세 문서 |
| --- | --- | --- |
| 구조화 관계 | 배우, 감독, 각본가, 저자, 원작자, 원작, 장르 관계 구축 및 탐색 | [README](structured_relations/migration/README.md) |
| 개인화 | 사용자 선호, 상호작용 기록, 시간 감쇠, 후보 재랭킹 및 다양성 확보 | [README](service/personalization/README.md) |
| 관계 설명 | 관계 및 근거 검색, Context 구성, 규칙 기반 설명, LLM 생성 및 검증 | [README](service/rag/README.md) |
| 백엔드 | 콘텐츠 검색, 상세 조회, 관계 탐색, 사후 설명 API | [backend/](service/backend/) |
| 공통 기능 | 도서 표시용 제목 정제 | [common/](service/common/) |

## 3. 서비스 처리 흐름

```mermaid
flowchart TD
    A[콘텐츠 검색 및 선택] --> B[관계 기반 후보 조회]
    B --> C[후보 필터링 및 점수화]
    C --> D[개인화 재랭킹]
    D --> E[관계 다양성 고려 및 최종 후보 선정]
    E --> F[탐색 결과 반환]
    F --> G[사용자 선택 및 다음 단계 탐색]
    G --> B
    F --> H[관계 설명 요청]
    H --> I[관계 및 근거 검색]
    I --> J[Context 구성]
    J --> K[규칙 기반 또는 LLM 설명 생성]
```

### 주요 탐색 정책

- 최대 탐색 깊이: 3-hop
- 통합 후보 수: 최대 15개
- 최종 노출 후보 수: 최대 5개
- Canonical Entity ID 기반 중복 제거 및 방문 경로 관리
- 관계 유형의 다양성을 고려한 후보 선정
- 기존 관계 점수를 유지하면서 사용자 선호 기반 재랭킹
- 구조화 관계는 규칙 기반으로 설명하며 LLM을 호출하지 않음
- 개념·토픽·시대 관계의 설명 정책은 통합 과정에서 확장 예정

## 4. 실행 환경

- Python 3.12
- PostgreSQL
- FastAPI / Uvicorn
- psycopg

프로젝트 루트에 `.env` 파일을 설정한다.

```dotenv
DATABASE_URL=<PostgreSQL connection URL>
INTEGRATED_DATABASE_NAME=<Integrated database name>

RAG_LLM_ENABLED=false
SOMSOM_API_KEY=<API key>
```

현재 구조화 관계 탐색 및 설명 기능은 LLM API 키 없이 실행할 수 있다.

### 패키지 설치

```bash
pip install -r service/backend/requirements.txt
```

### 백엔드 실행

프로젝트 루트에서 실행한다.

```bash
python -m uvicorn service.backend.main:app --host 127.0.0.1 --port 8000
```

API 문서: http://127.0.0.1:8000/docs

## 5. 주요 API

| Method | Endpoint | 기능 |
| --- | --- | --- |
| GET | `/api/health` | 서버 상태 확인 |
| GET | `/api/health/db` | DB 연결 상태 확인 |
| GET | `/api/contents/search` | 콘텐츠 검색 |
| GET | `/api/contents/{content_id}` | 콘텐츠 상세 조회 |
| POST | `/api/explore` | 관계 기반 탐색 및 개인화 |
| POST | `/api/exploration/explain` | 선택한 단일 탐색 경로의 RAG 기반 의미 해석 및 개인화된 취향 발견 |

탐색 API와 설명 API는 분리되어 있으며, 설명 생성은 탐색 결과 반환 이후 별도로 요청한다.

## 6. 테스트

### 단위 테스트

```bash
python -m unittest service.personalization.tests.test_ranking service.rag.tests.test_rag06 -v
```

### RAG 회귀 테스트

```bash
python -X utf8 -m service.rag.tests.evaluate_generation
```

### 백엔드 통합 테스트

백엔드 서버 실행 후 별도 터미널에서 실행한다.

```bash
python -X utf8 -m service.backend.test_integration
```

통합 테스트는 기존 테스트 사용자 및 지정된 콘텐츠·엔티티 ID를 사용하므로 동일한 테스트 데이터가 필요하다.

### 최종 검증 결과

| 테스트 | 결과 |
| --- | --- |
| 개인화 및 RAG 단위 테스트 | 17/17 PASS |
| RAG DB 회귀 테스트 | 10/10 PASS |
| 백엔드 HTTP 통합 테스트 | 17/17 PASS |
| service 패키지 리팩터링 이후 회귀 테스트 | PASS |
| 최종 HTTP 통합 테스트 중 LLM 호출 보고값 | 0건 |

## 7. 후속 통합 작업

- 구조화 관계와 개념·토픽·시대 기반 탐색 엔진 통합
- 관계 유형별 후보 점수 및 통합 후보 선정 정책 조정
- 통합 후보에 대한 개인화 재랭킹 적용
- 개념·토픽·시대 관계의 근거 검색 및 설명 기능 확장
- 사용자 상호작용 기록 API 및 프론트엔드 연동
- 통합 시스템 성능 평가 및 사용자 평가

### 통합 시 참고 사항

- 서비스 조회는 `serving_v1` 및 필요한 검증 관계·근거 테이블을 활용한다.
- 인물 탐색 시 canonical ID를 기준으로 후보 중복 제거 및 경로 방문 여부를 판단한다.
- 서로 다른 후보 제공자의 점수를 단순 비교하기 전에 점수 체계와 분포를 검토한다.
- 개인화는 통합 후보 선정 이후 적용한다.
- LLM은 관계 설명을 보조하며, 생성 결과를 검증된 관계로 자동 적재하지 않는다.
- 세부 구현 및 실행 방법은 기능별 README를 참고한다.