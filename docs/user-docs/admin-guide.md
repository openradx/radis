# Admin Guide

The Admin Guide is intended for system administrators and technical staff responsible for configuring and maintaining RADIS (Radiology Report Archive and Discovery System).

## Installation

On the server RADIS lives in a production folder that holds the checkout and the `.env` file. The name is up to you; `radis_prod` below is only an example, use whatever you called your production folder wherever this guide says "production folder":

```terminal
git clone https://github.com/openradx/radis.git radis_prod
cd radis_prod  # or whatever you named your production folder
uv sync
cp ./example.env ./.env  # set ENVIRONMENT=production and adjust the variables (see below)
uv run cli compose-pull  # pulls the Docker image (RADIS_IMAGE, default ghcr.io/openradx/radis:latest)
uv run cli compose-up  # starts the containers in the background
```

With `ENVIRONMENT=production` in `.env`, `compose-up` does not build anything; the containers run the pre-built image named by `RADIS_IMAGE`.

### Environment Variables

All settings are read from `.env`; the comments in `example.env` describe every variable. For production at least set:

- `ENVIRONMENT=production`
- Secrets: `DJANGO_SECRET_KEY`, `POSTGRES_PASSWORD`, `TOKEN_AUTHENTICATION_SALT`, `SUPERUSER_PASSWORD`, `SUPERUSER_AUTH_TOKEN` (generate with `uv run cli generate-django-secret-key`, `generate-secure-password`, `generate-auth-token`)
- Hosts: `DJANGO_ALLOWED_HOSTS` (must include `localhost`, as the health check uses it), `DJANGO_CSRF_TRUSTED_ORIGINS`, `SITE_DOMAIN`, `SITE_NAME`
- LLM: `LLM_BASE_URL`, `LLM_DEFAULT_MODEL` (both required, RADIS refuses to start without them; see [LLM and Embeddings Configuration](#llm-and-embeddings-configuration)). The `host.docker.internal` default from `example.env` is a development convenience that is not injected into the production stack, so point `LLM_BASE_URL` at an endpoint the stack's nodes can reach. `EMBEDDINGS_MODEL` is optional; leave it empty for full-text search only
- SSL: `SSL_SERVER_CERT_FILE`, `SSL_SERVER_KEY_FILE`, `SSL_SERVER_CHAIN_FILE` (`uv run cli generate-certificate-chain` builds the chain from your CA-signed certificate)
- Email: `DJANGO_EMAIL_URL`, `DJANGO_SERVER_EMAIL`, `DJANGO_ADMIN_EMAIL`, `DJANGO_ADMIN_FULL_NAME`, `SUPPORT_EMAIL`
- Folders: `BACKUP_DIR` (see [Backups](../backups.md))

Optional tuning: `RADIS_IMAGE` and `STACK_NAME` (a second stack such as staging on the same host), `BACKUP_CRON` and `BACKUP_ENABLED`, `TIME_ZONE`, `PACS_LINK_EXTRA_SCHEMES` (see [PACS Links](#pacs-links)), the `EMBEDDINGS_*` and `SEARCH_*` groups (see [Embeddings and search](#embeddings-and-search)), the `DECISION_MODEL*` and `LABELING_*` groups (see [Auto-Labeling](#auto-labeling)), `ANALYSIS_STALLED_WORKER_GRACE_SECONDS` and `ANALYSIS_SWEEP_CRON` (see [Background Workers](#background-workers-and-crash-recovery)), `OTEL_EXPORTER_OTLP_ENDPOINT`, and `HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY` behind a proxy.

!!! warning "No quotes or variables in .env"
    Values must not be wrapped in quotes; they are passed to the containers as part of the value, and `compose-up` refuses to run when it finds any. Variables like `${HOME}` are not replaced, so write out the paths. Comments must be on their own line: in `POSTGRES_PASSWORD=secret # comment` the comment becomes part of the password for some of the containers, and the database rejects it.

### Email

RADIS sends mail for finished jobs, account registrations awaiting approval, subscription notifications, and critical server errors:

- `DJANGO_EMAIL_URL`: SMTP server as a URL, e.g. `smtp://user:password@mail.example.com:587?tls=True`. Only used in production; in development mails are printed to the `web` log instead
- `DJANGO_SERVER_EMAIL`: Sender address of all mail
- `DJANGO_ADMIN_EMAIL`, `DJANGO_ADMIN_FULL_NAME`: Receive critical error reports and the "account awaiting approval" mails
- `SUPPORT_EMAIL`: Shown to users as the address to contact for help

Subjects are prefixed with `[RADIS]`. To check the settings, run the `send_test_mail` management command (optionally with a recipient address; it defaults to `DJANGO_ADMIN_EMAIL`).

### Running Management Commands

Some sections below ask you to run a management command (`embed_pending`, `labels_status`, `sweep_stale_tasks`, `send_test_mail`). They run inside the `web` container. In production:

```terminal
docker exec -it radis_prod-web-1 ./manage.py labels_status
```

`radis_prod` is the stack name (`STACK_NAME`, default `radis_prod`). In development use `radis_dev-web-1`.

## Updating RADIS

Follow these steps to safely update your RADIS installation:

1. **Verify no active jobs**
2. **Enable maintenance mode**: In Django Admin, navigate to **Common** → **Project settings**, check "Maintenance" and save
3. **Navigate to the production folder** (e.g. `radis_prod`, or whatever you named it)
4. **Backup database**: Run `uv run cli db-backup` to create a database backup (see [Backups](../backups.md))
5. **Stop the containers**: Run `uv run cli compose-down` to remove all Docker containers
6. **Pull latest changes**: Run `git pull origin main` to fetch the latest code updates
7. **Update environment**: Compare `example.env` with your `.env` file and add any new environment variables or update changed values. Pay particular attention to the `LLM_*`, `EMBEDDINGS_*`, `SEARCH_*`, `DECISION_MODEL*`, `LABELING_*`, and `ANALYSIS_*` groups, which are explained below. Keep `STACK_NAME` unchanged, otherwise a second stack is deployed next to the old one. If labeling still uses the LLM, also follow [Switching from LLM labeling](#switching-from-llm-labeling) now: the containers only read `.env` when they are started
8. **Pull Docker images**: Run `uv run cli compose-pull` to download the latest Docker images
9. **Start the containers**: Run `uv run cli compose-up` to start all services with the updated image. It returns when the migrations are done and the web service is healthy
10. **Disable maintenance mode**: Uncheck "Maintenance" in **Project settings** and save

!!! danger "Do not remove the volumes"
    `uv run cli compose-down -- -v` deletes the volumes including the database. In production you must type the name of the stack to confirm it.

Depending on what changed, one of these follow-up steps may be needed after the stack is up:

- If the PACS buttons of reports are disabled and their links use a custom URL scheme, allow it (see [PACS Links](#pacs-links))
- If you enabled or changed the embedding model, backfill the vectors of existing reports (see [Embeddings and search](#embeddings-and-search))
- If you added or changed labels, run a labeling backfill (see [Auto-Labeling](#auto-labeling))

Tasks that were interrupted by the restart are repaired automatically (see [Background Workers](#background-workers-and-crash-recovery)).

## Migrating from Docker Swarm

Earlier versions ran as a Docker Swarm stack. They now run with Docker Compose, which needs Docker Engine 25 and Docker Compose 2.30 or later. The volumes, and with them the database, are kept as long as `STACK_NAME` stays the same. Follow the update steps above with these differences:

1. **Check the new image** before you stop anything: `docker pull ghcr.io/openradx/radis:latest`, then `docker image inspect -f '{{ index .Config.Labels "org.opencontainers.image.version" }}' ghcr.io/openradx/radis:latest` must show a version newer than 0.9.0 (use your own image if you set `RADIS_IMAGE`). Older images don't work behind the new proxy, and the site would stay down.
2. **Remove the Swarm stack** in step 5 with `docker stack rm radis_prod` (or `uv run cli stack-rm` before pulling the changes). If you set your own `STACK_NAME`, e.g. for a staging stack, use it instead of `radis_prod`, otherwise you stop the wrong stack. Wait until `docker ps` lists none of its containers anymore. Two PostgreSQL servers on the same volume would corrupt the database, so `compose-up` refuses to run while the Swarm stack is up.
3. **Renew `docker-compose.override.yml`** from `docker-compose.override.yml.example` if you use the observability overlay. If `docker network inspect openradx-observability` shows an overlay network, it must be attachable (`"Attachable": true`), otherwise recreate it.
4. **Clean up `.env`**: `WAIT_POSTGRES_TIMEOUT` and `WAIT_INIT_TIMEOUT` are no longer used.
5. **Check the proxy**: Unlike Swarm, Compose passes the proxies in `~/.docker/config.json` to the containers. Requests to the LLM, including report texts, then go through this proxy unless the host is excluded. If you don't want that, set the proxy variables in `.env` as described in `example.env`.
6. **Adjust your own scripts** that address containers by name: `radis_prod_web.1.<id>` is now `radis_prod-web-1`.

!!! note "Already pulled the changes?"
    The running Swarm stack is not affected by the new files, so there is no need to go back. But the updated CLI no longer finds its containers: `db-backup` stops with "Web container is not running", `compose-down` does not stop the stack, and `stack-rm` no longer exists. Create the backup directly in the old web container, then continue with `docker stack rm radis_prod` as described above:

    ```bash
    docker exec --env DJANGO_SETTINGS_MODULE=radis.settings.production $(docker ps -q --filter label=com.docker.swarm.service.name=radis_prod_web | head -n1) ./manage.py dbbackup --clean -v 2
    ```

    If you set your own `STACK_NAME`, use it instead of `radis_prod`.

On the first start Compose warns that the volumes were "not created by Docker Compose"; this is expected. Swarm mode can stay on, it doesn't affect Compose. Only turn it off with `docker swarm leave --force` when no other Swarm stack runs on the server and no overlay network is needed anymore. If `docker network inspect -f '{{ .Driver }}' openradx-observability` shows `overlay`, the observability network still needs Swarm mode.

## LLM and Embeddings Configuration

All AI features (chats, extractions, subscriptions, query generation) send their requests to a single OpenAI-compatible endpoint; labeling has [its own](#decision-model). RADIS ships no inference server; you point it at one you operate (e.g. Ollama, vLLM, SGLang, an LLM gateway) or at a hosted API. The endpoint must be reachable from inside the containers on every node of the stack; `host.docker.internal` only works in development.

### LLM Settings

Set these in `.env`:

- `LLM_BASE_URL` (required): Base URL of the endpoint, e.g. `http://llm.internal:11434/v1`
- `LLM_API_KEY`: API key for the endpoint. It must be non-empty; a provider that ignores it accepts any placeholder
- `LLM_DEFAULT_MODEL` (required): The model every feature uses unless overridden
- `LLM_CHATS_MODEL`, `LLM_QUERY_GENERATION_MODEL`, `LLM_EXTRACTIONS_MODEL`, `LLM_SUBSCRIPTIONS_MODEL`: Per-feature overrides. Leave blank to use the default model. Useful to spend a stronger model where it matters (e.g. extractions) and a fast one for chat

Every model setting takes the form `model[?param=value&...]`. The parameters are merged into each request body, so both standard fields and provider extensions work:

```text
LLM_DEFAULT_MODEL=qwen3:8b?temperature=0&chat_template_kwargs.enable_thinking=false
```

Values are read as JSON where possible (`temperature=0` sends a number, `reasoning_effort=none` sends the string `"none"`), and a dotted key becomes a nested object. Drop parameters the provider does not know if it rejects requests with a 400 error.

Request timeout, rate-limit handling, and transient retries have sensible defaults (`LLM_REQUEST_TIMEOUT_SECONDS`, `LLM_RATE_LIMIT_*`, `LLM_TRANSIENT_RETRY_*`); override them only if needed.

### Embeddings and search

By default RADIS runs full-text search only. Setting `EMBEDDINGS_MODEL` adds a Semantic mode to the search page (the reports nearest to a description, in similarity order); full-text stays the default and nothing is fused:

- `EMBEDDINGS_MODEL`: The embedding model, in the same `model[?param=value]` form. Leave empty for full-text search only
- `EMBEDDINGS_BASE_URL`, `EMBEDDINGS_API_KEY`: Default to `LLM_BASE_URL` and `LLM_API_KEY`. Set them only when embeddings are served from a different endpoint, which is the normal case for vLLM and SGLang since they serve one model per process
- `EMBEDDINGS_DIM`: Vector width (default `1024`). This is coupled to the database schema: changing it after deployment requires a new migration, clearing the stored vectors, and re-embedding all reports; the error that RADIS then raises at startup (`pgsearch.E001`) names the steps. If the model spec also sets `dimensions`, both must agree; RADIS checks this at startup
- `EMBEDDINGS_QUERY_INSTRUCTION`: Model-specific instruction prefix for the description text that is embedded (some models, e.g. Qwen3-Embedding, want one)
- `EMBEDDINGS_QUERY_CACHE_TIMEOUT_SECONDS`: How long a query's vector stays cached (default 900 s). A swap that changes the model name, endpoint or parameters misses the old vectors by itself; lower it (and `SEARCH_RANKING_CACHE_TIMEOUT_SECONDS`) temporarily, or clear the cache, when the weights behind an unchanged endpoint and model name are replaced

New and updated reports are embedded automatically by the `embeddings_worker` service. Reports that existed before the model was configured have no vector and are found by full-text search only until you backfill them with the `embed_pending` management command (see [Running Management Commands](#running-management-commands)). It is idempotent and resumable, refuses to start while another backfill is running or `EMBEDDINGS_MODEL` is empty, and takes `--limit` and `--subjob-size` options; `embed_cancel` stops a running backfill. Until a report is embedded, it never appears in semantic mode.

The same is available in Django Admin under **Pgsearch** → **Report search indexes**: the page shows the state of the embedding pipeline, has a **Cancel queued backfill** button, and offers the actions "Enqueue embedding for selected rows (NULL only)" and "Clear embeddings (NULL them)" on selected reports. **Embedding backfill runs** lists past and current backfills.

When the embedding service is unreachable, a semantic search shows a notice instead of a list and a warning is logged in the `web` service. When the service is rate limiting, the notice names the remaining wait of the rate-limit gate (the service's Retry-After, or the gate's own backoff when it sent none), and the Semantic option of the search bar is disabled for new searches for that long on the web replica that received the 429; a page already in semantic mode keeps its option and gets the same notice when resubmitted. Full-text searches never call the service. A query embedding waits at most `EMBEDDINGS_QUERY_REQUEST_TIMEOUT_SECONDS` (10 s by default) plus the rate-limit gate's query budget.

See the [Contributing guide](../dev-docs/contributing.md) for how to run Ollama with a chat and an embedding model, and the troubleshooting sections there for connection problems.

Step 9 can take much longer than usual when a release ships a data migration.
The `init` service runs `manage.py migrate` and every other service waits for it
to finish, so the stack stays unavailable for the whole migration. The release
that added the search projection to the report search index is the current
example: it rewrites every row of that table, measured at about **ten minutes
for 8 million reports** without embeddings and proportionally longer on a
larger archive. On an archive **with embeddings** the migration first drops the
vector index and rebuilds it afterwards from the stored vectors (nothing is
re-embedded) -- without that, every rewritten row would also pay an insert into
the vector index (~143 ms per embedded row: days, not minutes). For a large
embedded archive raise `POSTGRES_MAINTENANCE_WORK_MEM` and
`POSTGRES_MAX_PARALLEL_MAINTENANCE_WORKERS` in `.env` for the migration window
so the rebuild runs in memory (a 1.7M-vector archive rebuilt in under 8
minutes with `16GB` and 7 workers), and size `POSTGRES_SHM_SIZE_BYTES` at
least as large as that memory value -- the parallel build pre-allocates it in
`/dev/shm`, and other parallel queries can fail with "could not resize shared
memory segment" while it runs. Plan the
maintenance window around all of that, and do not interrupt `compose-up`: it
waits for the migrations in `init` without a timeout and starts the other
services afterwards. If it was interrupted, run it again.

Keep the web tier stopped for the whole migration, which steps 5 and 9 above
already do -- do not start it early to "check on progress". While that
particular migration is between adding the projection columns and backfilling
them, every row carries an empty group list. A search that runs with no active
group (the extraction preview does this for a user without one) filters on
exactly that empty list, so during the window it would match the whole archive
instead of only the reports belonging to no group.

### Search tuning

All optional, with defaults that fit a corpus of a few million reports:

- `SEARCH_HNSW_EF_SEARCH`: HNSW beam width and the most reports a semantic search lists (default `500`, 1..1000)
- `SEARCH_SEMANTIC_ITERATIVE_SCAN`: Resume the index scan under selective filters so a small group or a rare modality still fills the list (default `true`). No measurable cost on unfiltered searches at the default depth; the resumed scan costs more only under selective filters and on cold index pages
- `SEARCH_RANKING_CACHE_TIMEOUT_SECONDS`: How long a ranking stays cached (default `300`s, `0` disables); reports created, updated or restored from withdrawal within that time join a cached query's results when it expires, and a report deleted, withdrawn or removed from a group within that time leaves the list at once but the count only then

The production cache table holds rankings and query vectors; it is sized at 2,000 entries (`MAX_ENTRIES` in `radis/settings/production.py`) because Django's default of 300 would evict hot rankings at random.

## Database tuning

Search scans the report index table in parallel, so the number of parallel
workers is the one PostgreSQL setting worth revisiting. These are optional
overrides -- set them in `.env` only if the defaults do not suit your hardware.

| Variable | Default | Guidance |
| --- | --- | --- |
| `POSTGRES_MAX_PARALLEL_WORKERS_PER_GATHER` | `4` | Measured on 5M reports: 606 ms at 2, 421 ms at 4, 343 ms at 8. Four captures most of the gain while leaving cores for concurrent searches. |
| `POSTGRES_MAX_PARALLEL_WORKERS` | `8` | PostgreSQL's default. Raise together with the two others on a larger host. |
| `POSTGRES_MAX_WORKER_PROCESSES` | `8` | As above. |
| `POSTGRES_SHARED_BUFFERS` | `128MB` | PostgreSQL's default. Around 25% of host RAM is the usual recommendation; a value larger than the container's memory will prevent PostgreSQL from starting. |

### Reclaiming space after the search-projection migration

The release that added the search projection rewrites every row of the report
index table, which roughly doubles it on disk -- measured at 8 million reports,
the table grew from 10 GB to 21 GB. Autovacuum reclaims the dead rows within
minutes and no action is needed to keep the database healthy, but reclaiming
them does not shrink the file: the space is marked reusable and stays allocated.

Search scans that table, so until the space is reused the scan reads about twice
the pages it needs to. How much that costs depends on whether the inflated table
still fits the host's page cache:

- **It fits.** Expect roughly the page-count ratio, near 1.9x on the scan. At
  8 million reports the inflated table is about 27 GB including indexes, so any
  host with 64 GB or more stays in this case.
- **It does not fit.** The scan starts reading from disk and the penalty grows
  well beyond 2x. On a 31 GB test host with about 20 GB of page cache, a query
  matching every report took 2,550 ms inflated against 870 ms compacted.

**Do not expect this to resolve on its own within any useful timeframe.** The
backfill leaves free space equal to roughly one full copy of the table, and only
*net new* reports consume it -- an update frees its own old row version, so
report edits are space-neutral. Refilling an 8-million-row archive therefore
takes on the order of 8 million new reports, which at typical hospital volumes is
many years. Emptied pages stay part of the table and are still read by every
scan.

Plan to compact the table once after this migration. The tool is
`VACUUM FULL pgsearch_reportsearchindex;`, and it needs a maintenance window.

**Do not bolt this onto the upgrade window.** Nothing is broken in the meantime
-- the system is fully functional, search is just slower -- so deploy the release
first, bring the stack back up, and schedule the compaction separately. That way
a long compaction never blocks a release.

**Budget the time realistically.** Copying the table is the quick part. The cost
is dominated by rebuilding the HNSW vector index, because `VACUUM FULL` relocates
every row and so invalidates and rebuilds every index on the table. Building an
HNSW graph over millions of vectors takes hours, and `VACUUM FULL` holds an
`ACCESS EXCLUSIVE` lock for the whole operation, so search is unavailable
throughout. With `EMBEDDINGS_MODEL` empty there is no HNSW index to rebuild and
the whole thing takes minutes instead (measured: 3 minutes for 8 million
reports).

Nothing is recomputed and nothing is lost. Embeddings are stored data and are
copied across as they are -- the embedding service is never called, and the index
is rebuilt from the vectors already in the table.

Before starting:

- **Free disk.** Both copies of the table exist at once, so the filesystem needs
  room for the compacted table on top of the inflated one.
- **Raise `maintenance_work_mem`** for the session. pgvector builds the HNSW
  graph in memory when it fits and falls back to a much slower on-disk path when
  it does not. At 8 million rows and 1024 dimensions the vectors alone are tens of
  gigabytes, so the default leaves you on the slow path. Set it as high as the
  host can spare, for example `SET maintenance_work_mem = '32GB';` in the same
  session as the `VACUUM FULL`.
- **Enable maintenance mode** so users get an explanation rather than timeouts.

If hours of unavailable search is not acceptable, there are two ways to shorten
it, both optional:

- **Rebuild the vector index separately.** Drop the HNSW index first, run
  `VACUUM FULL` (now minutes, since only small indexes are rebuilt), bring the
  stack back up, then recreate the index without blocking:

  ```sql
  DROP INDEX pgsearch_embedding_hnsw;
  VACUUM FULL pgsearch_reportsearchindex;
  -- bring the stack back up here, then:
  CREATE INDEX CONCURRENTLY pgsearch_embedding_hnsw
    ON pgsearch_reportsearchindex USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);
  ```

  This trades hours of full downtime for minutes of downtime plus hours of
  degraded semantic search: without the index, vector similarity falls back to an
  exact scan over every row, which is very slow on a large archive. Full-text
  search is unaffected. Keep the index name and definition exactly as above, or
  Django's migration state will no longer match the database. If
  `CREATE INDEX CONCURRENTLY` fails it leaves an invalid index behind -- drop it
  and retry.
- **Use [`pg_repack`](https://reorg.github.io/pg_repack/)**, which does the same
  compaction against a shadow copy while the table stays online, taking a brief
  exclusive lock only at the swap. It is not part of the PostgreSQL image RADIS
  ships, so this means building or installing the extension and its client binary
  first.

A plain `VACUUM` is not an alternative for any of this: it reclaims dead rows,
which autovacuum has already done, and leaves the file at its inflated size.

## User and Group Management

Administrators can create users by navigating to the Django Admin section. Alternatively, users can self-register, after which an administrator must approve and activate their account.

RADIS uses a group-based permission system:

- **Groups** define access to specific reports based on organizational structure
- **Users** are assigned to one or more groups to inherit their permissions
- **Active Group** determines which reports a user can currently access

### Creating and Managing Groups

#### Access Django Admin

- Log in as a staff user
- Go to **Admin Section** → **Django Admin** (available at `/django-admin/` URL path)

#### Create/Edit Groups

- Navigate to **Authentication and Authorization** → **Groups**
- Click "Add Group" or edit an existing group
- Give the group a **Name** (e.g., "Radiology Department", "Research Team", "Oncology")

#### Assign Permissions

- In the group form, you'll see **Available permissions** and **Chosen permissions**
- Select the permissions you want from the available list
- Move them to **Chosen permissions**

#### Add Users to Group

- In the **Users** section, select users from **Available users**
- Move them to **Chosen users**
- Click **Save** to apply all changes

### Active Group

Each user has an **active group** that determines which reports they can currently access:

- Only reports associated with the active group are visible in searches and report views. Collections are per user and not filtered by group: a report bookmarked while one group was active stays visible in the collection after switching to another
- This ensures proper data isolation between different departments or projects
- Users need an active group to create subscriptions and extraction jobs; the job or subscription is bound to that group

## Report Management

### Report Import and Management

Administrators can import reports programmatically via the RADIS API or using the RADIS Client library. The reports API only accepts tokens of staff users. See the **RADIS Client** section below for details.

Every import or update of a report re-indexes it for search, queues it for embedding (if configured), and marks its labels for re-labeling on the next scan (see below). This also applies to updates that do not change the report text, so avoid re-pushing an unchanged corpus if you want to keep LLM load down.

### PACS Links

The `pacs_link` of a report is the target of its PACS button. It must be a complete URL starting with `http://` or `https://`. If your PACS viewer is opened by a custom URL scheme, e.g. `mypacs://study/1.2.3`, add the scheme to `.env` and run `compose-up` again:

```
PACS_LINK_EXTRA_SCHEMES=mypacs
```

Separate several schemes with commas. A report whose link is empty or has another scheme is imported all the same, but its PACS button is disabled. No re-import is needed after changing the setting.

### Withdrawing Reports

Withdrawing takes a report out of circulation without deleting it. Users can
no longer find or open it: it disappears from search, report lists,
collections and their Excel export, notes, chats, subscription inboxes and
their Excel export, and extraction results, and links to it show "Not Found".
Extraction and subscription tasks skip it from then on. A task that is already
running skips it too, unless it has already sent that report to the LLM.
Nothing is deleted: the report and the notes, collection entries, chats, inbox
items and extraction results that refer to it are kept and come back when it
is restored. Indexing, embedding and labeling go on as for any other report.

Withdrawing and restoring need the permission *reports | report | Can change
report*.

#### Withdraw

1. **Navigate** to **Django Admin** --> **Reports**. The search box finds a
   report by its exact document ID.
2. **Select** the reports to withdraw using the checkboxes.
3. **Choose** the action **"Withdraw selected reports"** and click **"Go"**.
   At most 500 reports can be withdrawn at a time.
4. **Enter a reason** on the confirmation page and confirm. The reason, the
   acting user and the time are stored on the report and shown, read-only, on
   its page in Django Admin.

#### Find and Restore Withdrawn Reports

1. **Navigate** to **Django Admin** --> **Reports** and use the **By
   withdrawn** filter on the right: **Yes** lists the withdrawn reports, **No**
   the others.
2. **Select** the reports and run **"Restore selected reports"**.
3. A restored report comes back everywhere at once, except in a search that
   ran shortly before: that search keeps its cached result list until
   `SEARCH_RANKING_CACHE_TIMEOUT_SECONDS` (five minutes by default) expires.
   Restoring clears the stored reason, user and time; no record of the
   withdrawal is kept.

A restore counts as an update of the report. Subscriptions consider it again
at their next refresh, so one that refreshed while the report was withdrawn
still gets it (an inbox that already holds the report does not get it twice),
and the next labeling scan re-labels it, so its labels show as stale until
then. An extraction job that ran while the report was withdrawn skipped it and
ended with a warning; restoring the report does not re-run the job.

#### Withdrawn Reports and the API

The REST API (staff tokens only) still returns withdrawn reports. Every report
it returns carries four read-only fields: `withdrawn` (true or false),
`withdrawn_at`, `withdrawn_by` (a user ID) and `withdrawal_reason`; values
sent for them are ignored. Updating a withdrawn report (`PUT`,
`PUT ...?upsert=true` or bulk upsert) changes its content but leaves it
withdrawn -- re-imports never undo a withdrawal. The bulk upsert response lists
the document IDs of the withdrawn reports it updated under `"withdrawn"` (an
empty list if there are none). Deleting a withdrawn report through the API
deletes it for good; creating a report with the same document ID afterwards
creates a new report that is not withdrawn.

## Auto-Labeling

RADIS can label reports automatically with a decision model: a model that answers fixed questions with probabilities instead of writing text. Labels are defined system-wide by administrators in Django Admin; there is no in-app editor. Users see the results as badges on the report detail page and can filter searches by label.

### Concepts

- A **Label group** has a name and a **gate question**: a Yes/No question the decision model answers once per report before any label of the group is evaluated (e.g. "Is this a CT of the chest?"). A No answer skips the whole group for that report, which is the main lever for keeping the number of requests down
- A **Label** belongs to one group and has a name (unique across all groups), a **description** that defines the finding for the decision model, and an **active** flag. Inactive labels are neither classified nor offered in the search filter
- For each report and active label the decision model assigns one of five results: Present, Likely, Possible, Absent, or Unmentioned. Only the first three surface as badges and in the search filter

### Decision Model

RADIS ships no decision model server. Point it at one in `.env`:

- `DECISION_MODEL_URL`: The decide endpoint itself, not a base URL, e.g. `http://gpu.internal:8000/v1/systemone`. Empty switches labeling off: the periodic scan does nothing and **Run backfill now** is refused, while existing labels stay visible
- `DECISION_MODEL`: The model name, e.g. `vllm-sr/d3`, in the same `model[?param=value&...]` form as the LLM models. Required when the URL is set
- `DECISION_MODEL_API_KEY`: Sent as bearer token when set

The server must speak the System One API. One way is D3 on vLLM: the image `vllm/vllm-openai:v0.33.0` started with `--model=vllm-sr/d3`. vLLM serves one model per process, so it runs next to the server of the chat LLM, not inside it.

A label must never be based on half a report, so the server has to handle a report that is too long in one of these ways:

- It rejects the request, as D3 on vLLM does
- It sets `state_truncated` in its answer
- It cuts the report silently but reports `usage.input_tokens`. Then set `DECISION_MODEL_MAX_INPUT_TOKENS` to the token count at which it cuts; RADIS discards answers that reach it. Leave it empty for D3

A request times out after `DECISION_MODEL_REQUEST_TIMEOUT_SECONDS` (default `60`). RADIS waits and tries again by itself when the server is rate limiting or briefly unavailable.

RADIS stores the probabilities and the model name with each result. They are shown in Django Admin under **Label results** and **Gate answers**.

### Managing Labels

1. **Access Django Admin**: Navigate to **Labels** → **Label groups** and create a group with its gate question
2. Navigate to **Labels** → **Labels** and add labels to the group. Write the description as the definition you would give a radiologist; it is quoted in the question next to the label name, with line breaks collapsed to spaces
3. Run a backfill (see below) so that existing reports are labeled

A label's existing results become **stale** only when its definition changes: its name or description (the text the decision model sees) or its group (which decides the gate its results were produced under). Likewise, a group's gate answers become stale only when its gate question changes (the decision model never sees a group's name); the results of its labels are not affected. Toggling a label's Active flag or saving without changes invalidates nothing. Before a definition change is saved, Django Admin shows a confirmation page, if any results (or gate answers) exist, with their number, since regenerating them costs one or more requests per affected report. To force a re-run without changing any text, for example after switching to another decision model, select the labels or groups in the changelist and choose the **Mark selected as stale** action; it shows the same counts first, and the next backfill regenerates them. Stale results keep surfacing (with a greyed-out badge) until a backfill regenerates them; the periodic scan only reaches them on reports created or updated since its last run, since it selects reports, not labels. One exception: after moving a label to another group, its results on reports whose new gate answers No are never regenerated, since backfills skip groups gated No; they stay greyed out until those reports are updated. Deactivating a label stops new classifications, but results already assigned remain visible on the reports; backfills skip inactive labels, so their stale results are only regenerated once the label is active again.

### Backfill and Periodic Scan

Labeling runs as background jobs on the `llm` queue:

- **Periodic scan**: Every night (`LABELING_SCAN_CRON`, default `0 2 * * *`) RADIS labels all reports that were created or updated since the last scan. The first scan after installation only records a checkpoint; reports that existed before are not labeled until you run a backfill
- **Backfill**: In Django Admin, navigate to **Labels** → **Labeling jobs** and click **Run backfill now**. This labels every report with a missing or stale result for any active label. The job is safe to cancel and restart. Only one labeling job can be active at a time; the scan skips its tick while a backfill runs

The **Labeling jobs** page shows all jobs with their trigger (Periodic scan or Manual backfill) and status; a job can be canceled from its detail page. **Label results**, **Gate answers**, and **Labeling tasks** are available read-only for inspection. A task ends with status Warning when some of its reports could not be labeled and Failure when none could, which points to an outage of the decision endpoint or to a task that holds only reports that are too long (see below). The task's log names each failed report and the reason, without report text.

To check the corpus-wide state (checkpoint, per-label and per-gate counts, stale counts), run the `labels_status` management command (see [Running Management Commands](#running-management-commands)). The checkpoint alone is also visible in Django Admin under **Labels** → **Labeling scan checkpoints**.

Tuning variables in `.env`: `LABELING_TASK_BATCH_SIZE`, `LABELING_CONCURRENCY_LIMIT` (reports labeled concurrently per task), `LABELING_GATE_BATCH_SIZE` and `LABELING_LABEL_BATCH_SIZE` (questions per request, at most 64), `LABELING_GATE_YES_THRESHOLD` (P(yes) from which a gate counts as Yes, default `0.5`; lower it if groups are skipped too often), and `LABELING_JOB_PRIORITY`. A changed threshold applies to gate answers given from then on.

A task log entry with `HTTP 400` usually means that the report is longer than the server accepts (`--max-model-len` in vLLM). The rejected request stores nothing, while labels stored by earlier requests stay. Every backfill tries such a report again. It then ends with Warning, or with Failure when a task holds only such reports, which is usual once the rest of the archive is labeled.

### Switching from LLM labeling

Earlier versions labeled reports with the LLM. When updating from one, change `.env` before you start the containers; after a later change, run `uv run cli compose-up` again:

1. Set `DECISION_MODEL_URL` and `DECISION_MODEL`; otherwise labeling is off
2. Check `LABELING_GATE_BATCH_SIZE`: RADIS refuses to start with a value outside 1 to 64
3. Rename `LABELING_LLM_CONCURRENCY_LIMIT` to `LABELING_CONCURRENCY_LIMIT`
4. Remove `LLM_LABELING_MODEL`, `LABELING_SYSTEM_PROMPT` and `LABELING_GATE_SYSTEM_PROMPT`, which no longer exist

Time a few hundred reports on a staging system before a backfill of the whole archive.

Results the LLM produced stay as they are and keep their badges. In **Label results** and **Gate answers** they are the ones under **No model recorded (LLM)** in the decision model filter. To replace them, select the labels and the label groups in their changelists, choose **Mark selected as stale**, and run a backfill.

!!! warning "Not measured yet"
    The model was chosen on a benchmark of the label questions. The gate questions, real German reports, reports outside the topics of the labels, and the speed of a backfill have not been measured. Check a sample of results and their probabilities before relying on them.

## Extraction Jobs

Users create extraction jobs through a wizard (see the [User Guide](user-guide.md#6-extractions)). Administrators verify and monitor them.

### Verifying Jobs

Jobs created by regular users start in the **Unverified** state and are not processed until a staff user opens the job page and clicks **Verify Job**. Jobs created by staff users are queued immediately. Staff users see all users' jobs by appending `?all=1` to the job list URL.

### Managing Extractions

1. **Access Django Admin**: Navigate to **Extractions** → **Extraction jobs**
2. **View Details**: Click on a job to see its owner and group, query and filters, status and message, and its output fields
3. **Extraction tasks** show the individual batches of a job together with the extracted data per report

Each job may cover at most `EXTRACTION_MAXIMUM_REPORTS_COUNT` reports (default 25,000); the wizard refuses a search matching more. A job of a regular user may wait for verification while the archive grows, so preparing it checks the limit again and fails the job with a message if the search has outgrown it, or if its reports have meanwhile been deleted and it matches nothing; retrying the job repeats the check. The reports of a job are every report whose text matches the query and filters, retrieved without ranking; the full-text ranking and its candidate cap apply to the search page only.

### Urgent Priority

A job whose **urgent** flag is set is queued ahead of regular jobs. The flag can only be set in Django Admin, and only takes effect on jobs that are not queued yet (e.g. still Unverified), because the priority is fixed when the job is queued. The permission `Can analyze urgently` that exists on subscription jobs is not checked anywhere.

## Subscription Management

Subscriptions are refreshed at the top of every hour. Each refresh looks at the reports created or updated since the previous refresh, applies the subscription's filters, and — if the subscription has filter questions or extraction fields — sends each report to the LLM on the `llm` queue. Users need the permission `subscriptions | subscription | Can add subscription` and an active group to create subscriptions.

### Managing Subscriptions

1. **Access Django Admin**: Navigate to **Subscriptions** → **Subscriptions**
2. **View All Subscriptions**: Click on a subscription entry to view its full details, including its owner, group, and "last refreshed" timestamp. Changing "last refreshed" changes which reports the next refresh treats as new
3. **Delete a Subscription**: Subscriptions can be removed if necessary using the Delete action. This also deletes the inbox items collected so far

The subscription list only shows a user's own subscriptions. Staff users can still open any user's inbox and its Excel export by URL (the subscription ID is shown in Django Admin).

A refresh only considers reports of the group the subscription was created in. The owner's current active group has no effect on it, so a subscription keeps collecting reports while its owner has another group (or none) active. What matters is membership: a subscription whose owner has been removed from its group is skipped by the hourly refresh and resumes, with the reports it missed meanwhile, once the owner is a member again. The same happens while the owner's account is deactivated. Reports already collected stay in the inbox. Delete the subscription in Django Admin if it should stop for good or its inbox should go.

## Background Workers and Crash Recovery

Extraction, subscription, and labeling jobs are processed by the `default_worker` and `llm_worker` services; embeddings by `embeddings_worker`. Check their logs (e.g. `docker logs radis_prod-llm_worker-1`, where `radis_prod` is the stack name) when jobs do not progress.

When a worker container is killed mid-task (crash, out-of-memory, redeploy), the affected tasks are repaired automatically: `default_worker` and `llm_worker` sweep stale tasks on startup, and a periodic sweep (`ANALYSIS_SWEEP_CRON`, default every minute) requeues tasks whose worker has been silent for longer than `ANALYSIS_STALLED_WORKER_GRACE_SECONDS` (default 30; never set it lower). Embedding subjobs are not analysis tasks; `embeddings_worker` runs no sweep, and interrupted subjobs are retried by the task queue itself. On every deploy the `init` service additionally runs `retry_stalled_jobs`, which re-enqueues queue jobs left behind by dead workers. No manual step is needed after a deploy; to run the sweep by hand, run the `sweep_stale_tasks` management command (see [Running Management Commands](#running-management-commands)).

## System Announcements

System administrators can inform users about important updates, maintenance schedules, or system changes through the announcement feature.

### Creating Announcements

1. **Access Admin Interface**: Navigate to the Django admin interface (typically accessible at `/django-admin/`)
2. **Find Project Settings**: Go to the "Common" section and select "Project settings"
3. **Edit Announcement**: In the Project Settings form, locate the "Announcement" field
4. **Enter Message**: Type your announcement message. HTML formatting is supported for rich text display
5. **Save Changes**: Click "Save" to publish the announcement

### Announcement Display

- Announcements appear prominently on the main/home page
- Everyone who opens the home page sees the announcement, including visitors who are not logged in

#### Example Announcements

**Maintenance Notice:**

```html
<strong>Scheduled Maintenance:</strong> RADIS will be offline for maintenance on
<strong>March 15, 2024 from 2:00 AM to 4:00 AM UTC</strong>. Please plan your
extractions and subscriptions accordingly.
```

**New Feature Announcement:**

```html
<strong>New Feature Available:</strong> You can now create custom extraction
jobs with multiple output fields. Check out the user guide for more details.
```

## RADIS Client

RADIS Client is a Python library to create, retrieve, update and delete reports without using the web interface. The reports API is restricted to staff users, so the token must belong to a staff account.

### Creating API Tokens

To create an API token for programmatic access:

1. **Navigate** to **Token Authentication** by going to **"Profile"** --> **"Manage API Tokens"**
2. **Description** & **Expiry Time** : Add a description (optional) and choose an expiry time of 1, 7, 30 or 90 days. "Never" is only offered to users with the permission `token_authentication | token | Can generate never expiring token`.
3. **Click** on **"Generate Token"**.
4. This token will only be visible once, so make sure to copy it now and store it in a safe place. As you will not be able to see it again, you will have to generate a new token if you lose it.

### Revoking Tokens

- **Users** delete their own tokens on the same **Manage API Tokens** page
- **Admins** can revoke any token by navigating to **Django Admin** --> **Token Authentication**
