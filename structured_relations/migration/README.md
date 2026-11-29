# 구조화 관계 마이그레이션 및 탐색 Provider

기준: 2026-11-29 / `structured-v3`

영화·드라마·도서의 출처 기반 구조화 관계를 통합 DB에 정비하고, 관계 기반 탐색 엔진에서 사용할 양방향 후보 조회 기능을 구현했다. 01–06 단계는 데이터 구축 작업으로 완료되었으며, 서비스에서는 07 Provider를 읽기 전용으로 호출한다.

## 1. DB 환경 및 작업 범위

| 구분 | 로컬 DB 이름 |
|---|---|
| 기존 작업 DB | `backup_20261030` |
| 팀원 백업을 복원한 통합 DB | `content_exploration_shared_20261128` |

`.env`에는 기존 `DATABASE_URL`과 `LEGACY_DATABASE_NAME`, `INTEGRATED_DATABASE_NAME`을 설정한다. 로컬 DB 이름은 배포 환경에 맞게 변경한다. 기존 DB는 보존했으며, 통합 DB는 팀원의 원격 DB 자체가 아닌 로컬 복원본이다. 따라서 코드 커밋만으로 팀원 DB에 변경 데이터가 반영되지는 않는다. 데이터 공유 시 변경분 또는 갱신된 백업을 별도로 전달하고 검증해야 한다.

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

### 최종 구조화 관계 현황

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

대표 ID는 `COALESCE(e.canonical_entity_id, e.entity_id)`로 해석한다. 역방향 조회는 대표 ID와 모든 구성원 ID를 포함한다. 노드 중복 제거, 경로 방문 검사, 개인화에서도 대표 ID를 사용한다. 기존 물리 관계 ID는 근거 추적용으로 보존한다. 현재 canonical 연결은 기존 3건과 신규 7건이다. 연쇄 canonical, 타입 불일치, 존재하지 않는 대표 ID는 허용하지 않는다.

예: 한강 `entity:120`과 구성원 `entity:23966`은 동일 노드로 해석한다. 영화 원작자 관계와 도서 저자 관계를 함께 조회할 수 있다.

## 4. 점수화 (structured-v3)

| 역할 | 콘텐츠 → 엔티티 | 엔티티 → 콘텐츠 |
|---|---:|---:|
| cast | .62 | .65 |
| director | .78 | .78 |
| screenwriter | .70 | .70 |
| original_author | .86 | .86 |
| original_story | .92 | .92 |
| genre | .38 | .40 |
| author | .86 | .86 |
| represents_work | .92 | .92 |

`raw = min(1, base + role_bonus + 0.04 * expandable + 0.04 * cross_media)` (소수점 6자리 반올림).

- cast: `0.18 / (1 + billing_order / 3)`. 영화는 KMDb 우선, 없으면 TMDb; 드라마는 TMDb. 같은 출처 내 최소 유효 순서 사용. 순서가 없으면 보너스 0. 역방향 출연 작품에도 적용.
- genre: 정방향에서만 `0.18 * IDF`, `IDF = log((N+1)/(df+1))/log(N+1)`. N은 해당 매체의 적격 장르 관계 보유 콘텐츠 수, df는 해당 장르 콘텐츠 수. 역방향에서는 IDF 미적용.
- expandable: 방문 노드를 제외한 구조화 이웃 존재 및 hop 여유 여부. cross_media: 직전 콘텐츠 유형과 다른 매체로 연결될 수 있는지(역방향은 후보 콘텐츠 유형 비교). 이전 콘텐츠가 없는 시작 엔티티에는 cross_media 보너스 없음.
- 동일 후보의 여러 관계 중 최대 점수를 raw로 사용하고 모든 관계 근거를 유지한다. 관계 중복 수에 따른 가산점은 없다.

점수는 동적 계산하며 DB의 score 컬럼에 적재하지 않는다. 위 가중치는 초기 규칙값이며 다른 Provider 점수와 직접 비교할 수 있는 보정값이 아니다.

## 5. 후보 제한 및 탐색 범위

