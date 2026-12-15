# Flat serving mode

[한국어](serving-flat-mode.md) | **English**

The production database runs on a GCP e2-micro (1 GB memory). Flat serving mode is a deployment mode that keeps queries light on that server and cuts updates the service never reads. Production has run in this mode since 2026-12-14.

## 1. What it does

- The 15 service views (`service_api_v1.*`) read the JSONB-free flat tables `serving_lite_v1.node_flat` and `edge_flat`. View names, columns and results stay the same, so the app code does not change.
- The production graph tables `graph_store_v1.node` and `edge` are frozen at switch-over. The tens of thousands of rows rewritten on every deploy just for run metadata are gone.
- The local database keeps the source tables and the original views. Local is the full source and the rollback reference.

## 2. Choosing the mode

Pick it with the `serving_mode` parameter of the Airflow `content_exploration_prepare` DAG; it reaches the deployment code as `AF05_SERVING_MODE`. The default is `flat`.

| Previous → this run | What happens |
|---|---|
| graph → flat | Switch: create and fully load the flat tables, `ANALYZE`, replace the 15 views, copy the graph tables' grants |
| flat → flat | Apply only flat table changes and check the graph tables still match the switch-over state |
| flat → graph | Roll back: catch the graph tables up with local and restore the original view definitions |

The previous mode is read from whether the previous baseline has the flat tables.

## 3. Code

| File | Role |
|---|---|
| `pipeline/deployment/serving_flat.py` | Rebuild local flat tables, create remote tables, view swap and restore SQL |
| `pipeline/deployment/sql/serving_flat_build.sql` | Builds the flat tables from the local source |
| `pipeline/deployment/sql/serving_flat_views.sql` | The 15 views over the flat tables |
| `pipeline/deployment/build_delta.py` | Skips the graph table diff in flat mode and checks flat row counts against local views |
| `pipeline/deployment/build_dml.py` | Loads an empty flat table the first time with CSV `COPY` |
| `pipeline/deployment/build_deploy.py` | Per-mode view checks, switch and restore SQL, integrity checks |
| `pipeline/deployment/advance_baseline.py` | Adds or drops the flat tables in the baseline |

## 4. What differs while frozen

`service_api_v1.eligible_edge.properties` (the JSONB bundle column) shows switch-over values; relations created after the switch show NULL. The 11 keys the service uses come from plain columns of the flat tables and are always current, and nothing in the app or production objects reads this bundle column. It matches local again after a rollback.

## 5. Cautions

- The switch run loads about 960k rows for the first time. It is slow on a 1 GB server, so apply it overnight.
- Old schemas and source tables are never dropped. After a rollback the flat tables stay in production; clean them up before switching to flat again.

## 6. Production switch log (2026-12-14 KST)

- The first apply hit the 20-minute statement limit while loading 770k edge_flat rows through JSONB staging and rolled back completely. The first load now uses CSV `COPY` (770k rows in 8 s locally).
- The second apply started at 02:14 and committed at 02:57 (43 minutes, 59 MB package).
- Right after, the 15 views failed with `permission denied for table edge_flat` for about 10 minutes. Granting the flat tables the same rights as the graph tables fixed it, and the switch DDL now copies those grants automatically.
- After the switch, an `eligible_edge` lookup for one start key dropped from about 1.1 s to 23 ms.

In the local rehearsal (4 runs in a row: switch, two increments, rollback) the 15 views and 3 materialized views matched local every time, and freezing the graph tables avoided about 70k production row updates per run.
