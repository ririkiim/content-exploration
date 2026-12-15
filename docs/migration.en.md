# Where the code came from

[한국어](migration.md) | **English**

On 2026-12-15 only the code in actual use was picked and arranged into this layout: what the service, the incremental pipeline, deployment and the nightly DAG run. The old `kim` branch history and experiments are kept as the tag `archive/kim-20261215`.

Run everything from the repo root with `python -m ...`. Generated data goes under `data/` (git-ignored); the root paths are in `paths.py`.

| Folder now | What | Old location |
|---|---|---|
| `service/` | Backend, providers, personalization, RAG, frontend | `um` branch `service/` (deployed version). `structured_relations/migration/07_1_structured_candidates.py` → `service/structured_provider.py` |
| `pipeline/` | Incremental pipeline, deployment, serving add-on | `build_relations/enrichment_v2/pipeline/` |
| `stages/` | Stage code the pipeline calls | Numbered scripts under `build_relations/`, `era_enrichment/`, `term_dictionary/` |
| `enrichment/extraction/` | Topic v3.2 extraction queue and workers | `build_relations/enrichment_v2/production/` (newest of kim and um per file) |
| `enrichment/book_v2/` | Book topic v2 extraction and publish | `build_relations/enrichment_book_v2/` |
| `enrichment/topic_v3/`, `context/`, `llm/` | Topic v3 prompts and inputs, wiki context, GPT OAuth client | `build_relations/{exploration,preprocessing,wikidata,wikipedia}/`, `.../production/oauth_transport.py` |
| `topic_priority/` | Topic features, movie/TV salience, priority export, book increment input | `content-exploration-exp/topic_quality_v1/` (outside the repo) |
| `ops/` | Deploy scripts, book v2 batch queue, production config SQL | `um` `deploy_*.ps1` → `ops/deploy/`; `content-exploration-exp/book_topic_v2/` |
| `infra/airflow/dags/` | prepare, deploy and nightly DAGs | Same place |

## Switching over

Move data once:

- `build_relations/enrichment_v2/embedding/incremental/results/` → `data/enrichment/enrichment_v2/b03_incremental/results/`
- Topic priority runs, batches, exports and caches → `data/topic_priority/`
- Book v2 runs → `data/enrichment/book_v2/runs/` (or pass `book_runs` to the nightly DAG)

Some hashes changed because the source moved:

- The extraction worker's OAuth config hash: register a new config with `python -m enrichment.extraction.register_oauth_config --run` before running the worker.
- Era `policy_hash` and `CODE_SHA256` of `topic_priority/build_features`: the next run records the new version.

## Left out

One-off builds that are finished stay on `um`: `build_catalogue/kmdb_recollect`, `structured_relations/extraction`, `structured_relations/migration` (except 07_1), `legacy_poc`.
