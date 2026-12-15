# UI-06 사용자 프로필 및 초기 선호 설정

UI-05 보완: 초기 줌 0.5, ReactFlow colorMode 제거. 기존 DB DDL 변경 없음.

- POST /api/profile/bootstrap: 서버 생성 익명 키를 HttpOnly, SameSite=Strict 쿠키에 저장. 기존 사용자 조회 또는 생성. 장르 및 상위 30개 주제를 기존 개인화 특성 조회와 동일한 데이터 원천에서 조회.
- POST /api/profile/preferences: 쿠키 사용자만 수정. 허용된 선택지 검증 후 명시적 설문 항목을 트랜잭션에서 교체. 암묵적 선호 및 다른 선호 유형 보존. 초기 가중치 1.0.
- 완료 여부: 브라우저 쿠키(1년), 기존 명시적 선호가 있으면 복원. 빈 설문 완료 여부는 DB에 저장하지 않음.
- 탐색 요청은 쿠키 사용자와 기존 개인화 강도 1 사용. 행동 기록 및 강도 조절 UI는 다음 작업.
- 공개 배포 전 HTTPS, 동일 출처 /api 프록시, PROFILE_SECURE_COOKIE=1 환경변수, 요청 제한, 로그에서 쿠키 제거, 데이터 보존/삭제 정책 및 사용자 안내 필요. 로컬 테스트 키 호환은 secure 모드에서 차단. 쿠키 삭제 시 새 사용자 생성. 동시 최초 접속 탭에서 중복 프로필 생성 가능.
- 검증: python -m unittest service.backend.test_onboarding ; npm.cmd --prefix service/frontend run build. 실제 DB 및 브라우저 검증 필요.
