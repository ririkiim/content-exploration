# GCP 공용 PostgreSQL 가이드

**한국어** | [English](gcp-postgresql.en.md)

팀원 각자가 자기 PC에서 전처리와 토픽 추출을 돌리고, 결과는 GCP의 공용 PostgreSQL에 모읍니다. 임베딩, 개념 사전, 그래프 재생성 같은 무거운 계산은 로컬 DB에서 합니다.

## 1. 환경

| 항목 | 값 |
|---|---|
| 서버 | GCP Compute Engine, Docker |
| DB | PostgreSQL 18 + pgvector |
| 서버 DB 포트 | 5434 (외부 공개 안 함) |
| 로컬 터널 포트 | 15434 |
| 접속 | SSH 터널, SCRAM-SHA-256 인증 |

프로젝트 ID, 인스턴스 이름, DB 이름, 계정과 비밀번호는 팀 안에서 따로 전달합니다.

## 2. SSH 터널

macOS:

```bash
read -r -p "GCP 프로젝트 ID: " PROJECT
read -r -p "인스턴스 이름: " INSTANCE
read -r -p "영역(zone): " ZONE
gcloud compute ssh "$INSTANCE" --project="$PROJECT" --zone="$ZONE" -- -N \
  -L 127.0.0.1:15434:127.0.0.1:5434 \
  -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3
```

Windows (PowerShell):

```powershell
$Project = Read-Host "GCP 프로젝트 ID"
$Instance = Read-Host "인스턴스 이름"
$Zone = Read-Host "영역(zone)"
gcloud compute ssh $Instance --project=$Project --zone=$Zone -- -N -L 127.0.0.1:15434:127.0.0.1:5434
Test-NetConnection 127.0.0.1 -Port 15434   # 다른 창에서 포트 확인
```

DB 작업 중에는 터널 창을 열어 둡니다. 포트가 열려 있다고 DB 로그인까지 된다는 뜻은 아니니, 실제 접속은 따로 확인하세요.

## 3. pgAdmin 연결

Servers → Register → Server에서 아래처럼 등록합니다. 이미 외부 SSH 터널을 쓰니 pgAdmin의 SSH Tunnel 설정은 끕니다.

| 항목 | 값 |
|---|---|
| Host | 127.0.0.1 (Docker의 pgAdmin이면 `host.docker.internal`) |
| Port | 15434 |
| Maintenance database | 따로 전달 |
| Username, Password | 개인 계정 |

접속 후 `SELECT current_database(), current_user, version();`로 확인합니다.

## 4. 권한

- 각자 개인 로그인 계정을 씁니다. 관리자 계정은 공유하지 않습니다.
- 개인 계정은 토픽 추출과 작업 등록만 할 수 있고, 원본 콘텐츠는 직접 고칠 수 없습니다.
- 영화와 도서 분담은 워커 설정으로 나눕니다.

권한 SQL은 DB를 새로 만들 때만 관리자 계정으로 순서대로 실행합니다 (`psql -v ON_ERROR_STOP=1`). 지금 운영 DB에는 이미 적용되어 있습니다.

1. [sql/01_content_lock.sql](sql/01_content_lock.sql): 원본 콘텐츠 행 잠금 함수
2. [sql/02_enrichment_permissions.sql](sql/02_enrichment_permissions.sql): 추출과 작업 등록 권한

개인 계정을 만들 때는 `service_read`, `enrichment_worker`, `enrichment_enqueue` 역할을 부여합니다.

## 5. 보안

비밀번호, API 키, OAuth 토큰, SSH 개인 키는 git에 올리지 않습니다. 접속 설정을 바꾼 뒤에는 DB 이름과 사용자를 확인하고 워커를 실행하세요.

다음 단계: [토픽 추출 워커 가이드](extraction-worker.md)
