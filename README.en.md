# content-exploration

[한국어](README.md) | **English**

Evidence-grounded exploration across movies, TV series and books.

Start from one work and follow structured relations (people, directors, authors, genres, original works) and contextual relations (concepts, topics, similar topics, eras) to discover other works. For a path the user picks, an LLM explains the connection from the actual evidence.

## Features

- **Graph exploration** `/api/explore`: queries the structured and contextual providers together, then applies personalization and diversity policies and returns one response.
- **Topic priority**: shows each work's core topics (judged by an LLM as primary) first.
- **Personalization**: uses onboarding preferences and exploration behaviour, with strength levels 0 to 3.
- **Path explanation (RAG)**: collects the relations and evidence of a selected path and explains it with an LLM; references are validated and results cached.
- **AI recommendation**: an optional feature that shows LLM-suggested works, independent of graph edges.

## Layout

| Folder | What |
|---|---|
| `service/` | FastAPI backend, structured and contextual providers, personalization, RAG, React frontend |
| `pipeline/` | Incremental enrichment pipeline (`pipeline.runner`), deployment packaging and apply (`pipeline.deployment`), serving add-on |
| `stages/` | Stage code the pipeline calls: topic embedding, B03 topic-concept links, B04 topic-topic relations, eras, ranking, concept dictionary identity, Korean labels |
| `enrichment/` | Topic extraction queue and workers, book topic v2 extraction and publish, topic v3 prompts and inputs, wiki/Wikidata context, GPT OAuth client |
| `topic_priority/` | Topic features, movie/TV salience LLM pass, topic priority export, book increment corpus |
| `ops/` | Backend/frontend deploy scripts, book v2 batch queue, production config SQL |
| `infra/airflow/dags/` | prepare, deploy and nightly DAGs |
| `docs/` | Deployment SQL and notes |

Every file starts with a one or two line English comment saying what it does.

## Docs

| Doc | What |
|---|---|
| [Service architecture](docs/service.en.md) | API, exploration policy, personalization, path explanation, AI recommendation, frontend |
| [Topic extraction worker](docs/extraction-worker.en.md) | Running preparation and topic extraction against the shared DB |
| [Shared DB on GCP](docs/gcp-postgresql.en.md) | SSH tunnel, pgAdmin, permissions |
| [Flat serving mode](docs/serving-flat-mode.en.md) | Deployment mode for the 1 GB production DB, and the switch log |
| [Old path map](docs/migration.en.md) | Where each old folder moved |

## Data flow

1. **Extraction**: build inputs from work metadata and wiki context, and let an LLM extract topics and historical settings. Books use `enrichment/book_v2`; movies and TV use `enrichment/extraction`.
2. **Incremental pipeline**: import new extraction results and run embedding, B03, B04, era, graph, ranking and validation in order. Finished stages are reused.
3. **Topic priority**: combine movie/TV salience and book v2 results into one priority table.
4. **Deployment**: diff against production, build a guarded SQL package of the changes, and apply it in one transaction after approval.

The nightly DAG runs steps 1 to 4 stage by stage; the two steps that write to production wait for an approval file.

## Run

Run everything from the repo root. Requires Python 3.14 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync                 # add --group ml for local embedding work
cp .env.example .env    # fill in the values
docker compose up -d    # local PostgreSQL (5433) and pgAdmin
```

Backend and frontend:

```bash
uv run python -X utf8 -m uvicorn service.backend.main:app --port 8000
cd service/frontend && npm install && npm run dev
```

Pipeline:

```bash
uv run python -m pipeline.runner --run-dir RUN_DIR --step run --through validate --commit
uv run python -m pipeline.deployment.runner --run-dir RUN_DIR --step build --parent-baseline BASELINE_DIR
```

Book topic v2 extraction:

```bash
uv run python -m enrichment.book_v2.run --ids-csv IDS.csv --out OUT_DIR
```

Tests:

```bash
uv run python -m unittest discover -s service -p 'test_*.py' -t .
```

## Environment variables

| Variable | Purpose |
|---|---|
| `INTEGRATED_DATABASE_NAME` | Integrated database the service connects to (checked on connect) |
| `SERVICE_READ_DSN`, `SERVICE_WRITE_DSN` | Read account for exploration, write account for user data |
| `DATABASE_URL`, `ENRICHMENT_DB_DSN` | Local database for data building and the pipeline |
| `RAG_LLM_ENABLED`, `SOMSOM_BASE_URL`, `SOMSOM_API_KEY`, `SOMSOM_LLM_MODEL` | Path explanation LLM |
| `AI_RECOMMENDATION_ENABLED` | Turns on AI recommendation |
| `AF05_SERVING_MODE` | Deployment serving mode (`flat` recommended) |

Generated data and logs go under `data/` and are not committed.
