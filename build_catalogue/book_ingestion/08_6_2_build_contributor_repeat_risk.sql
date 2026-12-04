\timing on

BEGIN ISOLATION LEVEL REPEATABLE READ;

SET LOCAL lock_timeout = '5s';


-- =====================================================
-- 1. 실행 환경 검증
-- =====================================================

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

    IF to_regclass(
        'dictionary_v2.book_keyword_catalogue_risk_v1'
    ) IS NULL THEN

        RAISE EXCEPTION '08_6_1 COMMIT 필요';

    END IF;
END $$;


-- =====================================================
-- 2. ISBN별 PASS 키워드 확보
--
-- 실제 키워드가 수집된 판본만 사용
-- =====================================================

CREATE TEMP TABLE stage_pass AS

SELECT
    d.keyword_id,
    d.content_id,
    d.book_edition_id,
    d.isbn13,
    d.keyword_normalized,
    d.source_weight

FROM dictionary_v2.book_keyword_decision_v1 d

JOIN public.content c
    ON c.content_id = d.content_id

JOIN public.book_edition b
    ON b.book_edition_id = d.book_edition_id
   AND b.content_id = d.content_id
   AND b.isbn13 = d.isbn13

WHERE d.decision = 'PASS'

  AND d.rule_version = 'book-keyword-filter-v2'

  AND c.content_type = 'book'

  AND c.merge_status = 'ACTIVE';


ALTER TABLE stage_pass
ADD PRIMARY KEY (
    keyword_id,
    isbn13
);

CREATE INDEX ON stage_pass(book_edition_id);

ANALYZE stage_pass;


-- =====================================================
-- 3. 08_6_1 위험 테이블과 입력 일치 검증
--
-- 신규 도서가 추가되었다면
-- 앞 단계부터 갱신하도록 보호한다.
-- =====================================================

CREATE TEMP TABLE stage_pass_summary AS

SELECT
    keyword_id,
    content_id,
    keyword_normalized,

    MAX(source_weight)
        AS source_weight,

    COUNT(DISTINCT isbn13)
        AS isbn_count

FROM stage_pass

GROUP BY
    keyword_id,
    content_id,
    keyword_normalized;


ALTER TABLE stage_pass_summary
ADD PRIMARY KEY (keyword_id);


DO $$
BEGIN
    IF (
        SELECT COUNT(*)
        FROM stage_pass
    ) <> (
        SELECT COUNT(*)
        FROM dictionary_v2.book_keyword_decision_v1
        WHERE decision = 'PASS'
          AND rule_version = 'book-keyword-filter-v2'
    ) THEN
        RAISE EXCEPTION 'ISBN 근거 입력 누락';
    END IF;


    IF EXISTS (

        SELECT 1

        FROM stage_pass_summary p

        FULL JOIN
            dictionary_v2.book_keyword_catalogue_risk_v1 r
            USING (keyword_id)

        WHERE p.keyword_id IS NULL
           OR r.keyword_id IS NULL

           OR p.content_id IS DISTINCT FROM
                r.content_id

           OR p.keyword_normalized IS DISTINCT FROM
                r.keyword_normalized

           OR p.source_weight IS DISTINCT FROM
                r.source_weight

           OR p.isbn_count IS DISTINCT FROM
                r.isbn_count

           OR r.rule_version IS DISTINCT FROM
                'book-catalogue-risk-v1'

    ) THEN

        RAISE EXCEPTION
            '08_6_1과 현재 키워드 입력 불일치';

    END IF;

    RAISE NOTICE 'ISBN 및 기존 위험 근거 검증: PASS';

END $$;


-- =====================================================
-- 4. 키워드 근거가 있는 판본 및 작품
--
-- title_key는 동일 제목의 미통합 판본이
-- 반복 근거를 과도하게 증가시키는 것을 방지한다.
-- 작품 ID 자체는 변경하지 않는다.
-- =====================================================

CREATE TEMP TABLE stage_eligible_editions AS

SELECT
    b.book_edition_id,
    b.content_id,
    b.isbn13,
    b.contributors,

    REGEXP_REPLACE(
        LOWER(
            NORMALIZE(
                COALESCE(
                    NULLIF(c.normalized_title, ''),
                    c.title
                ),
                NFKC
            )
        ),
        '[[:space:]]+',
        '',
        'g'
    ) COLLATE "C" AS title_key

FROM (
    SELECT DISTINCT book_edition_id
    FROM stage_pass
) p

JOIN public.book_edition b
    USING (book_edition_id)

JOIN public.content c
    USING (content_id);


ALTER TABLE stage_eligible_editions
ADD PRIMARY KEY (book_edition_id);


