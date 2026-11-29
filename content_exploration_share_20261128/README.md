# 콘텐츠 탐색 시스템 — 중간 통합 DB 공유

기준일: 2026.11.28

## 0. 공유 목적 및 현재 상태

영화·드라마·도서의 주제, 인물, 시대 및 의미적 관계를 이용하여 서로 다른 콘텐츠를 탐색할 수 있는 시스템을 구축 중임.

각자 구축한 데이터를 하나의 PostgreSQL DB로 통합하였으며, 팀원이 동일한 데이터 환경에서 기능 개발을 진행할 수 있도록 중간 DB를 공유함.

원본 데이터와 구축 과정에서 생성된 데이터를 대부분 보존하고, 실제 서비스에서 쉽게 사용할 수 있도록 `serving_v1`이라는 통합 조회 스키마를 별도로 구축함.

### 현재 데이터 규모

| 항목 | 수량 |
|---|---:|
| 영화 | 39,715 |
| 드라마 | 2,963 |
| 도서 | 42,717 |
| 전체 콘텐츠 | 85,395 |
| 개념 사전 | 24,773 |
| LLM 심층 토픽 | 9,902 |
| 정규화 엔터티 | 54,985 |
| 저자 후보 | 19,551 |
| 시대 사전 | 186 |
| 전체 그래프 노드 후보 | 194,792 |
| 전체 관계 기록 | 750,071 |
| 일반 탐색 허용 관계 | 351,528 |
| RAG 문서 | 85,395 |

### 현재 기능 상태

| 기능 | 상태 |
|---|---|
| 콘텐츠 기본 정보 조회 | 사용 가능 |
| 키워드 및 개념 탐색 | 사용 가능 |
| 개념 간 의미 확장 | 사용 가능 / 품질 개선 중 |
| 인물 및 제작진 조회 | 사용 가능 |
| 시대 정보 | 용도별 제한 적용 |
| RAG 문서 | v1.0 사용 가능 |
| B03 토픽–개념 연결 | 후보 조회 가능 |
| B04 토픽–토픽 연결 | 후보 조회 가능 |
| 최종 탐색 랭킹 | 개선 중 |
| 배우·제작자 가중치 | 통합 예정 |
| 개인화 | 기존 구조 유지 / 통합 예정 |
| Neo4j 및 클라우드 배포 | 구축 예정 |

이번 공유본은 최종 서비스 DB가 아닌 중간 개발용 DB임.

DB 구조 및 복원 검증은 완료하였으나 모든 탐색 관계의 의미적 정확성이나 최종 추천 순위가 확정된 것은 아님.

---

# 1. DB 설치 및 복원

## 1.1 실행 환경

| 항목 | 내용 |
|---|---|
| 운영 환경 | Windows + Docker + PowerShell |
| PostgreSQL | 18 버전 권장 |
| 덤프 생성 환경 | PostgreSQL 18.6 |
| 덤프 파일 크기 | 약 545MB |
| 실제 복원 DB 용량 | 3,509MB |
| 권장 추가 여유 공간 | 10GB 이상 |

PostgreSQL 18 환경에서 생성한 덤프이므로 이전 버전의 PostgreSQL 또는 `pg_restore` 사용 시 호환성 문제가 발생할 수 있음.

복원 과정에서는 인덱스와 MATERIALIZED VIEW를 다시 생성하기 때문에 덤프 파일보다 많은 저장 공간이 필요함.

## 1.2 공유 파일

| 파일 | 설명 |
|---|---|
| `content_exploration.dump` | 통합 DB 본체 |
| `restore.ps1` | Windows용 복원 스크립트 |
| `share_manifest.json` | 데이터 버전, 수량 및 검증 정보 |
| `16_validate_serving.sql` | 무결성 검증 SQL |
| `validation.log` | 로컬 복원 후 검증 결과 |
| `README.md` | 설치 및 개발 안내 |

## 1.3 자동 복원 방법

Docker에서 PostgreSQL 컨테이너를 실행한 후 공유 파일이 있는 폴더에서 PowerShell 실행.

```powershell
docker ps
```

