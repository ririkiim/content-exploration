-- Role groups for topic extraction and job registration. Run as admin after 01_content_lock.sql.

BEGIN;

SET LOCAL lock_timeout = '10s';

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_roles
        WHERE rolname = 'enrichment_worker'
    ) THEN
        CREATE ROLE enrichment_worker NOLOGIN;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_roles
        WHERE rolname = 'enrichment_enqueue'
    ) THEN
        CREATE ROLE enrichment_enqueue NOLOGIN;
    END IF;

    IF EXISTS (
        SELECT 1 FROM pg_roles
        WHERE rolname IN (
            'enrichment_worker',
            'enrichment_enqueue'
        )
        AND (
            rolsuper OR rolcanlogin OR rolcreatedb
            OR rolcreaterole OR rolreplication
            OR rolbypassrls
        )
    ) THEN
        RAISE EXCEPTION '기존 작업 권한 그룹 확인 필요';
    END IF;
END $$;

-- 공통 스키마 접근 권한

GRANT USAGE ON SCHEMA
    enrichment, public, content_policy_v1
TO enrichment_worker, enrichment_enqueue;

GRANT USAGE ON SCHEMA dictionary_v2
TO enrichment_worker;

-- 공통 조회 권한

GRANT SELECT ON
    enrichment.content_input,
    enrichment.content_release,
    enrichment.extraction_job,
    enrichment.extraction_run,
    enrichment.pipeline_config,
    enrichment.preparation_job,
    public.content,
    public.book_service_scope_v1,
    content_policy_v1.release,
    content_policy_v1.content_eligibility
TO enrichment_worker, enrichment_enqueue;

-- 입력 생성 및 영화 대상 선정에 필요한 조회 권한

GRANT SELECT ON
    dictionary_v2.content_concept_v1,
    dictionary_v2.concept,
    dictionary_v2.concept_role_v1,
    public.content_source_map,
    public.raw_tmdb_movie
TO enrichment_worker;

-- 작업 상태 및 게시 결과 갱신

GRANT UPDATE ON
    enrichment.extraction_job,
    enrichment.extraction_run,
    enrichment.preparation_job,
    enrichment.content_release
TO enrichment_worker;

-- 전처리 입력 및 추출 결과 저장

GRANT SELECT, INSERT ON
    enrichment.content_input,
    enrichment.extraction_job,
    enrichment.extraction_run,
    enrichment.topic_candidate,
    enrichment.candidate_evidence,
    enrichment.setting_candidate,
    enrichment.content_release
TO enrichment_worker;

-- 신규 작업 등록

GRANT INSERT ON
    enrichment.extraction_job,
    enrichment.preparation_job
TO enrichment_enqueue;

-- 정책 조회 함수

GRANT EXECUTE ON FUNCTION
    content_policy_v1.is_eligible(bigint,text),
    content_policy_v1.is_eligible_at(bigint,text,text)
TO enrichment_worker, enrichment_enqueue;

-- 제한된 원본 콘텐츠 행 잠금

GRANT EXECUTE ON FUNCTION
    enrichment.lock_content(bigint)
TO enrichment_worker;

-- 작업 테이블에 연결된 시퀀스 사용 권한

SELECT DISTINCT format(
    'GRANT USAGE ON SEQUENCE %I.%I TO enrichment_worker;',
    ns.nspname, s.relname
)
FROM pg_class s
JOIN pg_namespace ns ON ns.oid = s.relnamespace
JOIN pg_depend d ON d.objid = s.oid
JOIN pg_class t ON t.oid = d.refobjid
JOIN pg_namespace nt ON nt.oid = t.relnamespace
WHERE s.relkind = 'S'
  AND d.classid = 'pg_class'::regclass
  AND d.refclassid = 'pg_class'::regclass
  AND d.deptype IN ('a','i')
  AND nt.nspname = 'enrichment'
  AND t.relname IN (
      'content_input',
      'extraction_job',
      'extraction_run',
      'topic_candidate',
      'candidate_evidence',
      'setting_candidate',
      'content_release',
      'preparation_job'
  )
\gexec

SELECT DISTINCT format(
    'GRANT USAGE ON SEQUENCE %I.%I TO enrichment_enqueue;',
    ns.nspname, s.relname
)
FROM pg_class s
JOIN pg_namespace ns ON ns.oid = s.relnamespace
JOIN pg_depend d ON d.objid = s.oid
JOIN pg_class t ON t.oid = d.refobjid
JOIN pg_namespace nt ON nt.oid = t.relnamespace
WHERE s.relkind = 'S'
  AND d.classid = 'pg_class'::regclass
  AND d.refclassid = 'pg_class'::regclass
  AND d.deptype IN ('a','i')
  AND nt.nspname = 'enrichment'
  AND t.relname IN (
      'extraction_job',
      'preparation_job'
  )
\gexec

-- 원본 콘텐츠 직접 수정 권한 검증

DO $$
BEGIN
    IF has_any_column_privilege(
        'enrichment_worker',
        'public.content',
        'UPDATE'
    ) OR has_any_column_privilege(
        'enrichment_enqueue',
        'public.content',
        'UPDATE'
    ) THEN
        RAISE EXCEPTION '원본 콘텐츠 수정 권한 확인 필요';
    END IF;
END $$;

COMMIT;
