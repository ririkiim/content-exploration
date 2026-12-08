# 콘텐츠 전처리 및 LLM 토픽 추출 가이드

## 1. 실행 전 준비

- 프로젝트의 공용 DB 대응 최신 코드를 사용한다.
- 기존 Python 및 uv 실행 환경을 준비한다.
- 개인별 GCP 계정으로 SSH 터널을 연결한다.
- 개인별 PostgreSQL 계정과 기존 LLM 인증을 준비한다.

SSH 터널 연결 방법은 GCP 운영 가이드를 참고한다.

## 2. Windows 환경변수 설정

프로젝트 루트에서 PowerShell을 실행한다.

```powershell
$DbName = Read-Host "데이터베이스 이름"
$DbUser = Read-Host "DB 사용자 이름"

$env:ENRICHMENT_DB_DSN = "host=127.0.0.1 port=15434 dbname=$DbName user=$DbUser connect_timeout=10 options='-c statement_timeout=90000 -c lock_timeout=5000'"

$env:PGPASSWORD = ([System.Net.NetworkCredential]::new("", (Read-Host "DB 비밀번호" -AsSecureString))).Password

$env:ENRICHMENT_PROFILE = "somsom6"
```

기존 솜솜 인증 정보는 그대로 사용한다.

## 3. macOS 환경변수 설정

Bash 환경에서 실행한다.

```bash
read -r -p "데이터베이스 이름: " DB_NAME
read -r -p "DB 사용자 이름: " DB_USER
read -r -s -p "DB 비밀번호: " PGPASSWORD
echo

export PGPASSWORD

export ENRICHMENT_DB_DSN="host=127.0.0.1 port=15434 dbname=$DB_NAME user=$DB_USER connect_timeout=10 options='-c statement_timeout=90000 -c lock_timeout=5000'"

export ENRICHMENT_PROFILE=oauth
```

기존 OAuth 인증 환경은 그대로 사용한다.

## 4. 추출 프로필

| 프로필 | 현재 구성 번호 | 인증 방식 |
|---|---:|---|
| oauth | 5 | ChatGPT OAuth |
| somsom6 | 4 | 솜솜 API |

구성 번호는 현재 운영 DB 기준이다.

Worker의 프로필과 작업 큐의 구성 해시가 일치해야
해당 작업을 처리할 수 있다.

두 개발자의 DB 권한은 동일하며 콘텐츠 유형별 분리는
작업 분담을 위한 운영 설정이다.

## 5. 실제 DB 접속 확인

```bash
uv run --no-sync python -c "import os, psycopg; c=psycopg.connect(os.environ['ENRICHMENT_DB_DSN']); print(c.execute('SELECT current_database(), current_user').fetchone()); c.close()"
```

공용 DB 이름과 본인의 로그인 계정이 맞는지 확인한다.

## 6. 도서 추출 실행

첫 실행은 반드시 1건으로 검증한다.

```bash
uv run --no-sync python -u build_relations/enrichment_v2/production/08_extraction_worker.py --target book --limit 1 --run
```

성공 확인 후 100건 단위로 처리한다.

```bash
uv run --no-sync python -u build_relations/enrichment_v2/production/08_extraction_worker.py --target book --limit 100 --run
```

현재 처리 가능한 전체 도서 큐를 실행하려면:

```bash
uv run --no-sync python -u build_relations/enrichment_v2/production/08_extraction_worker.py --target book --run
```

사용량 및 처리 시간을 고려하여 소량 실행부터 시작한다.

limit은 성공 건수가 아니라 처리 시도 건수이다.

## 7. 영화 추출 실행

oauth 프로필을 사용하는 현재 영화 큐의 실행 예시이다.

```bash
uv run --no-sync python -u build_relations/enrichment_v2/production/08_extraction_worker.py --target all --limit 100 --run
```

all은 해당 프로필과 일치하는 모든 대상에 적용될 수 있다.
다른 콘텐츠 유형을 등록한 이후에는 --help로 지원되는
대상 옵션을 확인하고 필요한 유형을 지정한다.

## 8. 신규 도서 전처리 등록

공용 DB에 이미 저장된 도서 중 입력 생성이 필요한
콘텐츠를 선택한다.

