# Exploration policy

- API: POST /api/explore accepts path (1–11 keys) and visited_node_keys (optional, up to 150 keys). The client must send all selected nodes in the session, including collapsed branches. The server unions the path with the supplied keys and canonicalizes entity IDs. The response echoes this normalized visited set. Omission preserves path-only behavior for legacy clients.
- At depth 10 the API validates the path and user, then returns no candidates with terminal_reason=hop_limit. At depth 9, returned candidates are terminal at depth 10.
- Provider v5 accepts keyword-only visited_node_keys. Exclusion happens in SQL before scoring and pool selection. The standalone provider is a retrieval primitive, not the API depth gate.
- 150 graph nodes and 300 graph connections are UI limits; the stateless API cannot enforce the full graph or verify that the client supplied all visits. The API bounds the submitted visited set. Existing displayed nodes may be reopened, but visited nodes must not be recommended anew. The UI must invalidate/filter stale expansion results when visits change, and deduplicate displayed nodes by key.
- Context providers must adopt the same visited exclusion before pool selection. Mixed paths remain unsupported by the current structured-only API.
- RAG maximum 3 paths is a future policy; existing explanation endpoint remains unchanged.
- No schema changes or personalization formula changes.
