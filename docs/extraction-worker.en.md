# Topic extraction worker guide

[한국어](extraction-worker.md) | **English**

How to run content preparation and LLM topic extraction on your own PC and store the results in the shared PostgreSQL on GCP. The code is in `enrichment/extraction/`; run every command from the repo root.

## 1. Before you start

- Prepare Python with `uv sync`.
- Open the SSH tunnel as in the [shared GCP database guide](gcp-postgresql.en.md) (local port 15434).
- Have your own PostgreSQL account and LLM access (ChatGPT OAuth or the SOMSOM API).

## 2. Environment variables

macOS (bash, zsh):

```bash
read -r -p "DB name: " DB_NAME
read -r -p "DB user: " DB_USER
read -r -s -p "DB password: " PGPASSWORD; echo
export PGPASSWORD
export ENRICHMENT_DB_DSN="host=127.0.0.1 port=15434 dbname=$DB_NAME user=$DB_USER connect_timeout=10 options='-c statement_timeout=90000 -c lock_timeout=5000'"
export ENRICHMENT_PROFILE=oauth
```

Windows (PowerShell):

```powershell
$DbName = Read-Host "DB name"
$DbUser = Read-Host "DB user"
$env:ENRICHMENT_DB_DSN = "host=127.0.0.1 port=15434 dbname=$DbName user=$DbUser connect_timeout=10 options='-c statement_timeout=90000 -c lock_timeout=5000'"
$env:PGPASSWORD = ([System.Net.NetworkCredential]::new("", (Read-Host "DB password" -AsSecureString))).Password
$env:ENRICHMENT_PROFILE = "somsom6"
```

Check the connection:

```bash
uv run python -c "import os, psycopg; c=psycopg.connect(os.environ['ENRICHMENT_DB_DSN']); print(c.execute('SELECT current_database(), current_user').fetchone())"
```

## 3. Profiles and config ids

| Profile | Auth | Model |
|---|---|---|
| `oauth` | ChatGPT OAuth | gpt-6-sol |
| `somsom6` | SOMSOM API | gpt-6-sol |

Every queued job is tied to a config id (`config_id`), and a worker only takes jobs whose config hash matches its profile. Always pass `--config-id` when you run a worker.

The `oauth` config hash covers the source of `oauth_runner.py` and `enrichment/llm/oauth_transport.py`. When those files change the hash changes too, so register a new config before running the worker and use its id.

```bash
uv run python -m enrichment.extraction.register_oauth_config        # check only
uv run python -m enrichment.extraction.register_oauth_config --run  # register, prints config_id
```

## 4. Enqueue and prepare books

Without `--run` a command only lists targets and leaves the queue alone.

```bash
uv run python -m enrichment.extraction.enqueue_books --stage preparation --target book --config-id ID --limit 100
uv run python -m enrichment.extraction.enqueue_books --stage preparation --target book --config-id ID --limit 100 --run
uv run python -m enrichment.extraction.prepare_worker --target book --config-id ID --limit 100 --run
```

Preparation makes no LLM calls but may query wikis. When it succeeds, the input is stored in the shared database and an extraction job is queued automatically.

Books that are already prepared can go straight to the extraction queue:

```bash
uv run python -m enrichment.extraction.enqueue_books --stage extraction --target book --config-id ID --limit 100 --run
```

Movies and TV series are queued with `enrichment.extraction.enqueue_contents`.

## 5. Run extraction

Always test with 1 job first, then move up to batches of 100. `--limit` counts attempts, not successes.

```bash
uv run python -u -m enrichment.extraction.extraction_worker --target book --config-id ID --limit 1 --run
uv run python -u -m enrichment.extraction.extraction_worker --target book --config-id ID --limit 100 --run
```

`--target` is one of `movie`, `tv`, `book`, `book-fiction`, `book-nonfiction` and so on. `all` is not allowed for writes (`--run`). `--watch` keeps waiting for new jobs.

Requeue failed jobs with `enrichment.extraction.requeue_failed`.

## 6. Progress

```sql
SELECT config_id, status, COUNT(*) FROM enrichment.extraction_job GROUP BY 1, 2 ORDER BY 1, 2;
SELECT status, priority_group, COUNT(*) FROM enrichment.preparation_job GROUP BY 1, 2 ORDER BY 1, 2;
SELECT job_id, config_id, worker_id, attempt_count, lease_until FROM enrichment.extraction_job WHERE status = 'RUNNING';
```

## 7. Concurrency and recovery

- Many workers can run at once; `FOR UPDATE SKIP LOCKED` stops two of them taking the same job.
- Job ownership uses a lease. After a dropped connection, check the `RUNNING` rows and `lease_until` first.
- Do not change the status of a job that is running normally by hand.

## 8. Clean up and security

```bash
unset PGPASSWORD ENRICHMENT_DB_DSN ENRICHMENT_PROFILE
```

```powershell
Remove-Item Env:PGPASSWORD,Env:ENRICHMENT_DB_DSN,Env:ENRICHMENT_PROFILE -ErrorAction SilentlyContinue
```

Close the SSH tunnel when the worker is done. Never commit passwords or API credentials.

## 9. Getting results into the service

Extraction results stay in the shared database and do not reach the service graph on their own. Pull them into the local database, then run the incremental pipeline (`pipeline.runner`) and deployment (`pipeline.deployment.runner`) to ship them. Never overwrite the shared database with a local backup.
