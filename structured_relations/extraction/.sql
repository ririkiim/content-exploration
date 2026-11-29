BEGIN;

DO $$
DECLARE
    fn_sql text;
BEGIN
    SELECT pg_get_functiondef(
        'public.set_content_concept_status(
            bigint,text,text,text,text,jsonb,uuid
        )'::regprocedure
    )
    INTO fn_sql;

    fn_sql := replace(
        fn_sql,
        'public.content_concept_status_log',
        'public.content_entity_status_log'
    );

    fn_sql := replace(
        fn_sql,
        'public.content_concept ',
        'public.content_entity '
    );

    fn_sql := regexp_replace(
        fn_sql,
        '\mcontent_concept_id\M',
        'content_entity_id',
        'g'
    );

    EXECUTE fn_sql;
END;
$$;

COMMIT;


BEGIN;

DO $$
DECLARE
    fn_sql text;
BEGIN
    SELECT pg_get_functiondef(
        'public.set_content_concept_status(bigint,text,text,text,text,jsonb,uuid)'::regprocedure
    )
    INTO fn_sql;

    fn_sql := regexp_replace(
        fn_sql,
        '\mpublic\.content_concept\M',
        'public.content_entity',
        'g'
    );

    EXECUTE fn_sql;
END;
$$;

COMMIT;