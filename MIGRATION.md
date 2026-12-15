# Where this layout came from (2026-12-15)

Everything except `service/` comes from the `kim` branch (history kept there, last commit eebd9bb). Only code that the service, the incremental pipeline, deployment and the nightly DAG actually use.
Run everything from the repo root with `python -m ...`. Generated data lives in `data/` (git-ignored); `paths.py` holds the roots.

| Folder | What | Came from |
|---|---|---|
| `service/` | FastAPI backend, providers, personalization, RAG, frontend | `um` branch (deployed version, incl. teammate changes) `service/`; `structured_relations/migration/07_1_structured_candidates.py` → `service/structured_provider.py` |
| `pipeline/` | Incremental pipeline, deployment, serving add-on | `build_relations/enrichment_v2/pipeline/` |
| `stages/` | Stage code the pipeline calls (topic embedding, B03/B04 helpers, era, ranking, dictionary identity, display labels) | numbered scripts under `build_relations/`, `era_enrichment/`, `term_dictionary/` |
| `enrichment/extraction/` | Topic v3.2 extraction queue and workers (enqueue, prepare, extract, requeue) | `build_relations/enrichment_v2/production/`, newest file of kim and um each (um: Windows OAuth, worker fixes; kim: bulk enqueue, requeue_failed, queue indexes) |
| `enrichment/book_v2/` | Book topic v2 extraction and publish | `build_relations/enrichment_book_v2/` |
| `enrichment/topic_v3/`, `enrichment/context/`, `enrichment/llm/` | Topic v3 prompts and inputs, wiki/wikidata context, GPT OAuth client | `build_relations/{exploration,preprocessing,wikidata,wikipedia}/`, `build_relations/enrichment_v2/production/oauth_transport.py` |
| `topic_priority/` | Topic features, movie/TV salience, priority export, book increment input | `content-exploration-exp/topic_quality_v1/` (outside the repo) |
| `ops/` | Deploy scripts, book v2 batch queue, GPT probe, wiki prefetch, prod pipeline_config SQL | `um` `deploy_*.ps1` → `ops/deploy/`; `content-exploration-exp/book_topic_v2/` |
| `infra/airflow/dags/` | prepare, deploy, nightly DAGs | same |

Main entry points:

```
python -m pipeline.runner --run-dir DIR --step run --through validate --commit
python -m pipeline.deployment.runner --run-dir DIR --step build --parent-baseline DIR
python -m enrichment.book_v2.run --ids-csv F --out DIR
uv run python -X utf8 -m uvicorn service.backend.main:app --port 8000
```

Before switching over, move data once:
- `build_relations/enrichment_v2/embedding/incremental/results/` → `data/enrichment/enrichment_v2/b03_incremental/results/`
- topic priority runs, batches, exports and caches → `data/topic_priority/`
- book v2 runs → `data/enrichment/book_v2/runs/` (or pass `book_runs` to the nightly DAG)

Register a new OAuth config (`python -m enrichment.extraction.register_oauth_config`) before running the extraction worker: its config hash covers oauth_runner/oauth_transport source.

Left on `um` (one-off builds, not run any more): `build_catalogue/kmdb_recollect`, `structured_relations/extraction` and `structured_relations/migration` (except 07_1 → `service/structured_provider.py`), `legacy_poc`.

Hashes that change because the source text changed: era `policy_hash` (era_rules, build_era_dictionary, era_worker) and `topic_priority/build_features` `CODE_SHA256`.
