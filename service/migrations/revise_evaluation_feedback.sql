-- Run AFTER create_user_evaluation_event.sql has been applied, by DB administrator.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='30s';
DO $$ DECLARE c text; n integer; BEGIN
 IF current_database() <> 'content_exploration_r09' THEN RAISE EXCEPTION 'Wrong database'; END IF;
 IF to_regclass('public.user_evaluation_event') IS NULL THEN RAISE EXCEPTION 'Apply original evaluation migration first'; END IF;
 SELECT count(*),min(conname) INTO n,c FROM pg_constraint WHERE conrelid='public.user_evaluation_event'::regclass AND contype='c' AND pg_get_constraintdef(oid) LIKE '%event_type%';
 IF n<>1 THEN RAISE EXCEPTION 'Unexpected evaluation event constraints'; END IF;
 EXECUTE format('ALTER TABLE public.user_evaluation_event DROP CONSTRAINT %I',c);
 SELECT count(*),min(conname) INTO n,c FROM pg_constraint WHERE conrelid='public.user_interaction'::regclass AND contype='c' AND pg_get_constraintdef(oid) LIKE '%event_type%';
 IF n<>1 THEN RAISE EXCEPTION 'Unexpected interaction event constraints'; END IF;
 EXECUTE format('ALTER TABLE public.user_interaction DROP CONSTRAINT %I',c);
END $$;
ALTER TABLE public.user_interaction ADD CONSTRAINT chk_ui_event_type CHECK(event_type IN ('impression','select','view','like','dislike','unlike'));
ALTER TABLE public.user_evaluation_event ADD CONSTRAINT chk_uee_event_type CHECK(event_type IN ('session_start','search','search_select','exploration_start','node_select','node_expand','path_change','detail_view','rag_request','rag_success','rag_failure','rag_view','exploration_end','expansion_feedback'));
COMMIT;
SELECT conrelid::regclass AS table_name, conname,pg_get_constraintdef(oid) AS definition FROM pg_constraint WHERE conrelid IN ('public.user_interaction'::regclass,'public.user_evaluation_event'::regclass) AND contype='c' AND pg_get_constraintdef(oid) LIKE '%event_type%';