PostgreSQL 컨테이너 이름 확인 후 다음 명령어 실행.

```powershell
powershell -ExecutionPolicy Bypass -File .\restore.ps1
```

컨테이너 이름 및 PostgreSQL 사용자명을 입력함.

사용자 기본값은 `root`임.

새롭게 생성되는 DB 이름:

```text
content_exploration_shared_20261128
```

기존 DB를 삭제하거나 덮어쓰지 않고 별도 DB에 복원하는 방식임.

기존 DB에 추가로 구축한 데이터가 있을 수 있으므로 기존 DB는 삭제하지 않도록 주의 필요함.

## 1.4 자동 복원 실패 시 수동 복원

PowerShell에서 아래 변수의 컨테이너명과 사용자명을 본인 환경에 맞게 수정함.

```powershell
$container = "본인_PostgreSQL_컨테이너명"
$dbUser = "root"
$dbName = "content_exploration_shared_20261128"
```

① PostgreSQL 버전 확인

```powershell
docker exec $container pg_restore --version
```

② 덤프 파일 복사

```powershell
docker cp .\content_exploration.dump "${container}:/tmp/content_exploration.dump"
```

③ 새 DB 생성

```powershell
docker exec $container createdb -U $dbUser -T template0 $dbName
```

④ 덤프 복원

```powershell
docker exec $container pg_restore `
    -U $dbUser `
    -d $dbName `
    --no-owner `
    --no-privileges `
    --exit-on-error `
    --verbose `
    /tmp/content_exploration.dump
```

⑤ 검증 SQL 복사 및 실행

```powershell
docker cp .\16_validate_serving.sql "${container}:/tmp/validate.sql"

docker exec $container psql `
    -X `
    -v ON_ERROR_STOP=1 `
    -U $dbUser `
    -d $dbName `
    -f /tmp/validate.sql
```

자동 복원 도중 실패하여 동일한 이름의 DB가 이미 생성된 경우, 기존 DB에 반복 복원하지 말고 새로운 테스트 DB 이름을 사용해야 함.

덤프 및 복원 과정은 Mac 환경에서 검증 완료하였으나 Windows용 PowerShell 스크립트 자체는 Windows 환경에서 별도 실행 확인이 필요함.

## 1.5 정상 복원 기준

| 검증 항목 | 정상 결과 |
|---|---:|
| 콘텐츠 노드 | 85,395 |
| 개념 노드 | 24,773 |
| 심층 토픽 노드 | 9,902 |
| RAG 문서 | 85,395 |
| 노드 ID 중복 및 누락 | 0 |
| 고아 관계 | 0 |
| 주요 관계 중복 | 0 |
| 탐색 정책 위반 | 0 |
| 시대 정책 위반 | 0 |
| RAG 문서 누락 및 동기화 오류 | 0 |
| 일반 VIEW | 23 |
| MATERIALIZED VIEW | 1 |

저자 후보 ID가 없는 기여자 관계 9,424건은 의도적으로 보존한 데이터이므로 정상임.

검증 SQL이 오류 없이 실행되는 것과 검증 결과가 정상인 것은 별개이므로 출력된 수치를 `validation.log`와 비교해야 함.

---

# 2. 서비스 데이터 사용 방법

## 2.1 전체 스키마 구성

스키마는 관련 테이블을 목적에 따라 묶어서 관리하는 공간임.

| 스키마 | 역할 |
|---|---|
| `public` | 콘텐츠 기본 정보, 원본 데이터, 인물, 개인화 |
| `book_ingestion` | 도서 수집, 판본, 저자 및 작품 통합 |
| `dictionary_v2` | 개념 사전, 의미 관계, 시대 및 실험 데이터 |
| `enrichment` | LLM 추출, 실행 관리, 심층 토픽 관계 |
| `serving_v1` | 서비스 개발을 위한 통합 조회 구조 |

**서비스용 데이터 조회는 `serving_v1`을 우선 사용함.**

원본 포스터, 출연진, 개인화 및 추가 근거가 필요한 경우 다른 스키마를 참조하면 됨.

## 2.2 Serving Layer란?

