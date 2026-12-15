# content-exploration
Evidence-grounded cross-media exploration across movies, TV series, and books.

## Layout

| Folder | What |
|---|---|
| `service/` | FastAPI backend, structured and contextual providers, personalization, RAG, React frontend |
| `pipeline/` | Incremental enrichment pipeline (`pipeline.runner`), deployment packaging and apply (`pipeline.deployment`), serving add-on |
| `stages/` | Stage code the pipeline calls: topic embedding, B03/B04 topic relations, era, ranking, dictionary identity and display labels |
| `enrichment/` | Topic extraction queue and workers, book topic v2 extraction and publish, topic v3 prompts and inputs, wiki/Wikidata context, GPT OAuth client |
| `topic_priority/` | Topic features, movie/TV salience pass, topic priority export, book increment corpus |
| `ops/` | Backend/frontend deploy scripts, book v2 batch queue, production pipeline_config SQL |
| `infra/airflow/dags/` | prepare, deploy and nightly DAGs |
| `docs/` | Deployment SQL and notes |

Generated data goes to `data/` (git-ignored); `paths.py` holds the roots. Copy `.env.example` to `.env`.

## Run

All commands run from the repo root.

```
uv sync
uv run python -X utf8 -m uvicorn service.backend.main:app --port 8000
uv run python -m pipeline.runner --run-dir DIR --step run --through validate --commit
uv run python -m pipeline.deployment.runner --run-dir DIR --step build --parent-baseline DIR
uv run python -m enrichment.book_v2.run --ids-csv FILE --out DIR
```

Service tests: `uv run python -m unittest discover -s service -p 'test_*.py' -t .`
