# content-exploration

**한국어** | [English](README.en.md)

영화, 드라마, 책을 넘나들며 작품 사이의 연결을 근거와 함께 탐색하는 서비스입니다.

작품 하나에서 출발해 인물, 감독, 작가, 장르, 원작 같은 구조적 관계와 개념, 토픽, 유사 토픽, 시대 같은 맥락적 관계를 따라가며 다른 작품을 발견합니다. 사용자가 고른 경로는 LLM이 실제 근거를 바탕으로 설명합니다.

## 주요 기능

- **그래프 탐색** `/api/explore`: 구조적 Provider와 맥락적 Provider의 후보를 함께 조회한 뒤, 개인화와 다양성 정책을 적용해 한 번에 반환합니다.
- **토픽 중요도**: 작품마다 LLM이 판단한 핵심 토픽(primary)을 먼저 보여 줍니다.
- **개인화**: 온보딩 선호와 탐색 행동을 반영하며, 강도를 0~3단계로 조절합니다.
- **경로 설명 (RAG)**: 선택한 경로의 관계와 근거를 모아 LLM으로 설명합니다. 근거가 맞는지 검증하고 결과는 캐시합니다.
- **AI 추천**: 그래프 관계와는 별개로 LLM이 제안하는 작품을 보여 주는 선택 기능입니다.

## 폴더 구조

| 폴더 | 내용 |
|---|---|
| `service/` | FastAPI 백엔드, 구조적·맥락적 Provider, 개인화, RAG, React 프론트엔드 |
| `pipeline/` | 증분 보강 파이프라인(`pipeline.runner`), 운영 배포 패키지 생성과 적용(`pipeline.deployment`), 서빙 add-on |
| `stages/` | 파이프라인 단계 코드: 토픽 임베딩, B03 토픽-개념 연결, B04 토픽-토픽 관계, 시대, 랭킹, 개념 사전 정합성, 한국어 라벨 |
| `enrichment/` | 토픽 추출 큐와 워커, 도서 토픽 v2 추출과 게시, 토픽 v3 프롬프트와 입력, 위키·위키데이터 문맥, GPT OAuth 클라이언트 |
| `topic_priority/` | 토픽 특징, 영화·드라마 중요도 LLM 판정, 토픽 중요도 내보내기, 도서 증분 코퍼스 |
| `ops/` | 백엔드·프론트엔드 배포 스크립트, 도서 v2 배치 실행, 운영 설정 SQL |
| `infra/airflow/dags/` | 준비(prepare), 배포(deploy), 야간 증분(nightly) DAG |
| `docs/` | 배포용 SQL과 문서 |

모든 파일 첫 줄에 어떤 코드인지 영어 주석으로 적어 두었습니다.

## 문서

| 문서 | 내용 |
|---|---|
| [서비스 구조](docs/service.md) | API, 탐색 정책, 개인화, 경로 설명, AI 추천, 프론트엔드 |
| [토픽 추출 워커](docs/extraction-worker.md) | 공용 DB에서 전처리와 토픽 추출 돌리기 |
| [GCP 공용 DB](docs/gcp-postgresql.md) | SSH 터널, pgAdmin, 권한 |
| [평면 서빙 모드](docs/serving-flat-mode.md) | 1GB 운영 DB용 배포 방식과 전환 기록 |
| [예전 경로 대응표](docs/migration.md) | 예전 폴더에서 옮겨 온 위치 |

## 데이터 흐름

1. **추출**: 작품 정보와 위키 문맥으로 입력을 만들고, LLM이 토픽과 시대 정보를 추출합니다. 도서는 `enrichment/book_v2`, 영화·드라마는 `enrichment/extraction`이 담당합니다.
2. **증분 파이프라인**: 새 추출 결과를 가져와 임베딩, B03, B04, 시대, 그래프, 랭킹, 검증을 차례로 실행합니다. 끝난 단계는 다시 실행하지 않습니다.
3. **토픽 중요도**: 영화·드라마 중요도와 도서 v2 결과를 합쳐 중요도 표를 만듭니다.
4. **배포**: 운영 DB와 비교해 바뀐 부분만 SQL 패키지로 만들고, 승인을 받은 뒤 한 트랜잭션으로 적용합니다.

야간 DAG가 1~4를 단계별로 실행하며, 운영 DB에 쓰는 두 단계는 승인 파일이 있어야 진행됩니다.

## 실행

모든 명령은 저장소 루트에서 실행합니다. Python 3.14와 [uv](https://docs.astral.sh/uv/)를 사용합니다.

```bash
uv sync                 # 로컬 임베딩 계산이 필요하면 uv sync --group ml
cp .env.example .env    # 값 채우기
docker compose up -d    # 로컬 PostgreSQL(5433), pgAdmin
```

백엔드와 프론트엔드:

```bash
uv run python -X utf8 -m uvicorn service.backend.main:app --port 8000
cd service/frontend && npm install && npm run dev
```

파이프라인:

```bash
uv run python -m pipeline.runner --run-dir RUN_DIR --step run --through validate --commit
uv run python -m pipeline.deployment.runner --run-dir RUN_DIR --step build --parent-baseline BASELINE_DIR
```

도서 토픽 v2 추출:

```bash
uv run python -m enrichment.book_v2.run --ids-csv IDS.csv --out OUT_DIR
```

테스트:

```bash
uv run python -m unittest discover -s service -p 'test_*.py' -t .
```

## 환경변수

| 변수 | 용도 |
|---|---|
| `INTEGRATED_DATABASE_NAME` | 서비스가 연결할 통합 DB 이름 (연결 시 일치 여부 확인) |
| `SERVICE_READ_DSN`, `SERVICE_WRITE_DSN` | 서비스 조회용, 사용자 데이터 저장용 DB 계정 |
| `DATABASE_URL`, `ENRICHMENT_DB_DSN` | 데이터 구축과 파이프라인용 로컬 DB |
| `RAG_LLM_ENABLED`, `SOMSOM_BASE_URL`, `SOMSOM_API_KEY`, `SOMSOM_LLM_MODEL` | 경로 설명 LLM |
| `AI_RECOMMENDATION_ENABLED` | AI 추천 기능 켜기 |
| `AF05_SERVING_MODE` | 배포 서빙 모드 (`flat` 권장) |

생성되는 데이터와 로그는 모두 `data/` 아래에 저장되며 git에는 올리지 않습니다.
