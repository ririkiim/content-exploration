# Service architecture

[한국어](service.md) | **English**

`service/` is a FastAPI backend and a React frontend. The backend reads only the `service_api_v1` views of the integrated database and writes user data through a separate account.

## Modules

| Path | Role |
|---|---|
| `backend/` | API routers, DB connection pool, onboarding, feedback, evaluation log |
| `structured_provider.py` | Structured relation candidates (people, directors, authors, genres, original works) |
| `contextual_provider.py` | Contextual relation candidates (concepts, related concepts, topics, similar topics, eras) |
| `common/` | Exploration limits, work (WORK) mapping, book display titles |
| `personalization/` | Preference storage, interaction log, preference profile, re-ranking, strength-based selection |
| `rag/` | Path explanation, relation detail, AI recommendation |
| `frontend/` | React + TypeScript + Vite UI |

## API

| Method | Path | What |
|---|---|---|
| GET | `/api/health`, `/api/health/db` | Server and DB status |
| GET | `/api/contents/search` | Search works (`q`, `content_type`, `limit`, `offset`) |
| GET | `/api/contents/{content_id}` | Work detail |
| POST | `/api/explore` | Next exploration candidates |
| POST | `/api/relations/detail` | Evidence and rule-based text for one relation |
| POST | `/api/exploration/explain` | LLM explanation of one selected path |
| POST | `/api/ai-recommendation` | One AI-recommended work (`GET .../status` tells whether it is on) |
| GET, POST | `/api/profile/...` | Anonymous profile, onboarding preferences, favourite work search |
| GET, POST | `/api/feedback` | Like and dislike (latest value wins) |
| POST | `/api/evaluation` | User evaluation events |

With the server running, request and response schemas are at http://127.0.0.1:8000/docs.

## Exploration policy

- A path goes up to 10 hops. The on-screen graph holds up to 150 nodes and 300 edges.
- Visited nodes are never returned as new candidates. Nodes that were only shown do not count as visited.
- The structured and contextual providers each fetch up to 6 candidates and keep up to 3 after personalization and diversity rules. One provider never fills in for the other.
- Contextual relations weigh fit with the work's topics, avoid near-duplicate meanings and hold back overly broad concepts. Topics follow the LLM-judged priority (primary first).
- A movie and its source book connect directly through the original-work relation (a virtual 1-hop), keeping the evidence of both sides.

## Personalization

Preferences come from three places: explicit choices in onboarding, behaviour such as selecting and viewing during exploration, and likes and dislikes.

- Behaviour scores are +0.3 for a select and +0.1 for a view, halving every 30 days. A like is +1 and a dislike -1; they do not decay and only the latest one counts.
- A candidate's score is `base score + 0.2 × preference score`. Users with no preferences get the base score.
- Strength (`personalization_level`) is 0 to 3, default 1. Up to that many baseline candidates can be swapped for preferred ones, while keeping at least two relation directions and at most one work candidate.
- Concept and topic candidates match topic preferences. Era candidates are not personalized.

## Path explanation (RAG)

Only the one path the user actually picked is explained; no shortest path is guessed.

1. Check that every relation on the path exists in the database and collect its evidence.
2. Build a context of up to 24,000 characters from nodes, relations and evidence, optionally with a short preference summary.
3. The LLM writes one paragraph (up to 500 characters), and every evidence reference in the answer is checked against the input.
4. Only successful results are cached, for 24 hours (up to 512 entries). Identical concurrent requests share one generation.

Failures are returned as errors without automatic retries. Hover text and relation details are rule-based and use no LLM.

## AI recommendation

Offered only when the graph has fewer than 6 candidates and the maximum depth is not reached. The LLM suggests up to 3 movies or TV series; each is checked in the database by title, type and year (±1), and one that is not already in the session is returned. Results are cached for 10 minutes. The recommended work is not attached to the graph; picking it starts a new exploration from it.

When you change the prompt, also bump `PROMPT_VERSION` in `service/rag/ai_recommendation_prompt.py`.

## Frontend

- The dev server runs on 127.0.0.1:5173 and proxies `/api` to 127.0.0.1:8000.
- Pick a starting work by search, then click nodes to expand one hop at a time. Branches can be collapsed and expanded.
- Exploration state lives only in page memory and resets on reload.
- The anonymous profile is identified by an HttpOnly cookie. Set `PROFILE_SECURE_COOKIE=1` for public deployments.

## Tests

```bash
uv run python -m unittest discover -s service -p 'test_*.py' -t .
cd service/frontend && npm run build && npm run lint
```

Files named `test_*_http` or `test_integration` (for example `service/backend/test_integration.py`) are HTTP tests you run separately with `python -m` while the server is up. Adding `--live` calls the real LLM and may cost money. `service.personalization.tests.run_integration_test` can wipe test user data, so never run it against a real user database.
