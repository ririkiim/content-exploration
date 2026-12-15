# R09 integration (um)
Baseline: cb2d828. Source: kim R09 handoff 2026-12-06. The four module READMEs dated 2026-12-01 are historical where they conflict with the handoff.

- Integrated provider and service_api_v1 views; no DB rebuild or grants.
- Anonymous profile uses reader for options, writer for user data. Explicit preferences are replaced logically by zero-weight deactivation and upsert; zero-weight rows excluded from preference retrieval. Implicit rows unchanged.
- Concept labels also match topic preferences; era has no feature personalization. Existing ranking thresholds unchanged.
- Frontend supports contextual nodes and string edge refs; preserves layout and actual path references. Existing UI-07/08/09 features not yet implemented are not claimed complete.
- Configure INTEGRATED_DATABASE_NAME=content_exploration_r09, SERVICE_READ_DSN, SERVICE_WRITE_DSN, SOMSOM_BASE_URL, SOMSOM_API_KEY, SOMSOM_LLM_MODEL=gpt-6-luna. Never commit .env. Restart backend after configuration.
- Local PostgreSQL permissions and full browser build must be verified before committing or pushing. No live LLM request was made in offline tests.
