
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;

SET LOCAL max_parallel_workers_per_gather = 0;
SET LOCAL statement_timeout = 0;

\echo '=== 가족·가정: 도서 키워드 최초 정제 판정 ==='

SELECT
    keyword_normalized,
    decision,
    COUNT(*) AS evidence_rows,
    COUNT(DISTINCT content_id) AS books
FROM dictionary_v2.book_keyword_decision_v1
WHERE keyword_normalized IN ('가족', '가정')
GROUP BY 1, 2
ORDER BY 1, 3 DESC;


\echo '=== 가족·가정: 도서 키워드 확장 판정 ==='

SELECT
    keyword_normalized,
    decision,
    COUNT(DISTINCT content_id) AS books
FROM dictionary_v2.book_keyword_expansion_decision_v1
WHERE keyword_normalized IN ('가족', '가정')
GROUP BY 1, 2
ORDER BY 1, 3 DESC;


\echo '=== 가족·가정: 개념 선택 판정 ==='

SELECT
    c.concept_label,
    d.concept_class,
    d.decision,
    COUNT(DISTINCT d.content_id) AS books
FROM dictionary_v2.book_concept_decision_v1 d
JOIN dictionary_v2.concept c USING (concept_id)
WHERE c.concept_label IN ('가족', 'family', '가정')
GROUP BY 1, 2, 3
ORDER BY 1, 4 DESC;


\echo '=== 엔터티 관계 유형별 실제 서비스 정책 ==='

SELECT
    relation_type,
    COUNT(*) AS total,

    COUNT(*) FILTER (
        WHERE graph_export_eligible
    ) AS exported,

    COUNT(*) FILTER (
        WHERE explicit_exploration_eligible
    ) AS explicit,

    COUNT(*) FILTER (
        WHERE general_semantic_eligible
    ) AS semantic,

    COUNT(*) FILTER (
        WHERE traversal_eligible
    ) AS traversal,

    COUNT(*) FILTER (
        WHERE next_hop_eligible
    ) AS next_hop

FROM serving_v2.edge
WHERE edge_group = 'CONTENT_ENTITY'
GROUP BY relation_type
ORDER BY total DESC;

ROLLBACK;

