# 구조화 관계 마이그레이션 및 탐색 Provider

기준: 2026-12-05 / `structured-v6` 및 원작자 근거 차등 정책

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

위 301,355건은 06 완료 당시 기준이며, 08 적용 이후 2,305건이 탐색 비활성화되었다. 당시 관계는 verified / checked / next_hop_eligible=true 상태이다. WRITTEN_BY 142건은 verified / checked이지만 next_hop_eligible=false이다. 검증은 출처·식별자·정책 기반 검증을 포함하며 전건 수동 검토를 의미하지 않는다. 통합 도서 42,717권 중 구조화 관계 보유 도서는 1,724권(4.04%)이다. 나머지 도서는 개념·토픽 등 다른 Provider를 활용할 수 있으며, 구조화 관계 부재가 전체 탐색 불가를 의미하지 않는다.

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

raw = min(1, base + role_bonus + .04 × expandable + .04 × cross_media). 배우 순서 보너스는 .18/(1+order/3), 영화 KMDb 우선/TMDb 대체, TV TMDb. 장르 정방향 보너스는 .18 × log((N+1)/(df+1))/log(N+1), N은 해당 매체의 적격 장르 보유 콘텐츠 수. 여러 관계는 최대 점수 사용, 물리 근거는 모두 보존한다. DB score 적재 없음. 08–11 이후 원작자 근거별 감점은 아래 7절 참조.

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

## 7. 원작자 관계 정제 및 근거별 점수 차등 (08–11)

### 변경 목적 및 결과

KMDb 원작·스토리 크레딧 및 TMDb `Original Story`에는 실제 원작자와 스토리 창작자가 혼재할 수 있다. 원작 작품 근거가 부족한 관계는 삭제하지 않고 탐색에서 제외하며, TMDb 크레딧 기반 관계는 조건부로 허용한다.

| 분류 | 건수 | 상태 (fact / evidence / eligible) | 기본점수 (양방향) |
|---|---:|---|---:|
| `source_work` | 142 | verified / checked / true | .86 |
| `credit_only` | 249 | verified / checked / true | .66 |
| 근거 부족 | 2,305 | proposed / insufficient / false | 탐색 제외 |
| 합계 | 2,696 | 탐색 허용 391건 | |

`credit_only`는 실제 원작자임을 확정한 것이 아니다. 기존 상태 제약을 유지하면서 Provider에서 원작자 역할 점수를 .20 감점한다. 복수 역할은 기존 최대 점수 정책을 유지하므로 최종 후보 점수가 반드시 .20 낮아지는 것은 아니다. RAG 및 관계 상세 설명에서도 근거 수준을 구분한다. 감점 폭은 초기 정책값이며 사용자 평가로 최적화된 값은 아니다.

08은 `public.content_entity`의 상태를 변경하고 `public.content_entity_status_log`에 이력을 남긴다. 원본 근거, 인물 ID, KMDb 크레딧은 보존한다. `serving_v1.content_entity`는 일반 VIEW로 자동 반영되며 `serving_v1.rag_document`는 동일 트랜잭션에서 갱신한다. 09–11은 읽기 전용이다.

### Git 공유 대상

프로젝트 최신 코드를 pull한 뒤 다음 파일이 반영되었는지 확인한다. 별도 ZIP 또는 전체 DB 덤프 공유는 필요하지 않다(동일한 적용 전 DB를 사용하는 경우).

```text
structured_relations/migration/
  06_update_structured_relation_status.py
  07_1_structured_candidates.py
  08_revalidate_original_author_relations.py
  09_validate_original_author_relations.py
  10_validate_original_author_policy.py
  11_validate_original_author_integration.py
structured_relations/extraction/person/movie&tv/
  03_match_screen_person_entities.py
  05_insert_screen_person_db.py
service/rag/
  short_description.py
  retrieval.py
  relation_detail.py
  path_context_builder.py
  path_generator.py
  tests/test_original_author_policy.py
```

