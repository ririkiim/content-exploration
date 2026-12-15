# 예전 경로에서 옮겨 온 곳

**한국어** | [English](migration.en.md)

2026-12-15에 실제로 쓰는 코드만 골라 지금 구조로 정리했습니다. 서비스, 증분 파이프라인, 배포, 야간 DAG가 쓰는 코드만 남겼습니다. 예전 `kim` 브랜치의 이력과 실험 코드는 태그 `archive/kim-20261215`에 그대로 보관되어 있습니다.

모든 명령은 저장소 루트에서 `python -m ...`으로 실행합니다. 생성 데이터는 `data/`(git 제외)에 쌓이고, 기준 경로는 `paths.py`에 있습니다.

| 지금 폴더 | 내용 | 예전 위치 |
|---|---|---|
| `service/` | 백엔드, Provider, 개인화, RAG, 프론트엔드 | `um` 브랜치 `service/` (운영 배포본). `structured_relations/migration/07_1_structured_candidates.py` → `service/structured_provider.py` |
| `pipeline/` | 증분 파이프라인, 배포, 서빙 add-on | `build_relations/enrichment_v2/pipeline/` |
| `stages/` | 파이프라인이 부르는 단계 코드 | `build_relations/`, `era_enrichment/`, `term_dictionary/`의 번호 붙은 스크립트 |
| `enrichment/extraction/` | 토픽 v3.2 추출 큐와 워커 | `build_relations/enrichment_v2/production/` (파일마다 kim과 um 중 최신본) |
| `enrichment/book_v2/` | 도서 토픽 v2 추출과 게시 | `build_relations/enrichment_book_v2/` |
| `enrichment/topic_v3/`, `context/`, `llm/` | 토픽 v3 프롬프트와 입력, 위키 문맥, GPT OAuth 클라이언트 | `build_relations/{exploration,preprocessing,wikidata,wikipedia}/`, `.../production/oauth_transport.py` |
| `topic_priority/` | 토픽 특징, 영화·드라마 중요도, 중요도 내보내기, 도서 증분 입력 | 저장소 밖 `content-exploration-exp/topic_quality_v1/` |
| `ops/` | 배포 스크립트, 도서 v2 배치, 운영 설정 SQL | `um`의 `deploy_*.ps1` → `ops/deploy/`, `content-exploration-exp/book_topic_v2/` |
| `infra/airflow/dags/` | prepare, deploy, nightly DAG | 같은 위치 |

## 새 구조로 옮길 때

데이터를 한 번 옮깁니다.

- `build_relations/enrichment_v2/embedding/incremental/results/` → `data/enrichment/enrichment_v2/b03_incremental/results/`
- 토픽 중요도 실행 결과, 배치, 내보내기, 캐시 → `data/topic_priority/`
- 도서 v2 실행 결과 → `data/enrichment/book_v2/runs/` (또는 야간 DAG에 `book_runs`로 지정)

소스 위치가 바뀌어 해시가 달라진 것들이 있습니다.

- 추출 워커의 OAuth 구성 해시: 워커 실행 전에 `python -m enrichment.extraction.register_oauth_config --run`으로 새 구성을 등록합니다.
- 시대 `policy_hash`, `topic_priority/build_features`의 `CODE_SHA256`: 다음 실행이 새 버전으로 기록됩니다.

## 가져오지 않은 것

이미 끝난 일회성 작업이라 `um`에 남겨 두었습니다: `build_catalogue/kmdb_recollect`, `structured_relations/extraction`, `structured_relations/migration`(07_1 제외), `legacy_poc`.
