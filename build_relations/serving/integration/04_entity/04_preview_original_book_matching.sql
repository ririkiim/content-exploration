BEGIN READ ONLY;

SET LOCAL statement_timeout = '120s';

\pset pager off
\timing on

WITH originals AS MATERIALIZED (

    SELECT

        canonical_entity_id AS work_id,

        MIN(entity_name) AS original_title,

        ARRAY_AGG(DISTINCT title)
            AS screen_titles

    FROM serving_v1.content_entity

    WHERE entity_type = 'WORK'
      AND relation_type = 'ORIGINAL_STORY'
      AND fact_status = 'verified'

    GROUP BY canonical_entity_id

),

original_names AS (

    SELECT
        work_id,
        original_title AS variant,
        'ORIGINAL_EXACT' AS name_method

    FROM originals

    UNION

    SELECT
        work_id,

        BTRIM(
            REGEXP_REPLACE(
                TRANSLATE(
                    original_title,
                    '「」『』[]',
                    ''
                ),
                '\s*\([^()]*\)\s*$',
                ''
            )
        ),

        'DECORATION_REMOVED'

    FROM originals

    UNION

    SELECT
        o.work_id,

        BTRIM(
            TRANSLATE(
                s.part,
                '「」『』[]',
                ''
            )
        ),

        'SLASH_COMPONENT'

    FROM originals o

    CROSS JOIN LATERAL
        REGEXP_SPLIT_TO_TABLE(
            o.original_title,
            '/'
        ) AS s(part)

    WHERE o.original_title LIKE '%/%'

),

original_keys AS MATERIALIZED (

    SELECT DISTINCT

        work_id,

        LOWER(
            REGEXP_REPLACE(
                BTRIM(variant),
                '[[:space:]]+',
                '',
                'g'
            )
        ) AS title_key,

        name_method

    FROM original_names

),

books AS MATERIALIZED (

    SELECT
        content_id,
        title,
        publisher,
        pub_year

    FROM serving_v1.content

    WHERE content_type = 'book'

),

book_names AS (

    SELECT
        content_id,
        title AS variant,
        'BOOK_FULL_TITLE' AS name_method

    FROM books

    UNION

    SELECT
        content_id,

        (
            REGEXP_SPLIT_TO_ARRAY(
                title,
                '[:：]|[[:space:]]+[-–—][[:space:]]+'
            )
        )[1],

        'BOOK_SUBTITLE_REMOVED'

    FROM books

    WHERE title ~ '[:：]|[[:space:]]+[-–—][[:space:]]+'

),

book_keys AS MATERIALIZED (

    SELECT DISTINCT

        content_id,

        LOWER(
            REGEXP_REPLACE(
                BTRIM(variant),
                '[[:space:]]+',
                '',
                'g'
            )
        ) AS title_key,

        name_method

    FROM book_names

),

title_matches AS (

    SELECT

        o.work_id,

        b.content_id,

        ARRAY_AGG(
            DISTINCT
            o.name_method || '+' || b.name_method
        ) AS match_methods

    FROM original_keys o

    JOIN book_keys b
      ON b.title_key = o.title_key

    WHERE o.title_key <> ''

    GROUP BY o.work_id, b.content_id

),

existing_links AS (

    SELECT

        canonical_entity_id AS work_id,

        content_id,

        ARRAY_AGG(DISTINCT relation_type)
            AS existing_types,

        ARRAY_AGG(DISTINCT status)
            AS existing_statuses

    FROM serving_v1.content_entity

    WHERE content_type = 'book'
      AND entity_type = 'WORK'

    GROUP BY canonical_entity_id, content_id

),

pairs AS MATERIALIZED (

    SELECT

        COALESCE(t.work_id, e.work_id)
            AS work_id,

        COALESCE(t.content_id, e.content_id)
            AS content_id,

        t.match_methods,

        e.existing_types,
        e.existing_statuses

    FROM title_matches t

    FULL OUTER JOIN existing_links e

      ON e.work_id = t.work_id
     AND e.content_id = t.content_id

),

