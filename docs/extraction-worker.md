# 토픽 추출 워커 가이드

**한국어** | [English](extraction-worker.en.md)

각자 PC에서 콘텐츠 전처리와 LLM 토픽 추출을 돌리고, 결과를 GCP 공용 PostgreSQL에 저장하는 방법입니다. 코드는 `enrichment/extraction/`에 있고, 모든 명령은 저장소 루트에서 실행합니다.

## 1. 준비

- `uv sync`로 Python 환경을 준비합니다.
- [GCP 공용 DB 가이드](gcp-postgresql.md)대로 SSH 터널을 엽니다 (로컬 15434 포트).
- 개인 PostgreSQL 계정과 LLM 인증(ChatGPT OAuth 또는 솜솜 API)을 준비합니다.

## 2. 환경변수

macOS (bash, zsh):

```bash
read -r -p "DB 이름: " DB_NAME
read -r -p "DB 사용자: " DB_USER
read -r -s -p "DB 비밀번호: " PGPASSWORD; echo
export PGPASSWORD
export ENRICHMENT_DB_DSN="host=127.0.0.1 port=15434 dbname=$DB_NAME user=$DB_USER connect_timeout=10 options='-c statement_timeout=90000 -c lock_timeout=5000'"
export ENRICHMENT_PROFILE=oauth
```

Windows (PowerShell):

```powershell
$DbName = Read-Host "DB 이름"
$DbUser = Read-Host "DB 사용자"
$env:ENRICHMENT_DB_DSN = "host=127.0.0.1 port=15434 dbname=$DbName user=$DbUser connect_timeout=10 options='-c statement_timeout=90000 -c lock_timeout=5000'"
$env:PGPASSWORD = ([System.Net.NetworkCredential]::new("", (Read-Host "DB 비밀번호" -AsSecureString))).Password
$env:ENRICHMENT_PROFILE = "somsom6"
```

접속 확인:

```bash
uv run python -c "import os, psycopg; c=psycopg.connect(os.environ['ENRICHMENT_DB_DSN']); print(c.execute('SELECT current_database(), current_user').fetchone())"
```

## 3. 추출 프로필과 구성 번호

| 프로필 | 인증 | 모델 |
|---|---|---|
| `oauth` | ChatGPT OAuth | gpt-6-sol |
| `somsom6` | 솜솜 API | gpt-6-sol |

작업 큐의 작업은 구성 번호(`config_id`)에 묶여 있고, 워커는 자기 프로필의 구성 해시와 같은 작업만 처리합니다. 워커를 실행할 때는 `--config-id`를 꼭 넘겨야 합니다.

`oauth` 구성 해시에는 `oauth_runner.py`와 `enrichment/llm/oauth_transport.py` 소스가 포함됩니다. 이 파일들이 바뀌면 해시도 바뀌므로, 워커를 돌리기 전에 새 구성을 등록하고 그 번호를 씁니다.

```bash
uv run python -m enrichment.extraction.register_oauth_config        # 확인만
uv run python -m enrichment.extraction.register_oauth_config --run  # 실제 등록, config_id 출력
```

## 4. 도서 전처리 등록과 실행

`--run`이 없으면 대상만 보여 주고 큐는 바꾸지 않습니다.

```bash
uv run python -m enrichment.extraction.enqueue_books --stage preparation --target book --config-id ID --limit 100
uv run python -m enrichment.extraction.enqueue_books --stage preparation --target book --config-id ID --limit 100 --run
uv run python -m enrichment.extraction.prepare_worker --target book --config-id ID --limit 100 --run
```

전처리는 LLM을 부르지 않지만 위키 조회는 할 수 있습니다. 전처리가 끝나면 입력이 공용 DB에 저장되고 추출 작업이 자동으로 등록됩니다.

전처리가 이미 끝난 도서는 추출 큐에 바로 넣을 수 있습니다.

```bash
uv run python -m enrichment.extraction.enqueue_books --stage extraction --target book --config-id ID --limit 100 --run
```

영화와 드라마는 `enrichment.extraction.enqueue_contents`로 등록합니다.

## 5. 추출 실행

처음에는 꼭 1건으로 확인하고, 그다음 100건 단위로 늘립니다. `--limit`은 성공 건수가 아니라 시도 건수입니다.

```bash
uv run python -u -m enrichment.extraction.extraction_worker --target book --config-id ID --limit 1 --run
uv run python -u -m enrichment.extraction.extraction_worker --target book --config-id ID --limit 100 --run
```

`--target`은 `movie`, `tv`, `book`, `book-fiction`, `book-nonfiction` 등에서 고릅니다. 쓰기(`--run`)에는 `all`을 쓸 수 없습니다. `--watch`를 붙이면 큐를 계속 기다립니다.

실패한 작업은 `enrichment.extraction.requeue_failed`로 다시 큐에 넣습니다.

## 6. 진행 현황

```sql
SELECT config_id, status, COUNT(*) FROM enrichment.extraction_job GROUP BY 1, 2 ORDER BY 1, 2;
SELECT status, priority_group, COUNT(*) FROM enrichment.preparation_job GROUP BY 1, 2 ORDER BY 1, 2;
SELECT job_id, config_id, worker_id, attempt_count, lease_until FROM enrichment.extraction_job WHERE status = 'RUNNING';
```

## 7. 동시 실행과 장애 복구

- 여러 워커가 동시에 돌아도 `FOR UPDATE SKIP LOCKED`로 같은 작업을 두 번 가져가지 않습니다.
- 작업 소유권은 lease로 관리합니다. 연결이 끊기면 먼저 `RUNNING` 상태와 `lease_until`을 확인하세요.
- 정상 실행 중인 작업의 상태는 손으로 바꾸지 마세요.

## 8. 마무리와 보안

```bash
unset PGPASSWORD ENRICHMENT_DB_DSN ENRICHMENT_PROFILE
```

```powershell
Remove-Item Env:PGPASSWORD,Env:ENRICHMENT_DB_DSN,Env:ENRICHMENT_PROFILE -ErrorAction SilentlyContinue
```

워커가 끝나면 SSH 터널도 닫습니다. 비밀번호와 API 인증 정보는 git에 올리지 마세요.

## 9. 결과 반영

추출 결과는 공용 DB에만 쌓이고 서비스 그래프에 바로 반영되지는 않습니다. 로컬 DB로 가져온 뒤 증분 파이프라인(`pipeline.runner`)과 배포(`pipeline.deployment.runner`)를 거쳐 운영에 나갑니다. 공용 DB를 로컬 백업으로 덮어쓰지 마세요.
