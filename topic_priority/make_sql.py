# Generate the feature store SQL (schema template, migrate, rollback) from build_features column types.

from pathlib import Path

from topic_priority import build_features as bf

HERE = Path(__file__).resolve().parent
CORPUS_COLS = ["anchor_df", "min_anchor_df", "median_anchor_df", "max_anchor_df",
               "mean_anchor_idf", "min_anchor_idf", "is_hub_anchor", "corpus_snapshot_id"]
NOT_NULL = {"topic_id", "content_id", "content_type", "feature_version", "input_hash", "topic_content_hash"}


def topic_columns():
    F = bf.read_pq(sorted((HERE / "runs").glob("*/topic_features.parquet"))[0])
    return [c for c in F.columns if c not in CORPUS_COLS]


def typ(c):
    if c in bf.INT_COLS:
        return "bigint"
    if c in bf.FLOAT_COLS:
        return "double precision"
    if c in bf.BOOL_COLS:
        return "boolean"
    if c in bf.LIST_COLS:
        return "text[]"
    return "text"


def new_objects(s, cols, with_active_policy):
    coldefs = ",\n".join(f"    {c} {typ(c)}{' NOT NULL' if c in NOT_NULL else ''}" for c in cols)
    active = f"""
CREATE TABLE {s}.active_policy (
    policy_kind    text PRIMARY KEY,
    policy_version text NOT NULL,
    activated_at   timestamptz NOT NULL DEFAULT now(),
    run_id         text REFERENCES {s}.feature_run (run_id),
    FOREIGN KEY (policy_kind, policy_version) REFERENCES {s}.policy_version (policy_kind, policy_version)
);""" if with_active_policy else f"""
ALTER TABLE {s}.active_policy ADD COLUMN run_id text REFERENCES {s}.feature_run (run_id);"""
    return f"""
-- 실행 등록부: 계산 순서(최신)와 검증·활성을 분리한다. 검증 PASS 인 run 만 활성화할 수 있다.
CREATE TABLE {s}.feature_run (
    run_id             text PRIMARY KEY,
    run_kind           text NOT NULL CHECK (run_kind IN ('topic_features', 'topic_cluster', 'anchor_cluster')),
    feature_version    text NOT NULL,
    corpus_snapshot_id text,
    source_snapshot_id text,
    created_at         timestamptz NOT NULL DEFAULT now(),
    validation_status  text NOT NULL DEFAULT 'PENDING' CHECK (validation_status IN ('PENDING', 'PASS', 'FAIL')),
    validation_report  jsonb,
    validated_at       timestamptz,
    activated_at       timestamptz,
    manifest_sha256    text,
    content_sha256     text,
    n_rows             bigint
);
{active}

-- 코퍼스 의존 통계: corpus_snapshot_id 로 키를 잡아 토픽 행과 분리한다.
CREATE TABLE {s}.corpus_snapshot (
    corpus_snapshot_id  text PRIMARY KEY,
    corpus_stats_version text NOT NULL,
    n_works             bigint NOT NULL,
    n_topics            bigint NOT NULL,
    n_anchor_keys       bigint NOT NULL,
    anchor_table_sha256 text NOT NULL,
    loaded_at           timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE {s}.corpus_anchor_stats (
    corpus_snapshot_id text NOT NULL REFERENCES {s}.corpus_snapshot (corpus_snapshot_id),
    anchor_key         text NOT NULL,
    work_df            bigint NOT NULL,
    idf                double precision NOT NULL,
    PRIMARY KEY (corpus_snapshot_id, anchor_key)
);

-- 토픽 특징 행 (코퍼스 비의존 열만). 내용 주소 방식: 키에 input_hash. 한 번 넣으면 바뀌지 않는다.
CREATE TABLE {s}.feature_row (
{coldefs},
    first_run_id text NOT NULL REFERENCES {s}.feature_run (run_id),
    loaded_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (topic_id, feature_version, input_hash)
);
CREATE INDEX feature_row_content_idx ON {s}.feature_row (content_id);

-- run 구성원: run 의 전체 토픽 집합을 가리키는 포인터 (변경분 사슬이 아니라 전체 목록)
CREATE TABLE {s}.feature_run_member (
    run_id          text NOT NULL REFERENCES {s}.feature_run (run_id),
    topic_id        bigint NOT NULL,
    feature_version text NOT NULL,
    input_hash      text NOT NULL,
    PRIMARY KEY (run_id, topic_id),
    FOREIGN KEY (topic_id, feature_version, input_hash)
        REFERENCES {s}.feature_row (topic_id, feature_version, input_hash)
);

-- 현재 코퍼스 포인터 (staleness 판정용)
CREATE TABLE {s}.current_corpus (
    corpus_kind        text PRIMARY KEY,
    corpus_snapshot_id text NOT NULL REFERENCES {s}.corpus_snapshot (corpus_snapshot_id),
    set_at             timestamptz NOT NULL DEFAULT now()
);

-- 불변 규칙
CREATE FUNCTION {s}.block_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% 는 넣은 뒤 바꿀 수 없다 (%)', TG_TABLE_NAME, TG_OP;
END $$;
CREATE TRIGGER feature_row_immutable BEFORE UPDATE OR DELETE ON {s}.feature_row
    FOR EACH ROW EXECUTE FUNCTION {s}.block_change();
CREATE TRIGGER corpus_anchor_stats_immutable BEFORE UPDATE OR DELETE ON {s}.corpus_anchor_stats
    FOR EACH ROW EXECUTE FUNCTION {s}.block_change();

CREATE FUNCTION {s}.guard_member() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE st text; rid text;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        RAISE EXCEPTION 'feature_run_member 는 UPDATE 할 수 없다';
    END IF;
    rid := CASE WHEN TG_OP = 'INSERT' THEN NEW.run_id ELSE OLD.run_id END;
    SELECT validation_status INTO st FROM {s}.feature_run WHERE run_id = rid;
    IF st IS DISTINCT FROM 'PENDING' THEN
        RAISE EXCEPTION 'run % 는 % 상태라 구성원을 바꿀 수 없다 (%)', rid, st, TG_OP;
    END IF;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER feature_run_member_guard BEFORE INSERT OR UPDATE OR DELETE ON {s}.feature_run_member
    FOR EACH ROW EXECUTE FUNCTION {s}.guard_member();

CREATE FUNCTION {s}.guard_run() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'feature_run 은 지울 수 없다';
    END IF;
    IF NEW.validation_status IS DISTINCT FROM OLD.validation_status THEN
        IF OLD.validation_status <> 'PENDING' OR NEW.validation_status NOT IN ('PASS', 'FAIL') THEN
            RAISE EXCEPTION '검증 상태는 PENDING → PASS/FAIL 로 한 번만 바뀐다 (% → %)',
                OLD.validation_status, NEW.validation_status;
        END IF;
    ELSIF OLD.validation_status <> 'PENDING' AND NEW.validation_report IS DISTINCT FROM OLD.validation_report THEN
        RAISE EXCEPTION '검증이 끝난 run % 의 보고서는 바꿀 수 없다', OLD.run_id;
    END IF;
    IF ROW(NEW.run_id, NEW.run_kind, NEW.feature_version, NEW.corpus_snapshot_id, NEW.manifest_sha256,
           NEW.content_sha256, NEW.n_rows)
       IS DISTINCT FROM ROW(OLD.run_id, OLD.run_kind, OLD.feature_version, OLD.corpus_snapshot_id,
           OLD.manifest_sha256, OLD.content_sha256, OLD.n_rows) THEN
        RAISE EXCEPTION 'feature_run 의 식별 열은 바꿀 수 없다';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER feature_run_guard BEFORE UPDATE OR DELETE ON {s}.feature_run
    FOR EACH ROW EXECUTE FUNCTION {s}.guard_run();

-- 활성화: 한 트랜잭션 안에서 종류별 잠금 → PASS 확인 → 포인터 교체
CREATE FUNCTION {s}.activate_run(p_kind text, p_run_id text) RETURNS text LANGUAGE plpgsql AS $$
DECLARE r {s}.feature_run%ROWTYPE; prev text;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('{s}.active_policy:' || p_kind));
    SELECT run_id INTO prev FROM {s}.active_policy WHERE policy_kind = p_kind FOR UPDATE;
    SELECT * INTO r FROM {s}.feature_run WHERE run_id = p_run_id;
    IF NOT FOUND THEN RAISE EXCEPTION 'run % 없음', p_run_id; END IF;
    IF r.run_kind <> p_kind THEN RAISE EXCEPTION 'run % 의 종류는 % 이다 (요청 %)', p_run_id, r.run_kind, p_kind; END IF;
    IF r.validation_status <> 'PASS' THEN
        RAISE EXCEPTION 'run % 의 검증 상태가 % 이다. PASS 만 활성화할 수 있다', p_run_id, r.validation_status;
    END IF;
    INSERT INTO {s}.policy_version (policy_kind, policy_version, status)
    VALUES (p_kind, r.feature_version, 'ACTIVE')
    ON CONFLICT (policy_kind, policy_version) DO UPDATE SET status = 'ACTIVE';
    INSERT INTO {s}.active_policy (policy_kind, policy_version, run_id, activated_at)
    VALUES (p_kind, r.feature_version, p_run_id, now())
    ON CONFLICT (policy_kind) DO UPDATE
        SET policy_version = EXCLUDED.policy_version, run_id = EXCLUDED.run_id, activated_at = now();
    UPDATE {s}.feature_run SET activated_at = now() WHERE run_id = p_run_id;
    RETURN prev;
END $$;

-- 함수를 거치지 않은 active_policy 직접 변경도 PASS run 만 허용
CREATE FUNCTION {s}.guard_active_run() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.run_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM {s}.feature_run
        WHERE run_id = NEW.run_id AND validation_status = 'PASS' AND run_kind = NEW.policy_kind) THEN
        RAISE EXCEPTION 'active_policy(%) 는 PASS 인 같은 종류의 run 만 가리킬 수 있다 (run %)', NEW.policy_kind, NEW.run_id;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER active_policy_pass_only BEFORE INSERT OR UPDATE ON {s}.active_policy
    FOR EACH ROW EXECUTE FUNCTION {s}.guard_active_run();

-- run 상태 + staleness (run 의 코퍼스가 현재 코퍼스와 다르면 stale)
CREATE VIEW {s}.feature_run_status AS
SELECT r.run_id, r.run_kind, r.feature_version, r.corpus_snapshot_id, r.validation_status, r.created_at,
       r.activated_at, (ap.run_id IS NOT NULL) AS is_active, cc.corpus_snapshot_id AS current_corpus_snapshot_id,
       (cc.corpus_snapshot_id IS NOT NULL AND r.corpus_snapshot_id IS DISTINCT FROM cc.corpus_snapshot_id) AS is_stale
FROM {s}.feature_run r
LEFT JOIN {s}.active_policy ap ON ap.run_id = r.run_id
LEFT JOIN {s}.current_corpus cc ON cc.corpus_kind = 'topics';

-- run 별 조립 뷰 (코퍼스 통계는 run 의 corpus_snapshot_id 로 join)
CREATE VIEW {s}.topic_features_by_run AS
SELECT m.run_id, r.corpus_snapshot_id, f.*,
       g.anchor_df, g.min_anchor_df, g.median_anchor_df, g.max_anchor_df,
       g.mean_anchor_idf, g.min_anchor_idf, NULL::boolean AS is_hub_anchor
FROM {s}.feature_run_member m
JOIN {s}.feature_run r ON r.run_id = m.run_id
JOIN {s}.feature_row f
  ON f.topic_id = m.topic_id AND f.feature_version = m.feature_version AND f.input_hash = m.input_hash
LEFT JOIN LATERAL (
    SELECT array_agg(cs.work_df ORDER BY a.ord) AS anchor_df,
           min(cs.work_df) AS min_anchor_df,
           percentile_cont(0.5) WITHIN GROUP (ORDER BY cs.work_df) AS median_anchor_df,
           max(cs.work_df) AS max_anchor_df,
           round(avg(cs.idf)::numeric, 6)::double precision AS mean_anchor_idf,
           min(cs.idf) AS min_anchor_idf
    FROM unnest(f.anchor_keys) WITH ORDINALITY AS a(k, ord)
    JOIN {s}.corpus_anchor_stats cs ON cs.corpus_snapshot_id = r.corpus_snapshot_id AND cs.anchor_key = a.k
) g ON true;

-- 소비자용: 활성화된(검증 PASS) run 만. '최신'을 읽지 않는다.
CREATE VIEW {s}.topic_features_active AS
SELECT v.* FROM {s}.topic_features_by_run v
JOIN {s}.active_policy ap ON ap.policy_kind = 'topic_features' AND ap.run_id = v.run_id;

-- 디버그 전용: 가장 최근에 만든 run (검증 상태와 무관). 서비스에서 읽지 말 것.
CREATE VIEW {s}.topic_features_latest AS
SELECT v.* FROM {s}.topic_features_by_run v
WHERE v.run_id = (SELECT run_id FROM {s}.feature_run WHERE run_kind = 'topic_features'
                  ORDER BY created_at DESC, run_id DESC LIMIT 1);

COMMENT ON VIEW {s}.topic_features_active IS '소비자용. active_policy 가 가리키는 PASS run 의 행만 읽는다';
COMMENT ON VIEW {s}.topic_features_latest IS '디버그 전용. 검증 실패 run 도 보일 수 있다';
COMMENT ON COLUMN {s}.feature_row.input_hash IS '토픽 내용·작품 형제 집합·키워드/개념/B03·장르/KDC/카테고리·서빙 연결·feature_version·코드 해시. 코퍼스 통계는 제외';
COMMENT ON COLUMN {s}.feature_row.centroid_cos IS '작품 내 토픽 중심과의 코사인. 신호일 뿐 중요도가 아니다';
COMMENT ON COLUMN {s}.feature_row.b03_held_n IS 'B03 HELD 개념 수. 보조 근거이며 의미 검증이 아니다';
"""