### 등록 대상 확인

```bash
uv run --no-sync python build_relations/enrichment_v2/production/05_enqueue_books.py --stage preparation --target book --config-id 4 --limit 100
```

### 실제 큐 등록

```bash
uv run --no-sync python build_relations/enrichment_v2/production/05_enqueue_books.py --stage preparation --target book --config-id 4 --limit 100 --run
```

### 전처리 Worker 실행

```bash
uv run --no-sync python -u build_relations/enrichment_v2/production/07_prepare_worker.py --target book --limit 100 --run
```

전처리 성공 시 입력 데이터가 공용 DB에 저장되고
추출 작업이 자동으로 등록된다.

전처리 단계에서는 LLM을 호출하지 않는다.
필요한 외부 위키 조회는 발생할 수 있다.

## 9. 기존 입력 데이터의 추출 작업 추가 등록

전처리가 완료된 도서는 입력 생성 없이
추출 큐에 직접 등록할 수 있다.

### 등록 대상 확인

```bash
uv run --no-sync python build_relations/enrichment_v2/production/05_enqueue_books.py --stage extraction --target book --config-id 4 --limit 100
```

### 실제 등록

```bash
uv run --no-sync python build_relations/enrichment_v2/production/05_enqueue_books.py --stage extraction --target book --config-id 4 --limit 100 --run
```

--run을 생략한 등록 명령은 확인용 실행이며
큐를 변경하지 않는다.

## 10. 작업 진행 현황

```sql
SELECT config_id, status, COUNT(*) AS count
FROM enrichment.extraction_job
GROUP BY config_id, status
ORDER BY config_id, status;
```

전처리 작업 현황:

```sql
SELECT status, priority_group, COUNT(*) AS count
FROM enrichment.preparation_job
GROUP BY status, priority_group
ORDER BY status, priority_group;
```

현재 실행 중인 추출 작업:

```sql
SELECT job_id,
       config_id,
       worker_id,
       attempt_count,
       lease_until
FROM enrichment.extraction_job
WHERE status = 'RUNNING';
```

## 11. 동시 작업 및 장애 복구

- FOR UPDATE SKIP LOCKED로 동일 작업의 중복 획득을 방지한다.
- Lease를 사용하여 작업 소유권 및 만료 여부를 관리한다.
- 연결 중단 시 실행 상태와 Lease를 먼저 확인한다.
- 정상 실행 중인 작업의 상태를 임의로 변경하지 않는다.
- 현재 Lease 복구 로직은 다른 구성의 만료 작업도 복구할 수 있다.

## 12. 종료 및 보안

Windows PowerShell:

```powershell
Remove-Item Env:PGPASSWORD,Env:ENRICHMENT_DB_DSN,Env:ENRICHMENT_PROFILE -ErrorAction SilentlyContinue
```

macOS:

```bash
unset PGPASSWORD ENRICHMENT_DB_DSN ENRICHMENT_PROFILE
```

Worker 종료 후 SSH 터널을 종료한다.

접속 비밀번호 및 API 인증 정보를 Git에 저장하지 않는다.
공용 DB 접속 환경변수는 현재 실행 세션에서만 사용한다.

## 13. 데이터 동기화

LLM 결과와 전처리 입력은 공용 DB에 저장된다.

신규 추출 결과가 물리화된 그래프에 자동 반영되는 것은 아니다.
그래프 및 서비스 갱신 전 공용 DB의 신규 결과를
로컬 환경에 동기화해야 한다.

공용 DB를 기존 로컬 백업으로 덮어쓰지 않는다.

## 14. 검증 범위

완료:

- 공용 DB 실제 인증 및 접속
- OAuth 영화 토픽 추출과 결과 저장
- 두 계정의 동시 작업 잠금
- 동일 작업의 중복 획득 방지
- 도서 전처리 및 추출 큐 실제 등록
- 도서 전처리 및 추출 작업 자동 등록
- 원본 콘텐츠 직접 수정 권한 차단

추가 검증:

- Windows PC 실제 접속
- 솜솜 API를 이용한 실제 토픽 추출
- 두 PC의 전체 Worker 동시 실행
- 신규 결과의 로컬 증분 동기화
- 운영 DB 정기 백업 및 복원 검증