DO $$
BEGIN

    IF EXISTS (

        SELECT 1

        FROM stage_eligible_editions

        WHERE jsonb_typeof(contributors)
              IS DISTINCT FROM 'array'

           OR title_key IS NULL

           OR title_key = ''

    ) THEN

        RAISE EXCEPTION '판본 메타데이터 구조 오류';

    END IF;

END $$;


-- =====================================================
-- 5. 판본별 명시적 저자·원작자·역자
--
-- 추론된 역할은 이번 반복 분석에서 제외
-- 이름 일치는 인물 동일성 확정이 아니다.
-- =====================================================

CREATE TEMP TABLE stage_credits AS

WITH normalized AS (

    SELECT
        e.book_edition_id,
        e.content_id,
        e.title_key,

        p.item->>'role'
            AS contributor_role,

        NULLIF(
            BTRIM(
                REGEXP_REPLACE(
                    LOWER(
                        NORMALIZE(
                            p.item->>'name',
                            NFKC
                        )
                    ),
                    '[[:space:]]+',
                    ' ',
                    'g'
                )
            ),
            ''
        ) COLLATE "C" AS contributor_key

    FROM stage_eligible_editions e

    CROSS JOIN LATERAL
        jsonb_array_elements(
            e.contributors
        ) AS p(item)

    WHERE p.item->>'role' IN (
        'author',
        'original_author',
        'translator'
    )

      AND p.item->>'role_basis' = 'EXPLICIT'

)

SELECT DISTINCT
    book_edition_id,
    content_id,
    title_key,
    contributor_role,
    contributor_key

FROM normalized

WHERE contributor_key IS NOT NULL;


ALTER TABLE stage_credits
ADD PRIMARY KEY (
    book_edition_id,
    contributor_role,
    contributor_key
);

ANALYZE stage_credits;


-- =====================================================
-- 6. 기여자별 분석 모집단
--
-- 키워드가 있는 판본만 포함한다.
-- 작품 ID 수와 제목 그룹 수를 모두 보존한다.
-- =====================================================

CREATE TEMP TABLE stage_contributor_population AS

SELECT
    contributor_role,
    contributor_key,

    COUNT(DISTINCT content_id)
        AS contributor_works,

    COUNT(DISTINCT title_key)
        AS contributor_title_groups,

    COUNT(DISTINCT book_edition_id)
        AS contributor_editions

FROM stage_credits

GROUP BY
    contributor_role,
    contributor_key;


ALTER TABLE stage_contributor_population
ADD PRIMARY KEY (
    contributor_role,
    contributor_key
);

ANALYZE stage_contributor_population;


-- =====================================================
-- 7. 키워드와 기여자의 ISBN 근거 연결
--
-- 서로 다른 제목 그룹이 2개 이상인
-- 기여자만 반복 분석 대상으로 사용한다.
--
-- 서로 다른 판본의 저자와 키워드를
-- 임의로 교차 연결하지 않는다.
-- =====================================================

CREATE TEMP TABLE stage_credit_keywords AS

SELECT
    p.keyword_id,
    p.content_id,
    p.keyword_normalized,

    r.match_key COLLATE "C"
        AS match_key,

    c.title_key,
    c.contributor_role,
    c.contributor_key,

    COUNT(DISTINCT p.isbn13)
        AS matched_isbn_count

FROM stage_pass p

JOIN stage_credits c

    ON c.book_edition_id =
       p.book_edition_id

JOIN stage_contributor_population g

    ON g.contributor_role =
       c.contributor_role

   AND g.contributor_key =
       c.contributor_key

JOIN dictionary_v2.book_keyword_catalogue_risk_v1 r

    ON r.keyword_id = p.keyword_id

WHERE g.contributor_title_groups >= 2

GROUP BY
    p.keyword_id,
    p.content_id,
    p.keyword_normalized,
    r.match_key COLLATE "C",
    c.title_key,
    c.contributor_role,
    c.contributor_key;


ALTER TABLE stage_credit_keywords
ADD PRIMARY KEY (
    keyword_id,
    contributor_role,
    contributor_key
);

ANALYZE stage_credit_keywords;


-- =====================================================
-- 8. 기여자별 반복 키워드 집계
--
-- ISBN 수가 아닌 작품 수와 제목 그룹 수 사용
-- =====================================================

CREATE TEMP TABLE stage_repeat_counts AS

SELECT
    contributor_role,
    contributor_key,
    match_key,

    COUNT(DISTINCT content_id)
        AS repeated_works,

    COUNT(DISTINCT title_key)
        AS repeated_title_groups

FROM stage_credit_keywords