기존에는 작품 정보, 키워드, 인물, LLM 토픽 등이 서로 다른 테이블에 저장되어 있었음.

작품 하나의 정보를 가져오기 위해 여러 테이블을 직접 찾아서 연결해야 하는 문제가 있었음.

이를 해결하기 위해 각 테이블의 데이터를 공통 형식으로 조회할 수 있는 VIEW를 구축함.

VIEW는 기존 테이블에서 필요한 데이터를 가져와 하나의 테이블처럼 조회할 수 있도록 만든 구조임.

예를 들어 영화, 드라마, 도서의 기본 정보를 각각 조회하지 않고 `serving_v1.content`에서 모두 조회 가능함.

## 2.3 전체 Serving Layer 목록

아래 객체명 앞에 `serving_v1.`을 붙여 사용하면 됨.

### 콘텐츠 기본 정보

| VIEW | 내용 |
|---|---|
| `content` | 전체 콘텐츠 기본 정보 |
| `book_edition` | 도서 판본, ISBN, 출판사 |
| `content_source_map` | 원본 API 출처 및 식별자 |

### 개념 및 키워드 탐색

| VIEW | 내용 |
|---|---|
| `concept` | 전체 개념 사전 |
| `content_concept` | 콘텐츠가 보유한 개념 |
| `concept_relation` | 개념 간 의미 관계 |
| `book_concept_setting` | 도서에서 발견한 배경 관련 개념 |

### LLM 심층 토픽

| VIEW | 내용 |
|---|---|
| `topic` | 심층 토픽 이름, 설명, 추출 버전 |
| `content_topic` | 콘텐츠와 심층 토픽 간 관계 |
| `topic_concept` | B03 토픽–개념 연결 |
| `topic_relation` | B04 토픽–토픽 연결 |

### 인물 및 저자

| VIEW | 내용 |
|---|---|
| `entity` | 정규화된 엔터티 |
| `entity_map` | 원본 ID와 정규화 ID 매핑 |
| `content_entity` | 작품과 인물·사건·원작 등의 관계 |
| `entity_relation` | 엔터티 간 관계 |
| `author` | 도서 저자 후보 |
| `content_author` | 도서별 저자 및 기여자 |

### 시대 및 역사

| VIEW | 내용 |
|---|---|
| `era` | 시대 사전 및 연도 범위 |
| `era_alias` | 시대의 별칭 |
| `era_relation` | 시대 간 포함 관계 |
| `content_era` | 콘텐츠와 시대 간 관계 |
| `era_llm_mapping` | LLM 추출 시대 정보 매핑 |
| `era_source_difference` | 출처 간 시대 정보 차이 |

### RAG

| MATERIALIZED VIEW | 내용 |
|---|---|
| `rag_document` | LLM에 제공할 콘텐츠별 통합 문서 |

총 일반 VIEW 23개 및 MATERIALIZED VIEW 1개임.

---

# 3. 주요 SQL 사용 예시

아래 예시는 실제 복원 DB에서 확인한 테이블명 및 컬럼명을 기준으로 작성함.

기생충의 콘텐츠 ID인 `79301`을 테스트 대상으로 사용함.

## 3.1 작품 제목으로 검색

```sql
SELECT
    content_id,
    content_type,
    title,
    release_year
FROM serving_v1.content
WHERE title ILIKE '%기생충%'
ORDER BY content_type, release_year;
```

콘텐츠 유형은 `movie`, `tv`, `book`으로 구분됨.

제목이 같은 서로 다른 작품이 존재할 수 있으므로 이후 기능에서는 제목이 아닌 `content_id`를 기준으로 조회해야 함.

## 3.2 작품 상세 정보

```sql
SELECT
    content_id,
    title,
    content_type,
    release_year,
    overview,
    genres,
    poster_path,
    image_url
FROM serving_v1.content
WHERE content_id = 79301;
```

## 3.3 작품이 보유한 개념 조회

```sql
SELECT
    concept_id,
    concept_label,
    search_role,
    status,
    traversal_eligible
FROM serving_v1.content_concept
WHERE content_id = 79301
ORDER BY concept_label;
```