def main():
    cols = topic_columns()
    s = "{schema}"
    fresh = f"""-- topic_quality_v1 스키마 v2 (새로 설치용, 로컬 전용). {{schema}} 를 바꿔 쓴다.
BEGIN;
CREATE SCHEMA {s};
CREATE TABLE {s}.policy_version (
    policy_kind    text        NOT NULL,
    policy_version text        NOT NULL,
    params         jsonb       NOT NULL DEFAULT '{{{{}}}}'::jsonb,
    status         text        NOT NULL CHECK (status IN ('STAGED', 'ACTIVE', 'RETIRED')),
    created_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (policy_kind, policy_version)
);
{new_objects(s, cols, True)}
COMMIT;
"""
    (HERE / "sql/schema_v2.sql.tmpl").write_text(fresh)
    real = "topic_quality_v1"
    mig = f"""-- migrate 001: topic_quality_v1 v0 → v2 (실행 등록부, 검증·활성 분리, input_hash 키)
-- 기존 v0 테이블은 지우지 않고 *_v0 로 이름만 바꾼다. 되돌리기: rollback_001_run_registry.sql
BEGIN;
ALTER TABLE {real}.topic_features RENAME TO topic_features_v0;
ALTER TABLE {real}.topic_features_v0 RENAME CONSTRAINT topic_features_pkey TO topic_features_v0_pkey;
ALTER INDEX {real}.topic_features_content_idx RENAME TO topic_features_v0_content_idx;
ALTER TABLE {real}.load_log RENAME TO load_log_v0;
ALTER TABLE {real}.load_log_v0 RENAME CONSTRAINT load_log_pkey TO load_log_v0_pkey;
{new_objects(real, cols, False).replace("{{", "{").replace("}}", "}")}
COMMIT;
"""
    (HERE / "sql/migrate_001_run_registry.sql").write_text(mig)
    rb = f"""-- rollback 001: v2 객체를 지우고 v0 테이블 이름을 되돌린다 (topic_quality_v1 밖은 건드리지 않음)
BEGIN;
DROP VIEW IF EXISTS {real}.topic_features_latest;
DROP VIEW IF EXISTS {real}.topic_features_active;
DROP VIEW IF EXISTS {real}.topic_features_by_run;
DROP VIEW IF EXISTS {real}.feature_run_status;
DROP TRIGGER IF EXISTS active_policy_pass_only ON {real}.active_policy;
DELETE FROM {real}.active_policy WHERE run_id IS NOT NULL;
ALTER TABLE {real}.active_policy DROP COLUMN IF EXISTS run_id;
DROP TABLE IF EXISTS {real}.current_corpus;
DROP TABLE IF EXISTS {real}.feature_run_member;
DROP TABLE IF EXISTS {real}.feature_row;
DROP TABLE IF EXISTS {real}.corpus_anchor_stats;
DROP TABLE IF EXISTS {real}.corpus_snapshot;
DROP TABLE IF EXISTS {real}.feature_run;
DROP FUNCTION IF EXISTS {real}.activate_run(text, text);
DROP FUNCTION IF EXISTS {real}.guard_active_run();
DROP FUNCTION IF EXISTS {real}.guard_run();
DROP FUNCTION IF EXISTS {real}.guard_member();
DROP FUNCTION IF EXISTS {real}.block_change();
ALTER TABLE {real}.topic_features_v0 RENAME CONSTRAINT topic_features_v0_pkey TO topic_features_pkey;
ALTER TABLE {real}.topic_features_v0 RENAME TO topic_features;
ALTER INDEX {real}.topic_features_v0_content_idx RENAME TO topic_features_content_idx;
ALTER TABLE {real}.load_log_v0 RENAME CONSTRAINT load_log_v0_pkey TO load_log_pkey;
ALTER TABLE {real}.load_log_v0 RENAME TO load_log;
COMMIT;
"""
    (HERE / "sql/rollback_001_run_registry.sql").write_text(rb)
    print(len(cols), "topic columns")


if __name__ == "__main__":
    main()
