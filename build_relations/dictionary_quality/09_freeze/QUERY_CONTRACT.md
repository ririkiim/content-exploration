# Graph query contract

| Purpose | Required eligibility |
|---|---|
| General recommendation | general_semantic_eligible |
| Concept expansion | semantic_expansion_eligible |
| Topic candidate retrieval | topic_candidate_eligible |
| Explicit exploration | explicit_exploration_eligible |
| Next-hop expansion | next_hop_eligible |
| Filtering | filter_eligible |
| Graph export | graph_export_eligible |

Do not use traversal_eligible alone for candidate retrieval.
Graph export does not imply general recommendation eligibility.

Preserve entity relations and their existing policies.
Validate ALIAS_NODE_REMAINING = 0 after incremental ingestion.

Recalculate media-specific DF and IDF after new book integration.
