# Export a PASS salience run as topic_priority.csv and deploy.sql (files only, no DB writes).

import argparse
import csv
import hashlib
import json

from paths import TOPIC_PRIORITY_DIR as H
from topic_priority import build_features as bf

ap = argparse.ArgumentParser(); ap.add_argument("--run-id", required=True); a = ap.parse_args()
import psycopg  # noqa: E402
with psycopg.connect(bf.load_dsn("DATABASE_URL")) as conn:
    conn.read_only = True
    st, pol, rep = conn.execute("SELECT validation_status, priority_policy, validation_report FROM topic_quality_v1.topic_salience_run WHERE run_id=%s", (a.run_id,)).fetchone()
    assert st == "PASS", f"run {a.run_id} 상태 {st}: PASS 만 내보냄"
    rows = conn.execute("""SELECT 'topic:' || topic_id, priority, salience FROM topic_quality_v1.topic_salience_row
                           WHERE run_id=%s AND source='LLM' ORDER BY topic_id""", (a.run_id,)).fetchall()
version = f"{pol}@{a.run_id}"
out = H / "exports" / a.run_id; out.mkdir(parents=True, exist_ok=True)
with open(out / "topic_priority.csv", "w", newline="") as f:
    w = csv.writer(f); w.writerow(["topic_key", "priority", "policy_version", "salience"])
    for k, p, sal in rows:
        w.writerow([k, p, version, sal])
sha = hashlib.sha256((out / "topic_priority.csv").read_bytes()).hexdigest()
(out / "deploy.sql").write_text(f"""-- 배포 대상 DB 에서 실행 (Rim 승인 후). 테이블 이름 교체 방식: 새 표 적재 → 검증 → 뷰 포인터 교체.
-- 롤백: 뷰를 이전 표로 되돌리거나(DROP VIEW) 하면 provider 는 임시 규칙으로 돌아간다 (to_regclass 검사).
BEGIN;
CREATE TABLE IF NOT EXISTS serving_integration_v1.topic_priority_v1 (
  topic_key text NOT NULL, priority text NOT NULL CHECK (priority IN ('primary','secondary')),
  policy_version text NOT NULL, salience text, created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (policy_version, topic_key));
CREATE INDEX IF NOT EXISTS topic_priority_v1_key ON serving_integration_v1.topic_priority_v1 (topic_key);
\\copy serving_integration_v1.topic_priority_v1 (topic_key, priority, policy_version, salience) FROM 'topic_priority.csv' WITH (FORMAT csv, HEADER true)
DO $$ BEGIN
  IF (SELECT count(*) FROM serving_integration_v1.topic_priority_v1 WHERE policy_version = '{version}') <> {len(rows)} THEN
    RAISE EXCEPTION '적재 행 수 불일치';
  END IF;
END $$;
CREATE OR REPLACE VIEW service_api_v1.topic_priority AS
  SELECT topic_key, priority, policy_version FROM serving_integration_v1.topic_priority_v1 WHERE policy_version = '{version}';
GRANT SELECT ON service_api_v1.topic_priority TO service_read;
COMMIT;
""")
man = {"run_id": a.run_id, "policy_version": version, "rows": len(rows),
       "primary": sum(1 for _, p, _s in rows if p == "primary"), "csv_sha256": sha, "run_report": rep}
(out / "manifest.json").write_text(json.dumps(man, ensure_ascii=False, indent=1))
print(json.dumps({k: v for k, v in man.items() if k != "run_report"}, ensure_ascii=False, indent=1))