06은 08의 의존 파일이므로 최신본이 필요하지만 별도 실행하지 않는다. 03/05는 향후 적재 시 잘못된 원작자 관계의 재유입을 방지하기 위한 수정이며 기존 DB에 다시 실행하지 않는다. 07_1 및 RAG 파일은 서비스 실행 시 사용한다.

### 팀원 적용 절차 (macOS / 프로젝트 최상위 폴더)

전제: 01–06까지 완료된 동일한 통합 DB, 기존 Python 의존성 설치, `.env`의 `DATABASE_URL` 및 `INTEGRATED_DATABASE_NAME=content_exploration_shared_20261128` 설정. 08–11은 현재 DB 이름을 고정 검사하므로 다른 이름의 DB에는 그대로 실행하지 않는다. 이미 08이 적용된 DB라면 재실행하지 않는다.

**1. Dry-run (필수)**

```bash
python3 structured_relations/migration/08_revalidate_original_author_relations.py
```

기준 DB 예상 결과: change_count=2305, pending_tmdb_count=249, blocking_review_count=0, dependent_review=[]. 기준 plan_hash는 아래 명령의 값과 같다. 결과 또는 해시가 다르면 적용하지 말고 DB 차이를 확인한다.

**2. DB 반영 (필수, 미적용 DB에 한해 1회)**

```bash
PGOPTIONS="${PGOPTIONS:-} -c max_parallel_workers_per_gather=0 -c max_parallel_maintenance_workers=0" python3 structured_relations/migration/08_revalidate_original_author_relations.py --apply --plan-hash 33ef3c27d969aa322c645c3367ae1454ffb81625407a9a970d7c5dad38a9d648 --allow-pending-tmdb
```

PGOPTIONS는 Docker 공유 메모리 64MB 환경에서 RAG 갱신 중 발생한 공유 메모리 부족 오류를 방지하기 위한 해당 프로세스 한정 설정이다. 병렬 처리 제한으로 실행 시간이 증가할 수 있다. 기존 Docker 설정을 변경하지 않는다. `[DONE] committed`를 확인한다. 실패 시 트랜잭션은 롤백되므로 성공으로 간주하지 않는다.

**3. 적용 후 검증 (권장)**

```bash
python3 structured_relations/migration/09_validate_original_author_relations.py
python3 structured_relations/migration/10_validate_original_author_policy.py
python3 structured_relations/migration/11_validate_original_author_integration.py
```

09와 10은 08이 생성한 `structured_relations/data/migration/08_original_author/plan.json` 및 기준 해시에 의존한다. 08 재실행으로 적용 계획을 덮어쓰지 않는다. 이미 적용된 DB에서 해당 계획 파일이 없다면 원래 적용 계획을 확보해야 한다. 11은 기준 DB의 대표 콘텐츠·인물 ID를 사용한다. 다른 DB에 대한 범용 검증기는 아니다.

| 단계 | 기준 환경 검증 결과 |
|---|---|
| 08 | 2,305건 변경, 249건 유지, commit 완료 |
| 09 | issue_count=0, RAG 콘텐츠 2,547건 조회 |
| 10 | 142/249 분류 일치, mismatch_ids=[], score_checks=passed |
| 11 | 대표 양방향 경로 8/8 통과 (마더, 플란다스의 개, 공동경비구역 J.S.A, D.P.) |

추가 회귀 테스트: RAG 58/58, 개인화 24/24 통과.

```bash
python3 -m unittest discover -s service/rag/tests -p "test_*.py"
python3 -m unittest discover -s service/personalization/tests -p "test_*.py"
```

검증은 기준 로컬 DB와 대표 경로 및 단위 테스트 범위이다. 모든 원작자 관계의 사실 여부나 실제 LLM 생성 응답을 전수 검증한 것은 아니다. 팀원 macOS 환경에서의 실행은 별도 확인이 필요하다. 09–11 실행에 DB 수정이나 RAG 재갱신은 필요하지 않다.

[개인화 README](../../service/personalization/README.md) · [RAG README](../../service/rag/README.md) · [전체 README](../../README.md)
