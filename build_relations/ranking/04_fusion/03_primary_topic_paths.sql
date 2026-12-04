
-- 작품 → 토픽 멤버십

CREATE TEMP TABLE topic_membership AS

SELECT DISTINCT
    c.content_id,
    c.media,
    e.target_key AS topic_key

FROM edge e

JOIN content c
    ON c.content_key = e.source_key

WHERE e.edge_group = 'CONTENT_TOPIC'
  AND e.general_semantic_eligible
  AND e.graph_export_eligible;

CREATE UNIQUE INDEX ON topic_membership
    (content_id, topic_key);

CREATE INDEX ON topic_membership
    (topic_key, content_id);


-- B04 방향성을 보존
-- 허용된 PRIMARY / EXPANSION 관계만 사용

CREATE TEMP TABLE topic_paths AS

SELECT
    s.content_id AS seed_id,
    t.content_id,
    t.media AS content_type,

    a.topic_key AS src_topic,
    t.topic_key AS dst_topic,

    e.score AS topic_score,

    e.candidate_tier,

    sn.display_label AS src_label,
    tn.display_label AS dst_label

FROM eval_seeds s

JOIN topic_membership a
    ON a.content_id = s.content_id

JOIN edge e
    ON e.source_key = a.topic_key
    AND e.edge_group = 'TOPIC_RELATION'
    AND e.topic_candidate_eligible
    AND e.graph_export_eligible
    AND e.direction_mode = 'DIRECTED'
    AND e.candidate_tier = 'PRIMARY'

JOIN topic_membership t
    ON t.topic_key = e.target_key

JOIN work_map wm
    ON wm.content_id = t.content_id

JOIN node sn
    ON sn.node_key = a.topic_key

JOIN node tn
    ON tn.node_key = t.topic_key

WHERE s.content_id <> wm.work_id
  AND s.media = t.media
  AND e.score >= -2
  AND e.score IS NOT NULL;


-- B04 레인 초기 점수:
-- 가장 강한 토픽 경로를 대표 근거로 활용

