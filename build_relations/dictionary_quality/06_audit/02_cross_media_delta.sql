
-- 9. 실제 변경된 작품-개념 연결 확인

\echo '=== 변경된 작품-개념 연결 ==='

CREATE TEMP TABLE changed_membership AS
SELECT m.*
FROM membership m
WHERE NOT EXISTS (
    SELECT 1
    FROM membership x
    WHERE x.phase <> m.phase
      AND x.content_id = m.content_id
      AND x.concept_id = m.concept_id
);

SELECT phase, COUNT(*) AS changed_links
FROM changed_membership
GROUP BY phase;


-- 10. 변경된 연결이 영향을 주는 고유 작품 쌍

\echo '=== 고유 작품 쌍 계산 ==='

CREATE TEMP TABLE affected_pairs AS
SELECT
    LEAST(c.content_id,m.content_id) AS a,
    GREATEST(c.content_id,m.content_id) AS b,
    LEAST(c.media,m.media) || '-' ||
    GREATEST(c.media,m.media) AS media_pair,
    BOOL_OR(c.phase = 'BEFORE') AS old_candidate,
    BOOL_OR(c.phase = 'AFTER') AS new_candidate
FROM changed_membership c
JOIN membership m
    ON m.phase = c.phase
   AND m.concept_id = c.concept_id
   AND m.media <> c.media
   AND m.content_id <> c.content_id
GROUP BY 1,2,3;


-- 다른 키워드로 이미 연결되던 작품인지 확인

CREATE TEMP TABLE pair_delta AS
SELECT
    p.*,

    CASE WHEN old_candidate THEN true ELSE EXISTS (
        SELECT 1
        FROM membership x
        JOIN membership y
            ON y.phase = x.phase
           AND y.concept_id = x.concept_id
        WHERE x.phase = 'BEFORE'
          AND x.content_id = p.a
          AND y.content_id = p.b
    ) END AS before_connected,

    CASE WHEN new_candidate THEN true ELSE EXISTS (
        SELECT 1
        FROM membership x
        JOIN membership y
            ON y.phase = x.phase
           AND y.concept_id = x.concept_id
        WHERE x.phase = 'AFTER'
          AND x.content_id = p.a
          AND y.content_id = p.b
    ) END AS after_connected

FROM affected_pairs p;


\echo '=== 실제 고유 작품 쌍 변화 ==='

SELECT
    media_pair,
    COUNT(*) FILTER (
        WHERE NOT before_connected AND after_connected
    ) AS new_pairs,
    COUNT(*) FILTER (
        WHERE before_connected AND NOT after_connected
    ) AS lost_pairs,
    COUNT(*) FILTER (
        WHERE before_connected AND after_connected
    ) AS preserved_pairs,

    COUNT(*) FILTER (
        WHERE after_connected AND NOT before_connected
    ) -
    COUNT(*) FILTER (
        WHERE before_connected AND NOT after_connected
    ) AS net_gain

FROM pair_delta
GROUP BY media_pair
ORDER BY media_pair;

\copy (SELECT * FROM pair_delta WHERE before_connected IS DISTINCT FROM after_connected) TO '/tmp/dq_final_audit/cross_media_pair_delta.csv' CSV HEADER

ROLLBACK;

