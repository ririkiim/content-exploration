
CREATE TABLE serving_integration_v1.contextual_relevance_v1 (
    content_key text COLLATE "C" NOT NULL,
    concept_key text COLLATE "C" NOT NULL,
    relevance double precision NOT NULL CHECK (relevance BETWEEN -2 AND 2),
    PRIMARY KEY (content_key, concept_key)
);

CREATE TABLE serving_integration_v1.contextual_overlap_v1 (
    left_key text COLLATE "C" NOT NULL,
    right_key text COLLATE "C" NOT NULL,
    similarity double precision NOT NULL CHECK (similarity BETWEEN 0 AND 1.001),
    CHECK (left_key < right_key),
    PRIMARY KEY (left_key, right_key)
);

CREATE VIEW service_api_v1.contextual_relevance
WITH (security_barrier=true) AS
SELECT * FROM serving_integration_v1.contextual_relevance_v1;

CREATE VIEW service_api_v1.contextual_overlap
WITH (security_barrier=true) AS
SELECT * FROM serving_integration_v1.contextual_overlap_v1;

REVOKE ALL ON service_api_v1.contextual_relevance,
    service_api_v1.contextual_overlap FROM PUBLIC;

GRANT SELECT ON service_api_v1.contextual_relevance,
    service_api_v1.contextual_overlap TO service_read;
