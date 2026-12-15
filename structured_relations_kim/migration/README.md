# 구조화 관계 마이그레이션 및 탐색 Provider

기준: 2026-12-01 / `structured-v6`

영화·드라마·도서의 출처 기반 구조화 관계를 통합 DB에 정비하고, 관계 기반 탐색 엔진에서 사용할 양방향 후보 조회 기능을 구현했다. 01–06 단계는 데이터 구축 작업으로 완료되었으며, 서비스에서는 07 Provider를 읽기 전용으로 호출한다.

## 1. DB 환경 및 작업 범위

| 구분 | 로컬 DB 이름 |
|---|---|
| 기존 작업 DB | `backup_20261030` |
| 팀원 백업을 복원한 통합 DB | `content_exploration_shared_20261128` |

`.env`에는 기존 `DATABASE_URL`과 `LEGACY_DATABASE_NAME`, `INTEGRATED_DATABASE_NAME`을 설정한다. 로컬 DB 이름은 배포 환경에 맞게 변경한다. 마이그레이션 당시 기존 DB를 보존했으며, 통합 DB는 팀원의 원격 DB 자체가 아닌 로컬 복원본이다. 따라서 코드 커밋만으로 팀원 DB에 변경 데이터가 반영되지는 않는다. 데이터 공유 시 변경분 또는 갱신된 백업을 별도로 전달하고 검증해야 한다.

## 2. 마이그레이션 작업 이력 (완료)

| 단계 | 작업 | 결과 |
|---|---|---|
| 01 / 01_2 | 기존 도서·판본과 통합 도서 매핑 | 기존 923권 중 678권 ISBN 매칭, 미매칭 244권, ISBN 없음 1권. 추가 제목·저자 검토에서 자동 매칭 없음 |
| 02 | 기존 저자 관계 및 근거 이전 | 저자 관계 593건, 근거 598건 신규 적재. 정책·상태 충돌 10개 그룹 보류 |
| 03 | 기존 도서–원작 관계 이전 | `represents_work` 6건 및 근거 6건 적재, 미매칭 2건 제외 |
| 04_1 | 기존 저자 권위정보를 이용한 통합 도서 확장 | 후보 1,762건 중 검증 1,139건(ISBN 직접 1,123 / 권위정보·제목 16), 검토 대상 623건 |
| 04_2 | 검증된 저자 관계 적재 | 신규 관계 1,139건, 근거 1,341건. 기존 PERSON 재사용 |
| 05_1–05_3 | 도서 저자와 영화·드라마 인물 동일성 검토 및 통합 | 278개 비교 후보 검토, 승인된 7쌍 canonical 연결 추가 |
| 06 | 구조화 관계 상태값 일괄 정비 | content_entity 299,571행 갱신, 상태 로그 774,843건, WRITTEN_BY 142행 갱신. 재실행 계획 0건 |
| 07_1 / 07_2 | 읽기 전용 후보 Provider 및 CLI | 양방향 탐색, 점수화, 관계별 상한, 실제 DB 및 개인화 회귀 테스트 완료 |

미매칭 도서와 불확실한 저자 후보는 추가 수집 없이 보류했다. 이전 근거의 판본 ID 등은 매핑하고 원본 정보는 `_legacy_migration`에 보존했다. 기존 상태 로그 전체를 복제한 것은 아니다. 04_2, 05_3, 06은 dry-run/test-apply/apply 절차를 지원하며, 06은 staging/COPY 및 집합 기반 갱신으로 처리했다. 완료된 적재 스크립트를 서비스 요청에서 호출하지 않는다.

### 주요 DB 변경

- `public.content_entity`, `public.content_entity_evidence`: 저자·원작 관계 및 출처 근거 추가, 상태 정비.
- `public.entity`: 동일 인물의 `canonical_entity_id` 갱신. 기존 물리 ID와 관계는 보존.
- `public.entity_relation`: `WRITTEN_BY` 상태 정비(탐색 비활성 유지).
- `public.content_entity_status_log`: 상태 변경 이력 추가.
- metadata 근거 중복 방지: `uq_evidence_metadata_ref` 부분 유니크 인덱스 추가. 키는 `(content_entity_id, source_name, source_group, source_ref)`, `NULLS NOT DISTINCT`, 조건은 `evidence_type='metadata'`. 동일 키의 상이한 근거는 충돌 검토 필요.

### 마이그레이션 완료 당시 구조화 관계 현황

| 콘텐츠 유형 | 관계 | 건수 |
|---|---|---:|
| movie / tv | cast | 177,583 |
| movie / tv | director | 34,250 |
| movie / tv | screenwriter | 23,022 |
| movie / tv | original_author | 2,696 |
| movie / tv | genre | 61,935 |
| movie | original_story | 131 |
| book | author | 1,732 |
| book | represents_work | 6 |
| 합계 | | 301,355 |

위 301,355건은 verified / checked / next_hop_eligible=true 상태이다. WRITTEN_BY 142건은 verified / checked이지만 next_hop_eligible=false이다. 검증은 출처·식별자·정책 기반 검증을 포함하며 전건 수동 검토를 의미하지 않는다. 통합 도서 42,717권 중 구조화 관계 보유 도서는 1,724권(4.04%)이다. 나머지 도서는 개념·토픽 등 다른 Provider를 활용할 수 있으며, 구조화 관계 부재가 전체 탐색 불가를 의미하지 않는다.

