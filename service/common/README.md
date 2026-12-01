# 공통 모듈 및 탐색 정책 (2026-12-01)

- POST /api/explore: path 1~11개, visited_node_keys 최대 150개. 실제 선택한 세션 노드 전체(접힌 가지 포함)를 전달하고 path와 합쳐 canonical 정규화한다. 노출만 된 노드는 방문 처리하지 않는다.
- 최대 10-hop: 9-hop에서 반환된 10-hop 후보는 확장 불가, 10-hop 요청은 검증 후 빈 후보와 hop_limit 반환. Provider 자체에는 depth gate 없음.
- UI 전체 그래프 최대 150 노드/300 관계. 현재 서버는 stateless이며 실제 그래프 전체나 방문 누락을 검증하지 못한다. 기존 노드는 다시 열 수 있으나 방문 노드를 신규 후보로 반환하지 않는다. key 기반 중복 제거 및 오래된 확장 결과 무효화 필요.
- WORK v6: 매칭된 원작은 영화↔도서 가상 1-hop, 물리 근거 양쪽 보존. 미매칭 WORK 종료 노드, 최종 최대 1개.
- Provider별 최대 6개 조회, 최종 최대 3개. personalization_level 0~3(기본 1), 재랭킹 Pool 3+level, 교체 상한 level. 방향 다양성은 기본 후보에 2개 이상이면 최소 2개 유지.
- RAG는 실제 선택한 단일 root→active 경로만 설명한다. paths 배열 정확히 1개, 1~10-hop, 각 hop 실제 edge_refs. 최단 경로 추정 금지. RAG personalize는 강도와 독립.
- Hover/관계 상세는 규칙 기반, 전체 경로 설명은 요청 시 LLM 1회, 실패 시 명시 오류 및 수동 재시도. 자동 fallback 없음.
- 맥락 Provider 및 혼합 경로는 미통합. DB 스키마 변경 없음.

세부 정책: [전체 README](../../README.md) · [개인화](../personalization/README.md) · [RAG](../rag/README.md) · [구조화 Provider](../../structured_relations/migration/README.md).

## 모듈 구성

- `exploration_policy.py`: 공통 제한 상수 및 경로 정책.
- `work_identity.py`: WORK 매핑 및 가상 원작 관계 해석.
- `display_title.py`: 도서 표시용 제목 정제(원본 title 보존).
- `tests/`, `test_work_identity.py`, `test_work_stage2.py`: 공통 정책 및 원작 회귀 검증.