GROUP BY
    contributor_role,
    contributor_key,
    match_key

HAVING COUNT(DISTINCT title_key) >= 2;


ALTER TABLE stage_repeat_counts
ADD PRIMARY KEY (
    contributor_role,
    contributor_key,
    match_key
);

ANALYZE stage_repeat_counts;


-- =====================================================
-- 9. 전체 도서 키워드 DF
--
-- 동일 정규화 표현을 기준으로 비교한다.
-- =====================================================

CREATE TEMP TABLE stage_global_df AS

SELECT
    match_key COLLATE "C" AS match_key,

    COUNT(DISTINCT content_id)
        AS global_df

FROM dictionary_v2.book_keyword_catalogue_risk_v1

WHERE rule_version = 'book-catalogue-risk-v1'

GROUP BY match_key COLLATE "C";


ALTER TABLE stage_global_df
ADD PRIMARY KEY (match_key);

ANALYZE stage_global_df;


-- =====================================================
-- 10. 작품-키워드-기여자별 반복 위험 근거
--
-- 반복 신호만 저장한다.
-- 개념 채택 및 보류 판정은 하지 않는다.
-- =====================================================

CREATE TEMP TABLE stage_repeat_risk AS

SELECT
    k.keyword_id,
    k.content_id,
    k.keyword_normalized,
    k.match_key,

    k.contributor_role,
    k.contributor_key,

    k.matched_isbn_count,

    p.contributor_works,
    p.contributor_title_groups,
    p.contributor_editions,

    r.repeated_works,
    r.repeated_title_groups,

    d.global_df,

    ROUND(
        r.repeated_title_groups::numeric

        / NULLIF(
            p.contributor_title_groups,
            0
        ),

        6

    ) AS repeat_ratio,

    ROUND(
        r.repeated_works::numeric

        / NULLIF(
            d.global_df,
            0
        ),

        6

    ) AS contributor_concentration,

    'NAME_AND_ROLE'::text
        AS identity_basis,

    'EXPLICIT'::text
        AS contributor_role_basis,

    'data4library'::text
        AS source,

    'book-contributor-repeat-v1'::text
        AS rule_version

FROM stage_credit_keywords k

JOIN stage_repeat_counts r

    ON r.contributor_role =
       k.contributor_role

   AND r.contributor_key =
       k.contributor_key

   AND r.match_key =
       k.match_key

JOIN stage_contributor_population p

    ON p.contributor_role =
       k.contributor_role

   AND p.contributor_key =
       k.contributor_key

JOIN stage_global_df d

    ON d.match_key =
       k.match_key;


ALTER TABLE stage_repeat_risk
ADD PRIMARY KEY (
    keyword_id,
    contributor_role,
    contributor_key
);

ANALYZE stage_repeat_risk;


-- =====================================================
-- 11. 반복 근거 정합성 검증
-- =====================================================

DO $$
BEGIN

    IF EXISTS (

        SELECT 1
        FROM stage_repeat_risk

        WHERE matched_isbn_count < 1

           OR repeated_title_groups < 2

           OR repeated_title_groups >
              contributor_title_groups

           OR repeated_title_groups >
              repeated_works

           OR repeated_works >
              contributor_works

           OR repeated_works >
              global_df

           OR repeat_ratio IS NULL

           OR repeat_ratio NOT BETWEEN 0 AND 1

           OR contributor_concentration IS NULL

           OR contributor_concentration
              NOT BETWEEN 0 AND 1

    ) THEN

        RAISE EXCEPTION '반복 근거 통계 오류';

    END IF;


    IF EXISTS (

        SELECT 1

        FROM stage_repeat_risk r

        LEFT JOIN
            dictionary_v2.book_keyword_catalogue_risk_v1 k
            USING (keyword_id)

        WHERE k.keyword_id IS NULL

           OR k.content_id IS DISTINCT FROM
              r.content_id

           OR k.keyword_normalized IS DISTINCT FROM
              r.keyword_normalized

           OR r.matched_isbn_count >
              k.isbn_count

    ) THEN

        RAISE EXCEPTION '키워드 근거 참조 오류';

    END IF;

    RAISE NOTICE '반복 횟수 및 비율 검증: PASS';
    RAISE NOTICE 'ISBN 및 키워드 참조 검증: PASS';
    RAISE NOTICE '반복 근거 중복: 0 | PASS';

END $$;


-- =====================================================
-- 12. 반복 위험 근거 저장
--
-- 동일 정책 재실행 시 결과 교체
-- 기존 개념 사전 및 서비스 관계 변경 없음
-- =====================================================

