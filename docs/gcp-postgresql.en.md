# Shared PostgreSQL on GCP

[한국어](gcp-postgresql.md) | **English**

Each team member runs preparation and topic extraction on their own PC and the results are collected in a shared PostgreSQL on GCP. Heavy work such as embeddings, the concept dictionary and graph rebuilds runs on the local database.

## 1. Environment

| Item | Value |
|---|---|
| Server | GCP Compute Engine, Docker |
| Database | PostgreSQL 18 + pgvector |
| Server DB port | 5434 (not exposed to the internet) |
| Local tunnel port | 15434 |
| Access | SSH tunnel, SCRAM-SHA-256 auth |

The project id, instance name, database name, accounts and passwords are shared inside the team separately.

## 2. SSH tunnel

macOS:

```bash
read -r -p "GCP project id: " PROJECT
read -r -p "Instance name: " INSTANCE
read -r -p "Zone: " ZONE
gcloud compute ssh "$INSTANCE" --project="$PROJECT" --zone="$ZONE" -- -N \
  -L 127.0.0.1:15434:127.0.0.1:5434 \
  -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3
```

Windows (PowerShell):

```powershell
$Project = Read-Host "GCP project id"
$Instance = Read-Host "Instance name"
$Zone = Read-Host "Zone"
gcloud compute ssh $Instance --project=$Project --zone=$Zone -- -N -L 127.0.0.1:15434:127.0.0.1:5434
Test-NetConnection 127.0.0.1 -Port 15434   # check the port from another window
```

Keep the tunnel window open while you work. An open port does not mean the database login works, so check the real connection separately.

## 3. pgAdmin

Add it under Servers → Register → Server as below. Turn off pgAdmin's own SSH Tunnel option, since the tunnel is already open.

| Field | Value |
|---|---|
| Host | 127.0.0.1 (`host.docker.internal` for pgAdmin in Docker) |
| Port | 15434 |
| Maintenance database | shared separately |
| Username, Password | your own account |

Check with `SELECT current_database(), current_user, version();` after connecting.

## 4. Permissions

- Everyone uses their own login. The admin account is never shared.
- Personal accounts can only extract topics and enqueue jobs; they cannot change source content directly.
- The movie and book split is set through worker options.

Run the permission SQL only when building a new database, in order, as admin (`psql -v ON_ERROR_STOP=1`). The production database already has it.

1. [sql/01_content_lock.sql](sql/01_content_lock.sql): row lock function for source content
2. [sql/02_enrichment_permissions.sql](sql/02_enrichment_permissions.sql): extraction and enqueue permissions

Give new personal accounts the `service_read`, `enrichment_worker` and `enrichment_enqueue` roles.

## 5. Security

Never commit passwords, API keys, OAuth tokens or SSH private keys. After changing connection settings, check the database and user names before running a worker.

Next: [topic extraction worker guide](extraction-worker.en.md)