일반 탐색에 사용할 개념만 가져오려면 다음 조건 추가.

```sql
AND traversal_eligible = true
```

단, 위 조건은 `ORDER BY` 이전에 추가해야 함.

## 3.4 같은 개념을 가진 다른 작품 찾기

```sql
SELECT
    c.content_id,
    c.title,
    c.content_type,
    COUNT(DISTINCT b.concept_id)
        AS shared_concept_count
FROM serving_v1.content_concept a
JOIN serving_v1.content_concept b
    ON a.concept_id = b.concept_id
JOIN serving_v1.content c
    ON b.content_id = c.content_id
WHERE a.content_id = 79301
  AND b.content_id <> 79301
  AND a.traversal_eligible = true
  AND b.traversal_eligible = true
GROUP BY
    c.content_id,
    c.title,
    c.content_type
ORDER BY
    shared_concept_count DESC,
    c.content_id
LIMIT 20;
```

같은 개념을 여러 개 공유하는 작품을 조회하는 가장 기본적인 탐색 예시임.

현재 개발 중인 최종 랭킹 알고리즘과는 다른 단순 조회 예시임.

## 3.5 관련 개념으로 의미 확장

```sql
WITH seed AS (
    SELECT concept_id
    FROM serving_v1.content_concept
    WHERE content_id = 79301
      AND traversal_eligible = true
)
SELECT DISTINCT
    a.concept_label AS source_concept,
    b.concept_label AS related_concept,
    r.weight
FROM seed s
JOIN serving_v1.concept_relation r
    ON s.concept_id IN (r.concept_a, r.concept_b)
JOIN serving_v1.concept a
    ON a.concept_id = s.concept_id
JOIN serving_v1.concept b
    ON b.concept_id = CASE
        WHEN r.concept_a = s.concept_id
        THEN r.concept_b
        ELSE r.concept_a
    END
WHERE r.traversal_eligible = true
ORDER BY r.weight DESC,
         source_concept,
         related_concept
LIMIT 30;
```

개념 관계는 양쪽 방향에서 조회할 수 있도록 구성함.

해당 결과를 `content_concept`와 연결하면 의미적으로 관련된 다른 작품을 조회할 수 있음.

## 3.6 LLM 심층 토픽 조회

```sql
SELECT
    topic_id,
    original_name,
    context_text,
    confidence,
    semantic_review_status,
    release_version
FROM serving_v1.topic
WHERE content_id = 79301;
```

아직 LLM 추출이 완료되지 않은 작품은 결과가 0건일 수 있음.

## 3.7 배우 및 엔터티 조회

```sql
SELECT
    canonical_entity_id,
    entity_name,
    entity_type,
    link_role,
    fact_status,
    evidence_status,
    traversal_eligible
FROM serving_v1.content_entity
WHERE content_id = 79301;
```

`link_role`을 통해 출연진, 감독, 원작 등 관계의 역할을 확인할 수 있음.

일반 탐색이 허용되지 않은 관계라도 작품 상세 정보에는 활용 가능함.

## 3.8 포스터 및 도서 표지 조회

```sql
SELECT
    content_id,
    title,
    content_type,
    poster_path,
    image_url,
    image_source,
    has_image
FROM serving_v1.content
WHERE content_id = 79301;
```

`poster_path`는 반드시 완전한 이미지 URL인 것은 아니므로 출처에 따라 URL 구성 필요함.

## 3.9 RAG 문서 조회

```sql
SELECT
    content_id,
    title,
    document_version,
    document_text,
    metadata
FROM serving_v1.rag_document
WHERE content_id = 79301;
```

`document_text`는 LLM 프롬프트에 제공할 텍스트임.

`metadata`는 개념, 토픽, 인물, 시대 등 구조화된 정보를 담고 있는 JSONB 컬럼임.

---

# 4. 탐색 관계 사용 규칙

## 4.1 관계 상태

DB에 관계가 존재한다고 해서 모두 일반 탐색에 사용할 수 있는 것은 아님.

일부 관계는 상세 정보 표시, 필터링, 실험 및 검토를 위해 보존한 데이터임.