- 콘텐츠→cast 최대 5명, 그 외 모든 관계 및 역방향 관계별 최대 10개.
- Provider 전체 기본 limit=30 (허용 1–100). 관계 대표 후보를 우선 확보하고 남은 후보를 raw 점수순으로 채운다. 역방향 genre는 매체별 대표 후보도 우선 고려한다.
- 복수 관계 후보는 모든 관계 상한에 집계하며 하나라도 초과하면 후보 전체를 제외한다. 근거 삭제는 하지 않는다. 탐욕적 방식으로 최적 조합을 보장하지 않는다.
- 최대 3-hop. 방문 노드 재선정 금지. 마지막 hop 후보도 반환하되 확장 불가로 표시한다. 구조화 이웃이 없는 후보도 반환한다.
- 동일 관계 50% 제한은 이 Provider가 아닌 통합 후보/최종 선정 단계에서 적용한다.

## 6. 서비스 호출 방법

```python
from importlib import import_module

provider = import_module(
    'structured_relations.migration.07_1_structured_candidates'
)
# conn: 통합 DB의 psycopg 연결, row_factory=dict_row 권장
# 읽기 전용 트랜잭션에서 호출
stats = provider.genre_stats(conn)  # 서버에서 재사용할 통계 스냅샷
candidates = provider.get_structured_candidates(
    conn, ['content:49640', 'entity:120'], limit=30, stats=stats
)
```

`path`는 시작 노드를 포함한 노드 키 목록이다. `content:<id>`, `entity:<id>`만 지원한다. 통합 엔진은 개념/토픽 경로를 별도로 관리하고 구조화 Provider에 전달할 경로를 설계해야 한다. Provider 자체는 경로의 모든 인접 관계가 실제 연결되었는지 검증하지 않는다.

반환 후보 주요 필드:

| 필드 | 의미 |
|---|---|
| node.key / kind / id / label | 대표 노드 키, 유형, ID, 이름 |
| node.entity_type 또는 content_type | 세부 유형 |
| from_key / depth / provider | 출발 노드, hop, structured |
| score.raw / calibrated / version | 원점수, 미보정(None), structured-v3 |
| score.features.primary_role | 최고 관계 점수의 역할 |
| relations | 역할별 점수, 방향, 상태, billing, IDF, canonical ID, edge_refs |
| is_expandable / terminal_reason | 구조화 관계 기준 확장 가능 여부 및 종료 사유 |

`edge_refs`의 `public.content_entity` ID로 `public.content_entity_evidence`를 조회할 수 있다. 상세 근거 본문이나 포스터는 Provider 반환에 포함하지 않는다. 서비스 표시 정보는 `serving_v1.content` 등에서 조회한다.

## 7. 검증 및 통합 시 주의 사항

```powershell
python .\structured_relations\migration\07_2_run_structured.py content:45574 --limit 30
python .\structured_relations\migration\07_2_run_structured.py entity:120 --limit 30
python .\structured_relations\migration\07_2_run_structured.py entity:54728 --limit 30
```

| 실제 DB 테스트 | 적격 후보 → 반환 | Provider 시간 |
|---|---|---:|
| content:45574 | 19 → 9 (cast 5) | 944.8ms |
| entity:120 | 17 → 12 (author 10, original_author 2) | 58.6ms |
| entity:54728 | 2,059 → 10 | 274.1ms |

개인화 회귀 테스트도 12개 후보 → 최종 5개로 통과했다. 측정값은 단일 로컬 실행이며 부하 테스트가 아니다. 정방향 genre_stats가 809.7ms를 차지한 사례가 있어 서버에서 통계 캐싱 및 데이터 갱신 시 무효화가 필요하다. 관계별 상한은 조회 이후 적용하므로 대규모 역방향 조회량 자체를 줄이지는 않는다.

통합 엔진은 다른 Provider 후보를 합치고 canonical 중복 제거 및 근거 병합, 점수 보정, 통합 후보 최대 15개 선정, 개인화, 최종 최대 5개 선정 순으로 연결한다. `score.base`는 통합 엔진이 제공한다. `is_expandable`은 모든 Provider를 고려해 재판정한다. 구조화 Provider의 terminal_reason을 전체 탐색 종료로 그대로 해석하지 않는다. LLM 보완 및 설명, 전체 경로 검증, 통합 점수 보정은 아직 별도 구현·검증 대상이다.

개인화 연동은 [personalization README](../../personalization/README.md)를 참고한다.
