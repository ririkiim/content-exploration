-- Create serving_integration_v1.concept_display_label (Korean labels for concepts).

CREATE TABLE IF NOT EXISTS serving_integration_v1.concept_display_label (
    node_key text COLLATE "C" PRIMARY KEY,
    original_label text NOT NULL,
    label_ko text NOT NULL,
    method text NOT NULL CHECK (method IN ('TRANSLATE','RULE')),
    policy_version text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (length(btrim(label_ko)) BETWEEN 1 AND 100)
);

CREATE OR REPLACE VIEW service_api_v1.concept_display_label
WITH (security_barrier=true) AS
SELECT node_key, original_label, label_ko
FROM serving_integration_v1.concept_display_label;

REVOKE ALL ON service_api_v1.concept_display_label FROM PUBLIC;
GRANT SELECT ON service_api_v1.concept_display_label TO service_read;