| 컬럼 | 의미 |
|---|---|
| `traversal_eligible` | 일반 탐색에 사용 가능한 관계 |
| `status` | 통합 관계 상태 |
| `status_origin` | 관계 상태의 출처 |
| `relation_status` | 원본 관계 상태 |
| `evidence` | 관계 생성 근거 |
| `weight` | 개념 관계 가중치 |
| `selected_for_preview` | B03·B04 후보 미리보기 여부 |
| `fact_status` | 엔터티 사실 관계 상태 |
| `evidence_status` | 엔터티 근거 검증 상태 |

모든 VIEW가 위 컬럼 전체를 보유하는 것은 아님.

일반 탐색에서는 `traversal_eligible = true`를 기본 조건으로 사용함.

## 4.2 개념 역할별 사용 방향

| 역할 | 의미 | 사용 방향 |
|---|---|---|
| TOPIC | 작품 주제 및 내용 | 일반 탐색 중심 |
| SETTING | 시대 및 배경 | 배경 탐색 및 필터링 |
| FORM | 작품 형식 | 일반 탐색 제외 |
| GENERIC | 지나치게 일반적인 표현 | 일반 탐색 제외 |
| TONE | 분위기 및 정서 | 별도 용도 검토 |

실제 탐색 가능 여부는 역할 분류만으로 직접 판단하지 않고 `traversal_eligible` 값을 기준으로 확인해야 함.

현재 역할 및 관계 분류에는 일부 오분류가 존재하므로 추가 개선 예정임.

## 4.3 B03 및 B04 사용 시 주의

B03·B04 관계는 현재 후보 구축까지 완료한 상태임.

일반 탐색에는 아직 활성화하지 않았으므로 `selected_for_preview = true`를 이용하여 별도 실험 및 시연용 후보로 조회해야 함.

B04의 `selected_for_service`는 후보 선정 결과를 나타내며 정식 서비스 활성화와 동일한 의미가 아님.

후보가 존재한다는 이유로 실제 승인된 탐색 관계로 처리하지 않도록 주의 필요함.

## 4.4 인물 및 저자

인물 관계를 조회할 때 동일 인물 식별 기준은 가능한 경우 `canonical_entity_id`를 사용함.

저자 후보는 이름과 출처 등을 이용하여 구성한 후보이므로 동일 인물임이 완전히 검증되었다고 판단하면 안 됨.

현재 저자 관계는 일반 탐색에 활성화하지 않았음.

## 4.5 시대 정보

`serving_v1.content_era`에서 다음 용도를 구분함.

| 컬럼 | 사용 목적 |
|---|---|
| `setting_filter_eligible` | 작품의 실제 시대적 배경 필터 |
| `era_association_filter_eligible` | 관련 시대 필터 |
| `rag_text_eligible` | RAG 텍스트 포함 |
| `graph_export_eligible` | 그래프 내보내기 대상 |
| `bibliographic_noise_risk` | 도서 출판 정보 등으로 인한 오분류 위험 |

작품에서 언급한 시대와 실제 시대적 배경은 구분해야 함.

시대 범위의 종료 연도는 `end_year_exclusive`로 관리하며 해당 연도는 범위에 포함하지 않음.

---

# 5. 팀원 개발 시 참고 사항

## 5.1 포스터 및 표지

우선 `serving_v1.content`의 이미지 관련 컬럼을 사용함.

부족한 정보는 다음 원본 테이블에서 확인 가능함.

- `public.movie_detail`
- `public.tv_detail`
- `public.book_edition`
- `public.content_source_map`
- `public.raw_kmdb_movie`
- `public.raw_tmdb_movie`
- `public.raw_tmdb_tv`

모든 콘텐츠의 이미지가 확보된 것은 아니므로 누락된 이미지에 대한 처리 필요함.

추가로 수집한 이미지 정보는 기존 `content_id`와 연결하여 관리하는 것을 권장함.

## 5.2 배우 및 제작자 가중치

다음 테이블을 활용 가능함.

