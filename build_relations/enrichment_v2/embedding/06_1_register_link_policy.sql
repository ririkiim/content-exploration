BEGIN;

INSERT INTO enrichment.concept_link_policy (
    policy_version,
    policy_stage,
    role_version,
    rules,
    selection_criteria
)
VALUES (
    'topic-concept-policy-v1-preregistered',
    'PREREGISTERED',
    'v2',

    '{
        "R0": {
            "condition": "same_topic_id_and_concept_id",
            "action": "merge_evidence"
        },
        "R1": {
            "condition": "SOURCE_KEYWORD",
            "action": "accept_if_evaluation_passes"
        },
        "R2": {
            "condition": "EXACT_OR_NORMALIZED",
            "action": "accept_if_evaluation_passes"
        },
        "R3": {
            "condition": "SEMANTIC_STRONG",
            "action": "accept_with_selected_top_k"
        },
        "R4": {
            "condition": "SEMANTIC_WEAK",
            "action": "hold_unless_evaluation_passes"
        },
        "R5": {
            "condition": "WIKIDATA_SEARCH_WITHOUT_OTHER_ELIGIBLE_METHOD",
            "action": "hold"
        },
        "R6": {
            "condition": "SEMANTIC_BELOW_THRESHOLD_ONLY",
            "action": "hold"
        }
    }'::jsonb,

    '{
        "top_k_options": [3, 5, 10],
        "top_k_selection": "largest_passing_k",
        "minimum_relaxed_precision": 0.80,
        "minimum_strict_precision": 0.50,
        "minimum_source_keyword_precision": 0.80,
        "minimum_exact_normalized_precision": 0.80,
        "minimum_weak_precision": 0.70,
        "weak_requires_overall_policy_pass": true,
        "uncertain_counts_as_pass": false,
        "population_weighted_evaluation": true,
        "evaluate_semantic_only_separately": true,
        "allow_unverified_qid_only": false,
        "automatic_concept_merge": false,
        "no_passing_policy_action": "HOLD",
        "sample_size": 100,
        "human_review_target": 20,
        "decision_precedence": [
            "R1", "R2", "R3", "R4", "R5", "R6"
        ]
    }'::jsonb
);

COMMIT;