CREATE TABLE IF NOT EXISTS
    dictionary_v2.book_keyword_contributor_repeat_v1 (

        LIKE stage_repeat_risk INCLUDING ALL

    );


DO $$
BEGIN

    IF EXISTS (

        SELECT 1

        FROM dictionary_v2.book_keyword_contributor_repeat_v1

        WHERE rule_version IS DISTINCT FROM
            'book-contributor-repeat-v1'

    ) THEN

        RAISE EXCEPTION '기존 반복 분석 정책 불일치';

    END IF;

END $$;


DELETE FROM
    dictionary_v2.book_keyword_contributor_repeat_v1

WHERE rule_version =
    'book-contributor-repeat-v1';


INSERT INTO
    dictionary_v2.book_keyword_contributor_repeat_v1

SELECT *
FROM stage_repeat_risk;


CREATE INDEX IF NOT EXISTS
    idx_book_keyword_contributor_repeat_content_v1

ON dictionary_v2.book_keyword_contributor_repeat_v1 (
    content_id
);


ANALYZE
    dictionary_v2.book_keyword_contributor_repeat_v1;


DO $$
BEGIN

    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.book_keyword_contributor_repeat_v1
    ) <> (
        SELECT COUNT(*)
        FROM stage_repeat_risk
    ) THEN

        RAISE EXCEPTION '반복 근거 적재 수 불일치';

    END IF;

    RAISE NOTICE '반복 근거 테이블 적재: PASS';

END $$;


-- =====================================================
-- 13. 분석 대상 규모
-- =====================================================

\echo '=== 반복 분석 입력 규모 ==='

SELECT

    (SELECT COUNT(*) FROM stage_pass)
        AS isbn_keyword_links,

    (SELECT COUNT(*) FROM stage_pass_summary)
        AS work_keyword_links,

    (SELECT COUNT(*) FROM stage_eligible_editions)
        AS eligible_editions,

    (
        SELECT COUNT(DISTINCT content_id)
        FROM stage_credits
    ) AS explicit_contributor_works,

    (
        SELECT COUNT(DISTINCT content_id)
        FROM stage_credit_keywords
    ) AS repeat_analysis_works,

    (
        SELECT COUNT(DISTINCT keyword_id)
        FROM stage_credit_keywords
    ) AS repeat_analysis_keywords;


\echo '=== 기여자 역할별 분석 규모 ==='

SELECT

    contributor_role,

    COUNT(*) AS name_groups,

    COUNT(*) FILTER (
        WHERE contributor_title_groups >= 2
    ) AS multi_title_groups,

    MAX(contributor_works)
        AS max_works,

    MAX(contributor_title_groups)
        AS max_title_groups

FROM stage_contributor_population

GROUP BY contributor_role

ORDER BY contributor_role;


-- =====================================================
-- 14. 반복 위험 전체 통계
-- =====================================================

\echo '=== 전체 반복 위험 신호 ==='

SELECT

    COUNT(*) AS evidence_rows,

    COUNT(DISTINCT keyword_id)
        AS keyword_links,

    COUNT(DISTINCT content_id)
        AS works,

    COUNT(DISTINCT match_key)
        AS normalized_terms

FROM stage_repeat_risk;


\echo '=== 기여자 역할별 반복 위험 ==='

SELECT

    contributor_role,

    COUNT(*) AS evidence_rows,

    COUNT(DISTINCT keyword_id)
        AS keyword_links,

    COUNT(DISTINCT content_id)
        AS works,

    COUNT(DISTINCT contributor_key)
        AS contributor_names

FROM stage_repeat_risk

GROUP BY contributor_role

ORDER BY contributor_role;


-- =====================================================
-- 15. 반복 비율 및 집중도 분포
--
-- 아래 구간은 통계 출력용
-- 채택·제외 기준이 아니다.
-- =====================================================

\echo '=== 반복 비율 분포 ==='

SELECT

    contributor_role,

    COUNT(*) FILTER (
        WHERE repeat_ratio < 0.25
    ) AS below_25,

    COUNT(*) FILTER (
        WHERE repeat_ratio >= 0.25
          AND repeat_ratio < 0.50
    ) AS ratio_25_50,

    COUNT(*) FILTER (
        WHERE repeat_ratio >= 0.50
          AND repeat_ratio < 0.75
    ) AS ratio_50_75,

    COUNT(*) FILTER (
        WHERE repeat_ratio >= 0.75
    ) AS ratio_75_plus

FROM stage_repeat_risk

GROUP BY contributor_role

ORDER BY contributor_role;


\echo '=== 기여자 집중도 분포 ==='

