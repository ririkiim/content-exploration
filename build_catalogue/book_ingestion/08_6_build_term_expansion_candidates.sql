BEGIN ISOLATION LEVEL REPEATABLE READ;

SET LOCAL lock_timeout = '5s';

DO $$
BEGIN
    IF current_database() <> 'content_exploration' THEN
        RAISE EXCEPTION '대상 DB 오류';
    END IF;

    IF NOT pg_try_advisory_xact_lock(
        hashtext('book_ingestion.v1')::bigint
    ) THEN
        RAISE EXCEPTION '다른 도서 작업 실행 중';
    END IF;

    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.book_concept_service_v1
    ) <> 181904 THEN
        RAISE EXCEPTION '기존 서비스 관계 수 불일치';
    END IF;
END $$;


-- =====================================================
-- 1. 현재 작품별 SELECTED 기준
-- =====================================================

CREATE TEMP TABLE stage_selected_cutoff AS
SELECT
    content_id,
    COUNT(*) AS selected_count,
    MIN(source_weight) AS min_selected_weight
FROM dictionary_v2.book_concept_service_v1
GROUP BY content_id;

ALTER TABLE stage_selected_cutoff
ADD PRIMARY KEY (content_id);


-- =====================================================
-- 2. 미매핑 키워드 통계 및 서비스 편입 가능성
-- =====================================================

CREATE TEMP TABLE stage_terms AS
SELECT
    u.keyword_normalized,

    COUNT(*) AS links,

    COUNT(DISTINCT u.content_id)
        AS document_frequency,

    MAX(u.source_weight)
        AS max_weight,

    AVG(u.source_weight)
        AS avg_weight,

    COUNT(DISTINCT u.content_id) FILTER (
        WHERE COALESCE(s.selected_count, 0) < 10
           OR u.source_weight >= s.min_selected_weight
    ) AS potential_works,

    REGEXP_REPLACE(
        LOWER(NORMALIZE(u.keyword_normalized, NFKC)),
        '[[:space:]]+',
        '',
        'g'
    ) AS compact_key

FROM dictionary_v2.book_unmatched_term_v1 u

LEFT JOIN stage_selected_cutoff s
    USING (content_id)

WHERE u.status = 'UNMATCHED'
  AND u.rule_version = 'book-concept-selection-v1'

GROUP BY u.keyword_normalized;

ALTER TABLE stage_terms
ADD PRIMARY KEY (keyword_normalized);

CREATE INDEX ON stage_terms(compact_key);

ANALYZE stage_terms;


-- =====================================================
-- 3. 기존 사전 정규화 키 생성
-- =====================================================

CREATE TEMP TABLE stage_existing AS
SELECT DISTINCT
    t.normalized_term,
    tc.concept_id,
    REGEXP_REPLACE(
        LOWER(NORMALIZE(t.normalized_term, NFKC)),
        '[[:space:]]+',
        '',
        'g'
    ) AS compact_key

FROM dictionary_v2.term t

JOIN dictionary_v2.term_concept tc
    USING (term_id)

JOIN dictionary_v2.concept c
    USING (concept_id)

WHERE tc.mapping_method = 'SEED_1TO1'
  AND tc.mapping_status = 'PROVISIONAL'
  AND c.concept_status = 'SEED';

CREATE INDEX ON stage_existing(compact_key);

ANALYZE stage_existing;


-- =====================================================
-- 4. 기존 사전 정규화 매핑 후보
-- =====================================================

CREATE TEMP TABLE stage_normalized_match AS
SELECT
    u.keyword_normalized,

    ARRAY_AGG(
        DISTINCT e.concept_id
        ORDER BY e.concept_id
    ) AS candidate_concept_ids,

    ARRAY_AGG(
        DISTINCT e.normalized_term
        ORDER BY e.normalized_term
    ) AS candidate_existing_terms

FROM stage_terms u

JOIN stage_existing e
    USING (compact_key)

WHERE u.compact_key <> ''
  AND u.keyword_normalized <> e.normalized_term

GROUP BY u.keyword_normalized;

ALTER TABLE stage_normalized_match
ADD PRIMARY KEY (keyword_normalized);


-- =====================================================
-- 5. 후보 정제 및 위험 분류
-- =====================================================