## 3. 탐색 필터 및 Canonical ID

Provider는 `public.content_entity`에서 다음 조건을 모두 만족하는 관계만 조회한다.

```sql
ce.fact_status = 'verified'
AND ce.evidence_status = 'checked'
AND ce.next_hop_eligible IS TRUE
AND ce.relation_basis = 'source_fact'
AND c.merge_status = 'ACTIVE'
```

영화: cast, director, screenwriter, original_author, original_story, genre. 드라마: cast, director, screenwriter, original_author, genre. 도서: author, represents_work. 인물 관계는 PERSON, 장르는 GENRE, 원작은 WORK 타입만 허용한다.

대표 ID는 `COALESCE(e.canonical_entity_id, e.entity_id)`로 해석한다. 역방향 조회는 대표 ID와 모든 구성원 ID를 포함한다. 노드 중복 제거, 경로 방문 검사, 개인화에서도 대표 ID를 사용한다. 기존 물리 관계 ID는 근거 추적용으로 보존한다. 마이그레이션 완료 당시 canonical 연결은 기존 3건과 신규 7건이다. 연쇄 canonical, 타입 불일치, 존재하지 않는 대표 ID는 허용하지 않는다.

예: 한강 `entity:120`과 구성원 `entity:23966`은 동일 노드로 해석한다. 영화 원작자 관계와 도서 저자 관계를 함께 조회할 수 있다.

## 4. 점수화 및 원작 관계 (structured-v6)

| 역할 | 정방향 | 역방향 |
|---|---:|---:|
| cast | .62 | .65 |
| director | .78 | .78 |
| screenwriter | .70 | .70 |
| original_author / author | .86 | .86 |
| original_story / represents_work / original_work | .92 | .92 |
| genre | .38 | .40 |

raw = min(1, base + role_bonus + .04 × expandable + .04 × cross_media). 배우 순서 보너스는 .18/(1+order/3), 영화 KMDb 우선/TMDb 대체, TV TMDb. 장르 정방향 보너스는 .18 × log((N+1)/(df+1))/log(N+1), N은 해당 매체의 적격 장르 보유 콘텐츠 수. 여러 관계는 최대 점수 사용, 물리 근거는 모두 보존한다. DB score 적재 없음.

- WORK와 활성 도서가 검증된 represents_work로 연결되면 영화↔도서를 가상 original_work 관계로 직접 표시한다. 두 물리 content_entity ID를 보존하며 화면상 1-hop이다. 원작/각색 작품 라벨 사용.
- 매칭된 WORK는 콘텐츠로 해석한 뒤 중복·방문·개인화·경로 검증을 수행한다. 제목만으로 매칭하지 않는다. 복수 도서 매핑의 모호성은 오류로 처리한다.
- 미매칭 WORK는 종료 노드이며 최종 후보 최대 1개. represents_work 및 WRITTEN_BY는 독립 탐색 방향으로 노출하지 않는다.
- 예: 영화 49640 → 도서 86292, 물리 관계 300314 및 301716, 중간 WORK 54793. 역방향도 지원.

## 5. Provider 호출 및 후보 정책

```python
from importlib import import_module
provider = import_module('structured_relations.migration.07_1_structured_candidates')
candidates = provider.get_structured_candidates(
    conn, ['content:49640'], limit=6, stats=stats,
    visited_node_keys=visited_node_keys,
)
```

`stats`는 genre_stats(conn) 결과를 서버에서 재사용한다(TTL 3600초). dict-row 연결 및 읽기 전용 트랜잭션 사용. 방문 제외는 점수화 전 SQL에 반영한다. 정방향 cast 최대 5, 그 외 역할별 최대 10, 복수 역할 후보는 모든 해당 상한에 집계한다. 관계 대표 우선 확보 후 점수순 충원. 기본 Pool 최대 6, 최종 최대 3은 서비스 계층 담당. raw를 base로 사용하며 다른 Provider와 직접 점수 경쟁하지 않는다.

반환: node(key/kind/id/label/세부 유형), from_key, depth, provider, score(raw/calibrated/version/features), relations(role/role_label/direction/edge_refs 등), is_expandable, terminal_reason. 물리 근거 ID는 public.content_entity의 ID이며 원작 가상 관계는 양쪽 ID를 포함한다. 구조화 확장 가능 여부는 전체 맥락 확장 가능 여부와 구별한다.

Provider 자체는 hop 제한 및 전체 경로 검증을 담당하지 않는다. 기본 limit=6이며 직접 호출 시 1~100을 허용하지만 서비스는 최대 6개만 요청한다. API에서 최대 10-hop, 세션 방문 제외 및 실제 연결 검증을 수행한다. 맥락 Provider는 아직 미통합이다.

## 6. 검증 및 운영

12/1 구조화 Provider 소스 및 DB 변경 없이 개인화 강도와 다양성 정책을 서비스 계층에 적용했다. 기존 마이그레이션 재실행 불필요. 실제 DB/HTTP 검증: 백엔드 13/13, 관계 상세 및 가상 원작 12/12, 강도별 8/8 및 잘못된 강도 5/5 통과. 단일 로컬 검증이며 전체 부하 테스트가 아니다.

[개인화 README](../../service/personalization/README.md) · [RAG README](../../service/rag/README.md) · [전체 README](../../README.md)
