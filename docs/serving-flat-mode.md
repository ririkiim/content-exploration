# 평면 서빙 모드

**한국어** | [English](serving-flat-mode.en.md)

운영 DB는 GCP e2-micro(메모리 1GB)에서 돌아갑니다. 평면 서빙 모드는 이 서버에서 조회를 가볍게 하고, 서비스에 쓰지 않는 갱신을 줄이기 위한 배포 방식입니다. 2026-12-14부터 운영은 이 모드로 돌고 있습니다.

## 1. 하는 일

- 서비스 뷰 15개(`service_api_v1.*`)가 JSONB 없는 평면 테이블 `serving_lite_v1.node_flat`, `edge_flat`을 읽습니다. 뷰 이름, 컬럼, 결과는 그대로라 앱 코드는 바뀌지 않습니다.
- 운영의 원본 그래프 테이블 `graph_store_v1.node`, `edge`는 전환 시점 상태로 고정합니다. 배포 때마다 실행 메타 때문에 수만 행이 다시 쓰이던 일이 사라집니다.
- 로컬 DB는 원본 테이블과 원래 뷰를 그대로 둡니다. 로컬이 전체 원본이자 되돌릴 기준입니다.

## 2. 모드 고르기

Airflow `content_exploration_prepare` DAG의 `serving_mode` 파라미터로 고르고, 배포 코드에는 환경변수 `AF05_SERVING_MODE`로 전달됩니다. 기본값은 `flat`입니다.

| 직전 → 이번 | 하는 일 |
|---|---|
| graph → flat | 전환: 평면 테이블 생성과 전체 적재, `ANALYZE`, 뷰 15개 교체, 원본 그래프 테이블 권한 복사 |
| flat → flat | 평면 테이블 변경분만 적용, 원본 그래프 테이블이 전환 시점과 같은지 확인 |
| flat → graph | 복귀: 원본 그래프 테이블을 로컬과 같게 따라잡고 뷰를 원래 정의로 복원 |

직전 모드는 직전 기준선(baseline)에 평면 테이블이 있는지로 판단합니다.

## 3. 코드

| 파일 | 역할 |
|---|---|
| `pipeline/deployment/serving_flat.py` | 로컬 평면 테이블 재생성, 운영 테이블 생성, 뷰 교체와 복원 SQL |
| `pipeline/deployment/sql/serving_flat_build.sql` | 로컬 원본으로 평면 테이블을 만드는 SQL |
| `pipeline/deployment/sql/serving_flat_views.sql` | 평면 테이블을 읽는 뷰 15개 |
| `pipeline/deployment/build_delta.py` | flat 모드에서 원본 그래프 비교를 건너뛰고, 평면 테이블 행 수를 로컬 뷰와 대조 |
| `pipeline/deployment/build_dml.py` | 빈 평면 테이블의 첫 적재를 CSV `COPY`로 처리 |
| `pipeline/deployment/build_deploy.py` | 모드별 뷰 상태 확인, 전환과 복원 SQL, 무결성 검사 |
| `pipeline/deployment/advance_baseline.py` | 기준선에 평면 테이블을 넣거나 뺌 |

## 4. 고정 기간에 다른 점

`service_api_v1.eligible_edge.properties`(JSONB 묶음 컬럼)는 전환 시점 값을 보여 줍니다. 전환 뒤에 생긴 관계는 NULL입니다. 서비스가 쓰는 키 11개는 평면 테이블의 일반 컬럼에서 읽으므로 항상 최신이고, 이 묶음 컬럼은 앱과 운영 객체 어디에서도 읽지 않습니다. 복귀하면 다시 로컬과 같아집니다.

## 5. 주의

- 전환 회차는 약 96만 행을 처음 적재합니다. 1GB 서버에서는 오래 걸리니 새벽에 적용하세요.
- 기존 스키마와 원본 테이블은 지우지 않습니다. 복귀 뒤에도 평면 테이블은 운영에 남는데, 다시 flat으로 전환하려면 남은 평면 테이블을 먼저 정리해야 합니다.

## 6. 운영 전환 기록 (2026-12-14 KST)

- 1차 적용은 edge_flat 77만 행을 JSONB 스테이징으로 처음 적재하다가 문장 제한 20분을 넘겨 전체 롤백됐습니다. 첫 적재를 CSV `COPY`로 바꿔 해결했습니다(로컬 77만 행 8초).
- 2차 적용은 02:14에 시작해 02:57에 커밋됐습니다(43분, 패키지 59MB).
- 직후 뷰 15개가 `permission denied for table edge_flat`로 약 10분 실패했습니다. 평면 테이블에 그래프 테이블과 같은 권한을 줘서 복구했고, 지금은 전환 DDL이 권한을 자동으로 복사합니다.
- 전환 뒤 `eligible_edge` 조회는 출발 키 하나 기준 약 1.1초에서 23ms로 줄었습니다.

로컬 리허설(4회 연속: 전환, 증분 2회, 복귀)에서는 매 회차 뷰 15개와 MV 3개 결과가 로컬과 같았고, 원본 그래프 테이블을 고정해 회차당 약 7만 행의 운영 갱신을 피했습니다.
