# RAG service — selected exploration path
Official endpoint: POST /api/exploration/explain. One ordered path, 1–10 hops, exact physical edge references. Structured provider only; context integration pending. Hover and POST /api/relations/detail remain rule-based and do not call LLM. Virtual original-work hops retain both bridge references.

## Modules
- retrieval.py / path_retrieval.py: batch read-only retrieval and exact edge validation.
- path_context_builder.py / personalization_context.py: bounded context and compressed preferences.
- path_generator.py: v4 prompt and strict answer validation.
- llm_client.py / text_utils.py / config.py: shared transport, serialization and settings.
- path_service.py / cache.py: generation, single-flight and success-only TTL/LRU cache.
- rule_based.py / short_description.py / relation_detail.py: local relation descriptions.

No automatic retry, whole-path fallback, or DB writes. Failures return explicit HTTP errors. See PATH_SERVICE.md, PATH_RETRIEVAL.md, PATH_GENERATOR.md and SINGLE_PATH_POLICY.md for contracts and limits. The legacy candidate explanation endpoint and its evaluation scripts have been removed. Existing clients of that endpoint must migrate. Local user keys are not authenticated; do not expose publicly without authentication and rate limiting.

## Tests
Run from project root: `python -X utf8 -m unittest discover -s service/rag/tests -p "test_*.py" -v`. DB and HTTP smoke tests remain separate. Live LLM tests require explicit --live. See PATH_SERVICE.md for commands.
