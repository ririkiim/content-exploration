# Frontend
React + TypeScript + Vite. 개발 서버 127.0.0.1:5173, /api proxy 127.0.0.1:8000.

## UI-02 API 기반
- src/api: fetch 기반 API, AbortSignal, HTTP 오류 보존. 자동 재시도 없음.
- src/types: OpenAPI 및 실제 structured 응답과 백엔드 소스 기반 타입. 미정의 메타데이터는 unknown. 런타임 전체 스키마 검증은 미구현.
- 관계 요청은 table/id만 전달하며 가상 원작의 두 근거를 보존. JS 안전 정수 범위 초과 ID는 요청에서 거부.
- data/: 로컬 API 샘플 및 테스트 데이터. 소스와 분리.
- Zustand 탐색 상태는 UI-05에서 실제 경로/방문/동시 요청 정책과 함께 구현. context provider 미통합.

## 검증 (PowerShell, frontend 경로)
```powershell
npm.cmd run build
npm.cmd run lint
$testOut = Join-Path ([System.IO.Path]::GetTempPath()) ('frontend-api-' + [guid]::NewGuid())
npx.cmd --no-install tsc --ignoreConfig --outDir $testOut --strict --noUncheckedIndexedAccess --target es2023 --module commonjs --ignoreDeprecations 6.0 --moduleResolution node src/api/client.ts src/api/contents.ts src/api/exploration.ts src/api/relations.ts src/api/explanation.ts
node tests/api-contract.test.cjs $testOut
```
테스트는 data/frontend_explore_response.json 필요. 네트워크/LLM 호출 없음. 임시 컴파일 결과는 OS 임시 폴더에 저장.

## UI-03 검색 및 상세 패널
- 명시적 검색, 유형 필터, 20건 페이지, 클릭 시 상세 조회. 검색 결과에는 이미지 없음.
- TanStack Query: 60초 staleTime, 자동 재시도/포커스 재조회 없음, AbortSignal 전달.
- 도서 검색 결과는 판본 연도 미표시(검색 응답에 pub_year 없음), 상세는 pub_year만 사용.
- 선택 상태는 검색 변경 시 유지. 이미지 실패 대체 화면. 그래프 시작 버튼은 아직 연결하지 않음.
- 브라우저 검증: 채식주의자 검색, 영화/도서 필터, 페이지 이동, 영화/도서 선택, 이미지 없음/표지, 서버 중단 시 오류 및 수동 재시도. npm run build/lint 및 기존 API 계약 테스트 실행.

## UI-04 최초 관계 그래프
- 검색 드롭다운, 명시적 탐색 시작, 최초 구조화 후보 API 조회(강도 0, 익명), 노드 선택 상세 정보, 하단 0~1-hop 경로, 확대/축소/이동.
- 좌측 structured, 우측 context 배치 함수. 현재 API는 structured만 지원하며 context는 실제 통합 후 타입 및 핸들 수정 필요. 빈 후보를 채우지 않음.
- 후속 확장, 세션 방문 집합, Zustand, 관계 상세, 개인화 홈 설정/초기 설문, RAG는 후속 단계. 새 탐색 시 기존 그래프 교체. 탐색 중 다른 검색 결과 선택은 확인 후 새 루트로 시작.
- UI-03 상세 디자인 유지, 미사용 ContentType import 제거 포함.

## UI-04 수정
- 초기 viewport zoom 0.5 고정, 원형 180px 노드(초기 화면 90px), 좌우 직선 연결, 동일 측 후보 간격 210px. 전체 맞춤은 Controls에서 수동 실행. 패널 크기 변경 시 현재 zoom 유지 및 viewport 중심 이동.
- 노드에 유형 아이콘과 관계 명칭 표시, 복수 명칭 중복 제거. 연결선은 hover 시 관계 명칭만 표시. short_description 미사용, 백엔드 유지. 관계 근거 클릭은 UI-06 예정.
- 콘텐츠 선택 시에만 상세 패널 표시. 닫기 버튼 및 그래프 빈 공간 클릭은 패널만 닫으며 활성 경로 유지. 엔티티 상세 패널 제거. 초기 검색 화면도 패널 없이 시작.
- 현재 1-hop만 지원. 실제 context 후보, 다단계 상태, 홈 개인화 설정 및 RAG는 후속 단계. 초기 zoom과 글자 크기는 브라우저 검증 후 조정 가능.

## UI-04 최종 인터랙션 (이전 UI-03/04 설명보다 우선)
- 검색 결과에 42px 폭의 2:3 표지 표시. 상세와 공통 ContentCover 사용, 누락/실패 시 회색 배경과 유형 SVG. 마인드맵에는 이미지 없음.
- 검색 선택은 루트만 생성. 루트 클릭 전 관계 API 비활성화, 클릭 후 첫 후보 조회. 동일 루트 재클릭은 확장 상태 유지. 새 루트는 상태 초기화.
- 활성 콘텐츠 노드의 정보 버튼만 상세 패널을 열며 관계 확장과 분리. 다른 노드 선택 또는 빈 공간 클릭/닫기 버튼은 패널 닫기. 초기 루트에도 정보 버튼 제공. 그래프 인스턴스는 후보 로딩 중에도 유지.
- 영화/TV/도서 SVG 공통 사용, PERSON 및 추상 아이콘 유지. 더블클릭 확대 비활성화. 다단계 확장은 UI-05 예정.

## UI-05 다단계 탐색 (이전 단계 설명보다 우선)
- 초기 zoom 0.7, 사용자 zoom 유지. 루트만 시작, 노드 클릭으로 확장. 기존 좌표 유지, 외곽 배치 및 노드 겹침 회피(엣지 교차 최소화는 미구현).
- 세션 상태는 React 컴포넌트 메모리 및 순수 graphSession 함수로 관리. 새 루트/새 탐색/새로고침 시 초기화. Zustand 및 영속화는 도입하지 않음.
- 방문 집합은 선택 경로의 노드만 누적. API canonical 키 사용, 노드 전역 중복 방지. 경로별 확장 결과 재사용, 이전 요청 취소 및 늦은 응답 무시. 실패 수동 재시도.
- 경로 및 실제 edge_refs 보존, 여러 알려진 경로는 하단 선택 가능. 가지 접기/펼치기는 삭제하지 않고 표시만 변경하며 공유 노드는 다른 열린 연결이 있으면 유지.
- 10-hop, 150 nodes, 300 edges 제한. 개인화 강도 0, 기존 구조화 API 유지. 관계 상세 및 RAG UI는 UI-06.
- 검증: build/lint, graph-layout.test.cjs 및 graph-session.test.cjs. 실제 브라우저에서 분기 이동, 경로 선택, 상세 버튼, 접기/펼치기, 확대 상태 유지 확인.