CREATE TEMP TABLE stage_classified AS
SELECT
    t.*,

    COALESCE(
        m.candidate_concept_ids,
        ARRAY[]::text[]
    ) AS candidate_concept_ids,

    COALESCE(
        m.candidate_existing_terms,
        ARRAY[]::text[]
    ) AS candidate_existing_terms,

    CASE

        -- 목차, 장, 절, 권차, 페이지

        WHEN t.compact_key ~
            '^(제)?[0-9]+(장|절|부|편|권|쪽|페이지)$'

          OR t.compact_key ~
            '^(part|chapter|section|volume|vol)[0-9]*$'

          OR t.compact_key ~
            '^p[.]?[0-9]+$'

          OR t.compact_key ~
            '^第[一二三四五六七八九十百0-9]+[章節部]$'

            THEN 'HOLD_STRUCTURAL'


        -- 출판 및 기여자 메타데이터

        WHEN t.compact_key IN (
            '출판사',
            '수상',
            '문학상',
            '노벨문학상',
            '번역가',
            '번역',
            '집필',
            '마감',
            '박사',
            '진학',
            '이름',
            '지음',
            '지은이',
            '옮긴이',
            '공저',
            '완역판',
            '판본',
            '초판한정',
            '머리말',
            '표지'
        )

            THEN 'HOLD_BOOK_META'


        -- 명확한 일반 표현

        WHEN t.compact_key IN (
            '방법',
            '다양',
            '가지',
            '누구',
            '필요',
            '설명',
            '내용',
            '이들',
            '것들',
            '이번',
            '당시',
            '얼마',
            '대략',
            '여전',
            '구석구석',
            '뭘까'
        )

            THEN 'HOLD_GENERIC'


        -- 연도 표현

        WHEN t.compact_key ~
            '^[0-9]{3,4}년(대)?$'

            THEN 'HOLD_YEAR'


        -- 숫자 및 기호 중심 표현

        WHEN NOT (
            t.compact_key ~
            '[[:alpha:]가-힣一-龯ぁ-んァ-ヶ]'
        )

          OR t.compact_key ~
            '^[0-9]+(년|년간|개월|월|일|세|차)$'

            THEN 'HOLD_NUMERIC'


        -- 기존 도서 BROAD 기준 유지

        WHEN t.document_frequency >= 963

            THEN 'HOLD_BROAD'


        -- 안전한 한글 띄어쓰기 후보
        -- 아직 동일 개념으로 확정하지 않음

        WHEN CARDINALITY(
            m.candidate_concept_ids
        ) = 1

          AND t.keyword_normalized ~
              '^[가-힣[:space:]]+$'

          AND CHAR_LENGTH(t.compact_key) >= 3

          AND NOT EXISTS (
              SELECT 1
              FROM UNNEST(
                  m.candidate_existing_terms
              ) AS x(term)
              WHERE x.term !~
                  '^[가-힣[:space:]]+$'
          )

            THEN 'CANDIDATE_EXISTING'


        -- 숫자, 혼합 표현 및 복수 매핑 등

        WHEN m.keyword_normalized IS NOT NULL

            THEN 'HOLD_NORMALIZATION_RISK'


        ELSE 'CANDIDATE_NEW'

    END AS decision

FROM stage_terms t

LEFT JOIN stage_normalized_match m
    USING (keyword_normalized);


-- =====================================================
-- 6. 처리 우선순위
-- =====================================================

CREATE TEMP TABLE stage_candidates AS
SELECT
    c.*,

    CASE

        WHEN decision = 'CANDIDATE_EXISTING'

            THEN 'P0_EXISTING'

        WHEN decision = 'CANDIDATE_NEW'
         AND potential_works > 0

            THEN 'P1_IMPACT'

        WHEN decision = 'CANDIDATE_NEW'

            THEN 'P2_REMAINING'

        ELSE 'HOLD'

    END AS processing_priority,

    'data4library'::text AS source,

    'book-term-expansion-v1'::text AS rule_version

FROM stage_classified c;

ALTER TABLE stage_candidates
ADD PRIMARY KEY (keyword_normalized);


-- =====================================================
-- 7. 후보 및 기존 사전 보존 검증
-- =====================================================

DO $$
BEGIN
    IF (
        SELECT COUNT(*)
        FROM stage_candidates
    ) <> 128086 THEN
        RAISE EXCEPTION '고유 키워드 수 불일치';
    END IF;

    IF (
        SELECT SUM(links)
        FROM stage_candidates
    ) <> 510684 THEN
        RAISE EXCEPTION '미매핑 관계 수 불일치';
    END IF;

    IF (
        SELECT COUNT(*)
        FROM stage_normalized_match
    ) <> 154 THEN
        RAISE EXCEPTION '정규화 후보 수 불일치';
    END IF;

    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.concept
    ) <> 19443 THEN
        RAISE EXCEPTION '기존 개념 사전 변경 감지';
    END IF;

    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.book_concept_service_v1
    ) <> 181904 THEN
        RAISE EXCEPTION '기존 도서 서비스 관계 변경';
    END IF;

    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.v_content_concept_catalogue_v1
    ) <> 306814 THEN
        RAISE EXCEPTION '통합 서비스 관계 변경';
    END IF;

    RAISE NOTICE '미매핑 데이터 보존: PASS';
    RAISE NOTICE '기존 사전 보존: PASS';
    RAISE NOTICE '기존 서비스 관계 보존: PASS';

