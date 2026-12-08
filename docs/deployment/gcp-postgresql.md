# GCP 공용 PostgreSQL 운영 가이드

## 1. 운영 목적

각 개발자가 자신의 PC에서 콘텐츠 전처리 및 LLM 토픽 추출을
실행하고, 처리 결과를 공용 PostgreSQL에 저장한다.

대규모 임베딩 계산, 개념 사전 구축, 그래프 재생성은
로컬 계산 환경에서 수행한다.

## 2. 운영 환경

| 항목 | 설정 |
|---|---|
| 클라우드 | GCP Compute Engine |
| 데이터베이스 | PostgreSQL 18 |
| 확장 모듈 | pgvector |
| 실행 환경 | Docker |
| GCP DB 포트 | 5434 |
| 로컬 터널 포트 | 15434 |
| 접속 방식 | SSH 터널 |
| DB 인증 | SCRAM-SHA-256 |

실제 프로젝트 ID, 인스턴스 이름, DB 이름, 로그인 계정 및
비밀번호는 팀 내부에서 별도로 전달한다.

PostgreSQL 포트는 인터넷에 직접 공개하지 않는다.

## 3. Windows SSH 터널 연결

PowerShell에서 실행한다.

```powershell
$Project = Read-Host "GCP 프로젝트 ID"
$Instance = Read-Host "GCP 인스턴스 이름"
$Zone = Read-Host "GCP 영역"

gcloud compute ssh $Instance --project=$Project --zone=$Zone -- -N -L 127.0.0.1:15434:127.0.0.1:5434
```

기존 GCP 계정 및 SSH 인증을 사용한다.
DB 작업 중에는 SSH 연결을 유지한다.

다른 PowerShell에서 터널 포트를 확인한다.

```powershell
Test-NetConnection 127.0.0.1 -Port 15434
```

포트 연결 확인은 실제 PostgreSQL 인증 성공을 의미하지 않는다.
별도의 DB 접속 검증이 필요하다.

## 4. macOS SSH 터널 연결

```bash
read -r -p "GCP 프로젝트 ID: " PROJECT
read -r -p "GCP 인스턴스 이름: " INSTANCE
read -r -p "GCP 영역: " ZONE

gcloud compute ssh "$INSTANCE" \
  --project="$PROJECT" \
  --zone="$ZONE" \
  -- -N \
  -L 127.0.0.1:15434:127.0.0.1:5434 \
  -o ExitOnForwardFailure=yes \
  -o ServerAliveInterval=30 \
  -o ServerAliveCountMax=3
```

위 명령어는 Bash 기준이다.

## 5. pgAdmin 등록

Servers 우클릭 후 Register → Server를 선택한다.

| 항목 | 설정 |
|---|---|
| Name | GCP Content Exploration PG18 |
| Host | 127.0.0.1 |
| Port | 15434 |
| Maintenance database | 별도 전달 |
| Username | 개인별 DB 계정 |
| Password | 별도 전달 |

위 Host는 PC에 직접 설치한 pgAdmin 기준이다.

Docker 기반 pgAdmin에서는 host.docker.internal을 사용할 수
있으나, Docker에서 호스트의 SSH 터널에 접근 가능한지
별도로 확인해야 한다.

이미 외부 SSH 터널을 사용하므로 pgAdmin의 SSH Tunnel은
비활성화한다.

접속 후 다음 쿼리를 실행한다.

```sql
SELECT current_database(),
       current_user,
       version();
```

## 6. 접근 권한

- 개인별 PostgreSQL 로그인 계정을 사용한다.
- 토픽 추출 및 신규 작업 등록 권한을 부여한다.
- 원본 콘텐츠에 대한 직접 수정 권한은 부여하지 않는다.
- 영화와 도서의 작업 분담은 Worker 설정으로 관리한다.
- 관리자 계정과 비밀번호는 공유하지 않는다.

권한 구성 SQL:

- [원본 콘텐츠 행 잠금 함수](sql/01_content_lock.sql)
- [추출 및 작업 등록 권한](sql/02_enrichment_permissions.sql)

SQL 파일은 DB 환경 재구성 시 관리자 계정에서
psql의 ON_ERROR_STOP 옵션을 활성화하여 순서대로 실행한다.

개인별 로그인 계정 생성, 비밀번호 설정 및 권한 그룹 연결은
관리자가 별도로 수행한다.

기존 service_read 역할이 존재하는 환경에서는 필요한 계정에
service_read, enrichment_worker, enrichment_enqueue를 부여한다.

현재 운영 DB에는 해당 설정이 이미 적용되어 있으므로
다시 실행할 필요가 없다.

## 7. 보안 주의사항

비밀번호, API 키, OAuth 토큰, SSH 개인 키는
Git 저장소에 포함하지 않는다.

접속 설정 변경 후 실제 데이터베이스 이름과 사용자 이름을
확인한 뒤 Worker를 실행한다.

## 8. 관련 문서

- [콘텐츠 전처리 및 LLM 추출 가이드](../guides/enrichment-worker.md)