original_authors AS (

    SELECT DISTINCT

        r.canonical_from_entity_id
            AS work_id,

        p.entity_name AS author_name,

        LOWER(
            REGEXP_REPLACE(
                BTRIM(p.entity_name),
                '[[:space:]]+',
                '',
                'g'
            )
        ) AS author_key,

        r.fact_status,

        r.evidence_status

    FROM serving_v1.entity_relation r

    JOIN serving_v1.entity p

      ON p.entity_id =
         r.canonical_to_entity_id

    WHERE r.relation_type = 'WRITTEN_BY'

),

book_authors AS (

    SELECT DISTINCT

        a.content_id,
        a.author_name,
        a.author_role,
        a.role_basis,

        LOWER(
            REGEXP_REPLACE(
                BTRIM(a.author_name),
                '[[:space:]]+',
                '',
                'g'
            )
        ) AS author_key

    FROM serving_v1.content_author a

    JOIN (
        SELECT DISTINCT content_id
        FROM pairs
    ) p USING (content_id)

    WHERE a.author_role IN (
        'author',
        'original_author',
        'comic_creator'
    )

),

reviewed AS (

    SELECT

        p.*,

        o.original_title,
        o.screen_titles,

        b.title AS book_title,
        b.publisher,
        b.pub_year,

        ARRAY(

            SELECT DISTINCT a.author_name

            FROM original_authors a

            WHERE a.work_id = p.work_id

        ) AS original_author_names,

        ARRAY(

            SELECT DISTINCT a.author_name

            FROM book_authors a

            WHERE a.content_id = p.content_id

        ) AS book_author_names,

        ARRAY(

            SELECT DISTINCT a.author_name

            FROM original_authors a

            JOIN book_authors b

              ON b.author_key = a.author_key

            WHERE a.work_id = p.work_id

              AND b.content_id = p.content_id

              AND a.author_key <> ''

        ) AS matched_authors,

        ARRAY(

            SELECT DISTINCT

                a.author_name
                || ':'
                || COALESCE(a.fact_status, '?')
                || '/'
                || COALESCE(a.evidence_status, '?')

            FROM original_authors a

            WHERE a.work_id = p.work_id

        ) AS original_author_evidence

    FROM pairs p

    JOIN originals o
      ON o.work_id = p.work_id

    JOIN books b
      ON b.content_id = p.content_id

),

classified AS (

    SELECT

        *,

        CASE

            WHEN existing_types IS NOT NULL
                THEN 'EXISTING_LINK_REVIEW'

            WHEN CARDINALITY(original_author_names) = 0
              OR CARDINALITY(book_author_names) = 0
                THEN 'HOLD_AUTHOR_MISSING'

            WHEN CARDINALITY(matched_authors) = 0
                THEN 'HOLD_AUTHOR_MISMATCH'

            WHEN 'ORIGINAL_EXACT+BOOK_FULL_TITLE'
                 = ANY(match_methods)
                THEN 'EXACT_TITLE_AUTHOR_MATCH'

            ELSE 'NORMALIZED_TITLE_AUTHOR_MATCH'

        END AS decision

    FROM reviewed

)

SELECT jsonb_pretty(

    jsonb_build_object(

        'decision_counts',

        (
            SELECT jsonb_object_agg(decision, n)

            FROM (

                SELECT
                    decision,
                    COUNT(*) AS n

                FROM classified

                GROUP BY decision

            ) x
        ),

        'total_candidates',

        (SELECT COUNT(*) FROM classified),

        'new_title_author_matches',

        (
            SELECT COUNT(*)

            FROM classified

            WHERE decision IN (
                'EXACT_TITLE_AUTHOR_MATCH',
                'NORMALIZED_TITLE_AUTHOR_MATCH'
            )
        ),

        'new_matches_and_holds',

        COALESCE(

            (
                SELECT jsonb_agg(
                    to_jsonb(x)
                    ORDER BY
                        x.decision,
                        x.original_title,
                        x.content_id
                )

                FROM classified x

                WHERE existing_types IS NULL
            ),

            '[]'::jsonb
        ),

        'existing_link_review',

        COALESCE(

            (
                SELECT jsonb_agg(
                    to_jsonb(x)
                    ORDER BY x.work_id, x.content_id
                )

                FROM classified x

                WHERE existing_types IS NOT NULL
            ),

            '[]'::jsonb
        ),

        'db_changed', false

    )

);

ROLLBACK;