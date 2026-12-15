-- Indexes and statistics for faster extraction queue lookups (lock and statement timeouts set).
\set ON_ERROR_STOP on

SET lock_timeout = '5s';
SET statement_timeout = '300s';
SET maintenance_work_mem = '32MB';
SET max_parallel_maintenance_workers = 0;

-- Extraction Queue priority lookup
CREATE INDEX CONCURRENTLY IF NOT EXISTS
    idx_preparation_success_input_priority
ON enrichment.preparation_job (input_id, priority)
WHERE status = 'SUCCESS';

-- Verify index definition and validity
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_index
        WHERE indexrelid =
            'enrichment.idx_preparation_success_input_priority'::regclass
          AND indisvalid
          AND indisready
          AND pg_get_indexdef(indexrelid) =
              'CREATE INDEX idx_preparation_success_input_priority ON enrichment.preparation_job USING btree (input_id, priority) WHERE (status = ''SUCCESS''::text)'
    ) THEN
        RAISE EXCEPTION 'Index validation failed';
    END IF;
END;
$$;

-- Disable unnecessary payload statistics
BEGIN;

ALTER TABLE enrichment.content_input
    ALTER COLUMN input_payload SET STATISTICS 0,
    ALTER COLUMN source_snapshot SET STATISTICS 0,
    ALTER COLUMN audit_payload SET STATISTICS 0;

COMMIT;

RESET lock_timeout;
RESET statement_timeout;
RESET maintenance_work_mem;
RESET max_parallel_maintenance_workers;
