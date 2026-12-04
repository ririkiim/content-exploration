# 실행 환경

기본 환경은 프로젝트의 Python 버전과 기본 의존성을 사용한다. `uv sync`로 기본 환경을 준비하고 `uv run`으로 명령을 실행한다. 로컬 모델 계산이 필요한 경우 `uv sync --group ml`로 ML 의존성을 추가하고 `uv run --group ml`로 실행한다. 로컬 계산과 GCP 서비스 환경을 분리해 서비스에 불필요한 모델 의존성을 줄인다.

`.env.example`을 `.env`로 복사해 필요한 값을 직접 채운다. 기존 PostgreSQL 및 pgAdmin의 비밀번호를 각각 `POSTGRES_PASSWORD`와 `PGADMIN_DEFAULT_PASSWORD`에 추가해야 한다. Compose 설정 변경은 기존 볼륨에 저장된 데이터베이스 비밀번호를 변경하지 않는다. Neo4j 연결에는 `NEO4J_URI`, `NEO4J_USER`, `NEO4J_PASSWORD`, `NEO4J_DATABASE`를 사용한다.

일반 API는 `backend/main.py`의 FastAPI 앱을 실행한다. 추출 작업의 OAuth 실행 경로는 로컬 전용이며 일반 API 실행 경로와 구분한다. 일부 코드는 로컬 절대 경로, Apple MPS 또는 Unix `fcntl`에 의존한다. 기존 DB와 입력 스냅샷이 필요하므로 빈 DB에서 전체 결과를 재현할 수 있다고 보장하지 않는다.