| 테이블 | 내용 |
|---|---|
| `public.kmdb_credit` | KMDb 출연진 및 제작진 |
| `public.screen_person_identity_map` | 출처별 인물 식별 정보 |
| `public.movie_detail` | 영화 상세 정보 및 출연진 |
| `public.tv_detail` | 드라마 상세 정보 및 출연진 |
| `serving_v1.content_entity` | 작품과 엔터티 관계 |

출연 순서, 배역, 제작 참여 역할 등을 이용하여 인물별 중요도를 계산하는 방향임.

계산된 가중치는 추후 탐색 점수 및 상세 정보 표시 정책에 통합할 예정임.

## 5.3 RAG 추천 이유 생성

우리 시스템에서 찾은 관련 작품에 대해 LLM이 추천 이유를 설명하도록 구성함.

처리 흐름:

사용자 작품 선택 → 그래프에서 관련 작품 탐색 → 두 작품의 정보 및 실제 연결 근거 조회 → LLM 설명 생성

LLM에 전달할 데이터:

- 시작 작품의 RAG 문서
- 추천 대상 작품의 RAG 문서
- 실제 탐색 경로 및 연결 개념
- 관계 생성 근거

추천 대상을 결정하는 것은 그래프 탐색 시스템이며, LLM은 설명을 생성하는 역할임.

LLM이 실제 DB에 없는 연결 관계를 임의로 생성하지 않도록 프롬프트 구성 필요함.

현재 최종 랭킹이 완성되지 않았더라도 확인된 탐색 사례를 이용하여 설명 생성 기능을 먼저 개발할 수 있음.

## 5.4 LLM 자유 추천

그래프 탐색과 별도로 LLM이 자유롭게 콘텐츠를 추천하는 기능임.

처리 흐름:

사용자 작품 선택 → 해당 작품의 RAG 문서만 조회 → LLM 자유 추천 → 추천 이유와 함께 별도 AI 추천 카드 표시

이 기능에서는 DB에 있는 전체 추천 후보를 검색하여 LLM에 전달하는 것이 아님.

선택한 작품의 정보만 전달하고 LLM 자체 지식을 활용하여 추천하도록 구성함.

DB에 등록되지 않은 콘텐츠도 추천될 수 있으므로 작품 존재 여부 및 추천 정보의 정확성에 대한 후처리 검토 필요함.

자유 추천 결과를 검증된 그래프 관계로 자동 등록하지 않음.

현재 두 기능 모두 `content_id`를 기준으로 필요한 문서를 조회할 수 있으므로 별도의 벡터 DB 구축이 필수적이지 않음.

## 5.5 개인화

팀원이 구축한 기존 개인화 구조를 유지함.

사용자 클릭 및 탐색 기록을 이용하여 선호도를 계산하고, 그래프에서 발견한 기존 후보의 순서를 보정하는 방향으로 활용 예정임.

개인화가 새로운 추천 후보를 독립적으로 생성하여 프로젝트의 핵심 탐색 구조를 대체하지 않도록 구성함.

---

# 6. DB 수정 및 협업 규칙

추가 데이터 구축 이후 다시 통합해야 하므로 다음 작업 방식을 권장함.

| 작업 | 권장 방식 |
|---|---|
| 서비스 데이터 조회 | `serving_v1` 우선 사용 |
| 기존 Serving VIEW 수정 | 사전 협의 |
| 원본 콘텐츠 삭제 및 변경 | 사전 협의 |
| 신규 개발 테이블 | 별도 개발용 스키마에 생성 |
| 콘텐츠 식별 | 기존 `content_id` 유지 |
| 인물 식별 | 기존 엔터티 및 정규화 ID 활용 |
| 개인화 테스트 | 기존 개인화 테이블 활용 |
| 신규 데이터 통합 | 테이블 생성 SQL 및 변경 데이터 함께 공유 |
| 데이터 오류 발견 | 콘텐츠 ID, 테이블명, 문제 내용 기록 |

예를 들어 포스터를 추가로 수집한 경우 기존 콘텐츠 테이블을 일괄 수정하기보다 `content_id`와 이미지 URL을 포함하는 별도 테이블에 저장한 후 최종 통합하는 방식이 편리함.

LLM 추출 작업은 현재 공유본에 대기 작업