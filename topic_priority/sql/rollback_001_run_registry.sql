-- Roll back migrate_001: drop v2 objects and restore the v0 table names.

BEGIN;
DROP VIEW IF EXISTS topic_quality_v1.topic_features_latest;
DROP VIEW IF EXISTS topic_quality_v1.topic_features_active;
DROP VIEW IF EXISTS topic_quality_v1.topic_features_by_run;
DROP VIEW IF EXISTS topic_quality_v1.feature_run_status;
DROP TRIGGER IF EXISTS active_policy_pass_only ON topic_quality_v1.active_policy;
DELETE FROM topic_quality_v1.active_policy WHERE run_id IS NOT NULL;
ALTER TABLE topic_quality_v1.active_policy DROP COLUMN IF EXISTS run_id;
DROP TABLE IF EXISTS topic_quality_v1.current_corpus;
DROP TABLE IF EXISTS topic_quality_v1.feature_run_member;
DROP TABLE IF EXISTS topic_quality_v1.feature_row;
DROP TABLE IF EXISTS topic_quality_v1.corpus_anchor_stats;
DROP TABLE IF EXISTS topic_quality_v1.corpus_snapshot;
DROP TABLE IF EXISTS topic_quality_v1.feature_run;
DROP FUNCTION IF EXISTS topic_quality_v1.activate_run(text, text);
DROP FUNCTION IF EXISTS topic_quality_v1.guard_active_run();
DROP FUNCTION IF EXISTS topic_quality_v1.guard_run();
DROP FUNCTION IF EXISTS topic_quality_v1.guard_member();
DROP FUNCTION IF EXISTS topic_quality_v1.block_change();
ALTER TABLE topic_quality_v1.topic_features_v0 RENAME CONSTRAINT topic_features_v0_pkey TO topic_features_pkey;
ALTER TABLE topic_quality_v1.topic_features_v0 RENAME TO topic_features;
ALTER INDEX topic_quality_v1.topic_features_v0_content_idx RENAME TO topic_features_content_idx;
ALTER TABLE topic_quality_v1.load_log_v0 RENAME CONSTRAINT load_log_v0_pkey TO load_log_pkey;
ALTER TABLE topic_quality_v1.load_log_v0 RENAME TO load_log;
COMMIT;