SELECT

    contributor_role,

    COUNT(*) FILTER (
        WHERE contributor_concentration < 0.25
    ) AS below_25,

    COUNT(*) FILTER (
        WHERE contributor_concentration >= 0.25
          AND contributor_concentration < 0.50
    ) AS concentration_25_50,

    COUNT(*) FILTER (
        WHERE contributor_concentration >= 0.50
          AND contributor_concentration < 0.75
    ) AS concentration_50_75,

    COUNT(*) FILTER (
        WHERE contributor_concentration >= 0.75
    ) AS concentration_75_plus

FROM stage_repeat_risk

GROUP BY contributor_role

ORDER BY contributor_role;


-- =====================================================
-- 16. 기존 카탈로그 위험 신호와 비교
-- =====================================================

\echo '=== 카탈로그 및 반복 위험 신호 비교 ==='

WITH repeated AS (

    SELECT DISTINCT keyword_id
    FROM stage_repeat_risk

)

SELECT

    COUNT(*) AS total_links,

    COUNT(*) FILTER (

        WHERE k.has_catalogue_risk

          AND r.keyword_id IS NULL

    ) AS catalogue_only,

    COUNT(*) FILTER (

        WHERE NOT k.has_catalogue_risk

          AND r.keyword_id IS NOT NULL

    ) AS repeat_only,

    COUNT(*) FILTER (

        WHERE k.has_catalogue_risk

          AND r.keyword_id IS NOT NULL

    ) AS both_risks,

    COUNT(*) FILTER (

        WHERE NOT k.has_catalogue_risk

          AND r.keyword_id IS NULL

    ) AS neither_detected

FROM dictionary_v2.book_keyword_catalogue_risk_v1 k

LEFT JOIN repeated r
    USING (keyword_id);


-- =====================================================
-- 17. 미매핑 키워드의 반복 신호 규모
-- =====================================================

\echo '=== 미매핑 키워드 반복 위험 ==='

WITH repeated AS (

    SELECT DISTINCT keyword_id
    FROM stage_repeat_risk

)

SELECT

    COUNT(*) AS unmatched_links,

    COUNT(*) FILTER (

        WHERE r.keyword_id IS NOT NULL

    ) AS repeat_risk_links,

    COUNT(*) FILTER (

        WHERE r.keyword_id IS NULL

    ) AS no_repeat_risk_links

FROM dictionary_v2.book_unmatched_term_v1 u

LEFT JOIN repeated r
    USING (keyword_id)

WHERE u.status = 'UNMATCHED'

  AND u.rule_version =
      'book-concept-selection-v1';


-- =====================================================
-- 18. 반복 출현 사례 상위 40개
--
-- 특정 기여자에 집중된 표현 우선 출력
-- =====================================================

\echo '=== 기여자별 반복 키워드 상위 사례 ==='

SELECT DISTINCT

    contributor_role,
    contributor_key,
    match_key,

    repeated_works,
    repeated_title_groups,
    contributor_title_groups,

    global_df,

    repeat_ratio,
    contributor_concentration

FROM stage_repeat_risk

ORDER BY

    repeated_title_groups DESC,

    contributor_concentration DESC,

    repeat_ratio DESC,

    contributor_role,
    contributor_key,
    match_key

LIMIT 40;


-- =====================================================
-- 19. 대표 도서 확인
--
-- 확인용 ID이며 전체 분석 범위와 무관
-- =====================================================

\echo '=== 대표 도서 반복 위험 키워드 ==='

WITH ranked AS (

    SELECT
        r.*,

        c.title,

        ROW_NUMBER() OVER (

            PARTITION BY r.content_id

            ORDER BY
                r.contributor_concentration DESC,
                r.repeated_title_groups DESC,
                r.repeat_ratio DESC,
                r.keyword_id,
                r.contributor_role,
                r.contributor_key

        ) AS sample_rank

    FROM stage_repeat_risk r

    JOIN public.content c
        USING (content_id)

    WHERE r.content_id IN (
        85992,
        87648,
        86451,
        87457,
        86705,
        91359,
        112181,
        112619,
        87797,
        91938,
        100552,
        101255,
        86103
    )

)

SELECT

    content_id,
    title,
    keyword_normalized,

    contributor_role,
    contributor_key,

    repeated_works,
    repeated_title_groups,
    contributor_title_groups,

    global_df,
    repeat_ratio,
    contributor_concentration

FROM ranked

WHERE sample_rank <= 12

ORDER BY
    content_id,
    sample_rank;


-- =====================================================
-- 20. 종료
-- =====================================================

\if :apply

COMMIT;

\echo '[COMMIT 완료]'

\else

ROLLBACK;

\echo '[DRY RUN 완료 - 전체 ROLLBACK]'

\endif
