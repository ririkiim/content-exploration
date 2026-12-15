-- 원작 매칭 v2 로컬 적재 되돌리기 (로컬 DB 전용)
BEGIN;
DELETE FROM public.content_entity_evidence WHERE source_name LIKE 'original_work_match_v2%';
CREATE TEMP TABLE v2_work AS
  SELECT DISTINCT entity_id FROM public.content_entity WHERE policy_version LIKE 'original-work-v2%';
DELETE FROM public.content_entity WHERE policy_version LIKE 'original-work-v2%';
-- v2 가 만든 WORK 중 더 이상 아무 데도 안 쓰이는 것만 지운다
DELETE FROM public.entity e USING v2_work v
 WHERE e.entity_id = v.entity_id AND e.entity_type = 'WORK'
   AND NOT EXISTS (SELECT 1 FROM public.content_entity ce WHERE ce.entity_id = e.entity_id);
COMMIT;