END $$;


-- =====================================================
-- 8. 후보 테이블 저장
-- =====================================================

CREATE TABLE IF NOT EXISTS
    dictionary_v2.book_term_expansion_candidate_v1 (
        LIKE stage_candidates INCLUDING ALL
    );

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM dictionary_v2.book_term_expansion_candidate_v1
        WHERE rule_version IS DISTINCT FROM
            'book-term-expansion-v1'
    ) THEN
        RAISE EXCEPTION '기존 확장 정책 불일치';
    END IF;
END $$;

DELETE FROM
    dictionary_v2.book_term_expansion_candidate_v1
WHERE rule_version = 'book-term-expansion-v1';

INSERT INTO
    dictionary_v2.book_term_expansion_candidate_v1

SELECT *
FROM stage_candidates;

CREATE INDEX IF NOT EXISTS
    idx_book_term_expansion_priority_v1

ON dictionary_v2.book_term_expansion_candidate_v1 (
    processing_priority,
    potential_works DESC,
    max_weight DESC
);

ANALYZE dictionary_v2.book_term_expansion_candidate_v1;


-- =====================================================
-- 9. 결과 출력
-- =====================================================

\echo '=== 신규 개념 후보 분류 ==='

SELECT
    decision,
    COUNT(*) AS terms,
    SUM(links) AS links,
    SUM(potential_works) AS potential_links

FROM stage_candidates

GROUP BY decision

ORDER BY terms DESC;


\echo '=== 처리 우선순위별 규모 ==='

SELECT
    processing_priority,
    COUNT(*) AS terms,
    SUM(links) AS links,
    SUM(potential_works) AS potential_links

FROM stage_candidates

GROUP BY processing_priority

ORDER BY processing_priority;


\echo '=== 신규 후보 DF 및 우선순위 분포 ==='

SELECT
    processing_priority,

    COUNT(*) FILTER (
        WHERE document_frequency = 1
    ) AS df_1,

    COUNT(*) FILTER (
        WHERE document_frequency BETWEEN 2 AND 5
    ) AS df_2_5,

    COUNT(*) FILTER (
        WHERE document_frequency >= 6
    ) AS df_6_plus

FROM stage_candidates

WHERE decision = 'CANDIDATE_NEW'

GROUP BY processing_priority

ORDER BY processing_priority;


\echo '=== 기존 개념 매핑 후보 상위 30개 ==='

SELECT
    keyword_normalized,
    candidate_existing_terms,
    document_frequency AS df,
    potential_works,
    decision

FROM stage_candidates

WHERE CARDINALITY(candidate_concept_ids) > 0

ORDER BY
    document_frequency DESC,
    keyword_normalized

LIMIT 30;


\echo '=== P1 신규 후보 상위 50개 ==='

SELECT
    keyword_normalized,
    document_frequency AS df,
    max_weight,
    ROUND(avg_weight, 2) AS avg_weight,
    potential_works

FROM stage_candidates

WHERE processing_priority = 'P1_IMPACT'

ORDER BY
    potential_works DESC,
    max_weight DESC NULLS LAST,
    keyword_normalized

LIMIT 50;


\echo '=== P1 DF 1 신규 후보 상위 30개 ==='

SELECT
    keyword_normalized,
    max_weight,
    potential_works

FROM stage_candidates

WHERE processing_priority = 'P1_IMPACT'
  AND document_frequency = 1

ORDER BY
    max_weight DESC NULLS LAST,
    keyword_normalized

LIMIT 30;


\echo '=== 주요 도서 특화 후보 ==='

SELECT
    keyword_normalized,
    document_frequency AS df,
    max_weight,
    potential_works,
    decision,
    processing_priority

FROM stage_candidates

WHERE keyword_normalized IN (
    '스토아',
    '스토아철학',
    '전체주의',
    '전체주의적',
    '인지혁명',
    '과학혁명',
    '농업혁명',
    '공진화',
    '에픽테토스',
    '싱클레어',
    '양자컴퓨터',
    '레디스',
    '자연법',
    '혐오표현',
    '진화론',
    '사상경찰'
)

ORDER BY keyword_normalized;


-- =====================================================
-- 10. 종료
-- =====================================================

\if :apply

COMMIT;

\echo '[COMMIT 완료]'

\else

ROLLBACK;

\echo '[DRY RUN 완료 - 전체 ROLLBACK]'

\endif