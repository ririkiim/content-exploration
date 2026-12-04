BEGIN ISOLATION LEVEL REPEATABLE READ;
SET LOCAL max_parallel_workers_per_gather = 0;
SET LOCAL statement_timeout = '300s';

CREATE TEMP TABLE delta_books AS

SELECT DISTINCT
    jsonb_array_elements_text(
        manifest->'eligible_content_ids'
    )::bigint AS content_id

FROM dictionary_v2.book_keyword_delta_run_v1

WHERE run_id = 'book-delta-20261201-01';

CREATE TEMP TABLE delta_scope AS

SELECT
    d.content_id,
    c.title,
    c.merge_status,
    s.service_status,
    g.representative_content_id,
    g.is_visible

FROM delta_books d

JOIN public.content c
    ON c.content_id = d.content_id

LEFT JOIN public.book_service_scope_v1 s
    ON s.content_id = d.content_id

LEFT JOIN public.book_service_group_v2 g
    ON g.content_id = d.content_id;

CREATE TEMP TABLE new_representatives AS

SELECT DISTINCT
    representative_content_id AS content_id

FROM delta_scope

WHERE service_status = 'ON'
  AND representative_content_id IS NOT NULL;

CREATE TEMP TABLE representative_authors AS

SELECT

    e.content_id,

    string_agg(

        DISTINCT regexp_replace(
            lower(trim(a.item->>'name')),
            '[[:space:][:punct:]]+',
            '',
            'g'
        ),

        '|' ORDER BY regexp_replace(
            lower(trim(a.item->>'name')),
            '[[:space:][:punct:]]+',
            '',
            'g'
        )

    ) AS author_key

FROM public.book_edition e

JOIN public.book_service_group_v2 g
    ON g.content_id = e.content_id

CROSS JOIN LATERAL jsonb_array_elements(

    CASE

        WHEN jsonb_typeof(e.contributors) = 'array'
        THEN e.contributors

        ELSE '[]'::jsonb

    END

) a(item)

WHERE g.content_id = g.representative_content_id
  AND g.is_visible
  AND e.is_representative
  AND lower(a.item->>'role') = 'author'
  AND trim(a.item->>'name') <> ''

GROUP BY e.content_id;

CREATE TEMP TABLE representative_identity AS

SELECT
    g.content_id,
    c.title,
    a.author_key,

    regexp_replace(

        lower(

            split_part(

                regexp_replace(
                    c.title,
                    '\([^)]*\)|\[[^]]*\]',
                    '',
                    'g'
                ),

                ':',
                1

            )

        ),

        '[[:space:][:punct:]]+',
        '',
        'g'

    ) AS title_key

FROM public.book_service_group_v2 g

JOIN public.content c
    USING (content_id)

JOIN public.book_service_scope_v1 s
    USING (content_id)

LEFT JOIN representative_authors a
    USING (content_id)

WHERE g.is_visible
  AND g.content_id = g.representative_content_id
  AND s.service_status = 'ON';

CREATE TEMP TABLE duplicate_candidates AS

SELECT

    n.content_id AS new_id,
    n.title AS new_title,

    o.content_id AS other_id,
    o.title AS other_title,

    n.author_key,

    CASE

        WHEN d.content_id IS NOT NULL
        THEN 'NEW_TO_NEW'

        ELSE 'NEW_TO_OLD'

    END AS duplicate_type

FROM new_representatives r

JOIN delta_books nd
    ON nd.content_id = r.content_id

JOIN representative_identity n
    ON n.content_id = r.content_id

JOIN representative_identity o

    ON o.title_key = n.title_key

    AND o.author_key = n.author_key

    AND o.content_id <> n.content_id

LEFT JOIN delta_books d
    ON d.content_id = o.content_id

WHERE n.author_key IS NOT NULL
  AND n.title_key <> ''

  AND (

      d.content_id IS NULL

      OR n.content_id < o.content_id

  );

\echo '=== 기존 중복 후보 재현 ==='

SELECT duplicate_type, COUNT(*) AS pairs
FROM duplicate_candidates
GROUP BY 1
ORDER BY 1;

CREATE TEMP TABLE review_ids AS

SELECT new_id AS content_id
FROM duplicate_candidates

UNION

SELECT other_id
FROM duplicate_candidates;

CREATE UNIQUE INDEX ON review_ids(content_id);


-- 대표 작품의 기존 그룹 및 구성 판본

CREATE TEMP TABLE group_metadata AS

SELECT
    g.representative_content_id AS content_id,

    COUNT(*) AS members,

    array_agg(
        DISTINCT g.group_type
    ) AS group_types,

    array_agg(
        DISTINCT g.normalized_volume_label
    ) FILTER (
        WHERE NULLIF(
            btrim(g.normalized_volume_label), ''
        ) IS NOT NULL
    ) AS normalized_volumes,

    array_agg(
        DISTINCT g.original_volume_label
    ) FILTER (
        WHERE NULLIF(
            btrim(g.original_volume_label), ''
        ) IS NOT NULL
    ) AS original_volumes

FROM public.book_service_group_v2 g

JOIN review_ids r
ON r.content_id = g.representative_content_id

GROUP BY 1;


-- 원천 판본의 권차 및 형식 근거

CREATE TEMP TABLE edition_metadata AS

SELECT

    g.representative_content_id AS content_id,

    COUNT(DISTINCT b.book_edition_id)
        AS editions,

    array_agg(
        DISTINCT es.metadata->>'volume'
    ) FILTER (
        WHERE NULLIF(
            btrim(es.metadata->>'volume'), ''
        ) IS NOT NULL
    ) AS source_volumes,

    BOOL_OR(
        COALESCE(
            es.metadata->'categories'::text,
            'null'::jsonb
        )::text ~ '웹툰|그래픽 노블|만화'
    ) AS comic_hint

FROM public.book_service_group_v2 g

JOIN review_ids r
ON r.content_id = g.representative_content_id

JOIN public.book_edition b
ON b.content_id = g.content_id

LEFT JOIN book_ingestion.edition_state es
ON es.book_edition_id = b.book_edition_id

GROUP BY 1;


CREATE TEMP TABLE book_identity_review AS

SELECT

    r.content_id,

    c.title,
    c.original_title,

    jsonb_build_object(

        'group_types', g.group_types,
        'members', g.members,
        'editions', e.editions,

        'normalized_volumes',
        g.normalized_volumes,

        'original_volumes',
        g.original_volumes,

        'source_volumes',
        e.source_volumes,

        'comic_hint',
        e.comic_hint

    ) AS edition_evidence

FROM review_ids r

JOIN public.content c USING (content_id)

LEFT JOIN group_metadata g USING (content_id)

LEFT JOIN edition_metadata e USING (content_id);


\echo '=== 전체 판본 중복 후보 검토 자료 ==='

\pset format unaligned
\pset fieldsep ' | '

SELECT

    p.duplicate_type,
    p.author_key,

    p.new_id,
    a.title AS new_title,
    a.original_title AS new_original,
    a.edition_evidence AS new_evidence,

    p.other_id,
    b.title AS other_title,
    b.original_title AS other_original,
    b.edition_evidence AS other_evidence

FROM duplicate_candidates p

JOIN book_identity_review a
ON a.content_id = p.new_id

JOIN book_identity_review b
ON b.content_id = p.other_id

ORDER BY
    p.duplicate_type,
    a.title,
    p.new_id,
    p.other_id;

ROLLBACK;

