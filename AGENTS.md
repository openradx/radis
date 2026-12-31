# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

RADIS (Radiology Report Archive and Discovery System) is a Django-based web application for managing, retrieving, and analyzing radiology reports in hospital environments. It features full-text search, a separate semantic search mode, LLM integration for AI-powered analysis, and a subscription system for report notifications.

**Status**: Early development (v0.0.0) - research purposes only, not a certified medical device
**License**: AGPL 3.0 or later

## Essential Commands

All commands use the `cli.py` wrapper (via Typer). Use `uv run cli <command>` from project root.

```bash
# Development setup
uv sync                              # Install dependencies
cp ./example.env ./.env              # Create environment file
uv run cli compose-up -- --watch     # Start dev server with hot reload
uv run cli compose-down              # Stop containers

# Code quality
uv run cli lint                      # Run linting (ruff + pyright + djlint)
uv run cli format-code               # Format code with ruff

# Testing
uv run cli test                      # Run all tests
uv run cli test -- --cov             # Run with coverage
uv run cli test -- -k test_name      # Run specific test by name
uv run cli test -- -x                # Stop on first failure
uv run pytest radis/reports/tests/   # Run tests in specific directory

# Utilities
uv run cli shell                     # Django shell
uv run cli generate-example-reports --count 10  # Generate test data with LLM
uv run cli db-backup                 # Backup database
```

## Architecture

### Tech Stack

- **Backend**: Python 3.12+, Django 6.1+, PostgreSQL 17
- **Search**: PostgreSQL full-text search (tsvector, ts_rank); pg_vector for the semantic mode
- **Async**: Daphne (ASGI), Django Channels, Procrastinate (task queue)
- **Frontend**: Django templates, Cotton components, HTMX, Alpine.js, Bootstrap 5
- **LLM**: External OpenAI-compatible API endpoint
- **API**: Django REST Framework with async support (ADRF)

### Django Apps

- **radis.core/**: Core functionality, UI layouts, abstract base classes. Models: `AnalysisJob`, `AnalysisTask` (abstract bases for job/task pattern).
- **radis.reports/**: Report management and REST API. Models: `Report` (main entity with patient info, study metadata, body text), `Language`, `Modality`, `Metadata`. An admin can withdraw a report (`withdrawn_at` set), which must then not be shown to users: `Report.objects` is unfiltered, so user-facing queries use `Report.objects.live()` or `report__withdrawn_at__isnull=True`, and search excludes it through `ReportSearchIndex.withdrawn`.
- **radis.search/**: Full-text and semantic search interface. Contains `SearchView`, `SearchForm`, the request types `FullTextSearch` and `SemanticSearch`, `QueryParser` for complex query syntax, and the provider registry.
- **radis.pgsearch/**: PostgreSQL search implementation. One `search(request)` entry point serves full-text searches (exactly the keyword hits) and semantic searches (HNSW nearest neighbours), with a ranking cache for both.
- **radis.subscriptions/**: Notification system for new reports matching criteria. Background tasks check new reports against user subscriptions.
- **radis.collections/**: Report bookmarking and organization into custom collections.
- **radis.notes/**: User annotations on reports for adding context.
- **radis.chats/**: Chat functionality for interacting with reports using LLM.
- **radis.extractions/**: Data extraction from reports using LLM. Models: `ExtractionJob`, `ExtractionTask`.
- **radis.labels/**: Auto-labeling of reports with a decision model (a System One endpoint, not the LLM); off while `DECISION_MODEL_URL` is empty. A per-group Yes/No gate screens applicability, then each active label is classified into one of five buckets (`PRESENT`/`LIKELY`/`POSSIBLE`/`ABSENT`/`UNMENTIONED`); the three surfacing buckets drive report-detail badges and the label filter in the search Filters panel. Models: `LabelGroup`, `Label`, `LabelResult`, `GateAnswer`, `LabelingScanCheckpoint`, `LabelingJob`, `LabelingTask`.

Shared utilities come from `adit-radis-shared` package (accounts, token auth, common utilities).

### Job/Task Processing Model

Analysis operations follow a Job -> Task pattern (similar to ADIT):

- An **AnalysisJob** contains multiple **AnalysisTasks**
- Status flow: `UNVERIFIED` -> `PREPARING` -> `PENDING` -> `IN_PROGRESS` -> `SUCCESS`/`WARNING`/`FAILURE`/`CANCELED`
- Jobs automatically update state based on task completion
- Email notifications sent on job completion
- Background workers (Procrastinate) process tasks from `default` and `llm` queues

### Search Architecture

- **Provider system**: Plugin-based architecture (currently PostgreSQL, extensible for Vespa/ElasticSearch)
- **QueryParser**: Parses complex queries with operators, field filters, and boolean logic
- **Two modes, nothing fused**: Full-text (default) returns exactly the keyword hits ranked by `ts_rank`. Semantic returns the reports nearest to the description under the same filters, at most `SEARCH_HNSW_EF_SEARCH` of them, in similarity order
- **Unavailability**: an embedding failure raises `SemanticSearchUnavailable` instead of falling back to full-text; the page shows a notice, names the wait when the service is rate limiting, and disables the Semantic option for new searches while the embedding gate is closed (a page already in semantic mode keeps its option and is refused at the gate)

### Docker Services

- **init**: One-shot bootstrap (`migrate`, superuser, in dev also example data) after `postgres` is healthy; the other app services wait until it succeeded (`depends_on`)
- **web**: Django dev server with Daphne (port 8000)
- **proxy**: Only in production: Caddy on 80/443, terminates TLS and balances the web replicas (`caddy/Caddyfile`)
- **default_worker**: General background task processor (Procrastinate queue: `default`)
- **llm_worker**: LLM-specific task processor (Procrastinate queue: `llm`)
- **embeddings_worker**: Embedding task processor (Procrastinate queue: `embeddings`)
- **postgres**: PostgreSQL 17 with the pg_vector extension (port 5432)

### LLM Endpoint

App services talk to the endpoint in `LLM_BASE_URL`; the stack contains no inference service. In development that is by default a provider on the Docker host (`http://host.docker.internal:11434/v1`), and the dev compose file sets `extra_hosts: host.docker.internal:host-gateway` so the name resolves on plain Linux Docker too. See `docs/dev-docs/contributing.md` for running Ollama locally, natively or as a standalone container.

## Environment Variables

Key variables in `.env` (see `example.env`):

- `ENVIRONMENT`: `development` or `production`
- `DJANGO_SECRET_KEY`: Cryptographic signing key
- `POSTGRES_PASSWORD`: Database password
- `DJANGO_ALLOWED_HOSTS`: Comma-separated allowed hosts
- `LLM_BASE_URL`: Base URL of the OpenAI-compatible LLM endpoint (required, no default)
- `LLM_API_KEY`: API key for that endpoint. It must be non-empty; a provider that ignores it accepts any placeholder (`example.env` sets `whatever`)
- `LLM_DEFAULT_MODEL`: Model every feature uses unless overridden (required). Takes the form `model[?param=value&...]`; the params are merged into the request body, values are read as JSON where possible (`temperature=0` → number, `reasoning_effort=none` → string), and dotted keys nest (`chat_template_kwargs.enable_thinking=false`)
- `LLM_CHATS_MODEL`, `LLM_QUERY_GENERATION_MODEL`, `LLM_EXTRACTIONS_MODEL`, `LLM_SUBSCRIPTIONS_MODEL`: Per-feature overrides, same form. Blank means use `LLM_DEFAULT_MODEL`

- `SITE_NAME`, `SITE_DOMAIN`: Site framework settings
- `PACS_LINK_EXTRA_SCHEMES`: Comma-separated URL schemes allowed for a report's `pacs_link`
  besides `http` and `https` (default none), for viewers opened by a custom scheme. A link
  with another scheme is stored but its button is disabled
- `SUPERUSER_USERNAME`, `SUPERUSER_EMAIL`, `SUPERUSER_PASSWORD`, `SUPERUSER_AUTH_TOKEN`: Superuser created by `create_superuser`

Embeddings and search tuning (`radis.pgsearch`):

- `EMBEDDINGS_MODEL`: Embedding model, same `model[?param=value&...]` form as the LLM
  models. Empty means full-text search only — no embedding jobs, no calls to the service,
  and no mode select or description on the search page
- `EMBEDDINGS_BASE_URL`, `EMBEDDINGS_API_KEY`: Default to `LLM_BASE_URL` / `LLM_API_KEY`.
  Set only when embeddings are served from a different endpoint, which is the normal case
  for vLLM and SGLang since they serve one model per process
- `EMBEDDINGS_DIM`: Vector width (default `1024`). Schema-coupled — it must match the
  pgsearch migrations and any `dimensions` parameter in `EMBEDDINGS_MODEL`, both checked
  at startup (`pgsearch.E001`, `pgsearch.E003`)
- `EMBEDDINGS_QUERY_INSTRUCTION`: Instruction prefix prepended to the description text that
  is embedded. Model-specific; not a request parameter, so it is not part of the model spec
- `EMBEDDINGS_REQUEST_TIMEOUT_SECONDS`: Defaults to `LLM_REQUEST_TIMEOUT_SECONDS` (itself
  60s by default), not to a fixed value — raising the LLM timeout raises this one too
  unless set here explicitly
- `EMBEDDINGS_QUERY_CACHE_TIMEOUT_SECONDS`: How long a search query's embedding stays in
  the Django cache (default `900`s). A swap that changes the model name, endpoint or
  parameters misses the old vectors by itself; lower this (and the ranking cache) or clear
  the cache when the weights behind an unchanged endpoint and model name are replaced
- `EMBEDDINGS_BATCH_SIZE`, `EMBEDDINGS_SUBJOB_SIZE`, `EMBEDDINGS_WORKER_CONCURRENCY`:
  Throughput tuning
- `EMBEDDINGS_QUERY_REQUEST_TIMEOUT_SECONDS`: Request timeout of a query embedding on the search
  path (default `10`s); report embedding keeps `EMBEDDINGS_REQUEST_TIMEOUT_SECONDS`
- `SEARCH_HNSW_EF_SEARCH`: HNSW beam width and the number of reports a semantic search lists
  (default `500`, 1..1000, carried as a libpq connection option)
- `SEARCH_RANKING_CACHE_TIMEOUT_SECONDS`: How long a ranking stays cached (default `300`s,
  `0` disables); new reports join a cached query's results when it expires
- `SEARCH_SEMANTIC_ITERATIVE_SCAN`: Resume the index scan under selective filters
  (`hnsw.iterative_scan = strict_order`, default `true`)

Extractions (`radis.extractions`):

- `EXTRACTION_MAXIMUM_REPORTS_COUNT`: Most reports one extraction job may cover (default `25000`). The wizard refuses a search matching more (or none at all), and job preparation checks again. Extraction retrieval is text-only: every report matching the boolean query, unranked and without the search page's `SEARCH_FTS_MAX_RESULTS` candidate cap.

Auto-labeling (`radis.labels`):

- `DECISION_MODEL_URL`: Full URL of the System One decide endpoint (e.g. `http://host:8000/v1/systemone`), not a base URL. Empty (the default) switches labeling off. RADIS ships no such server
- `DECISION_MODEL`: Decision model, same `model[?param=value&...]` form as the LLM models. Required when the URL is set
- `DECISION_MODEL_API_KEY`: Sent as bearer token when set
- `DECISION_MODEL_REQUEST_TIMEOUT_SECONDS`: Request timeout (default `60`). The rate-limit and transient-retry values are constants in `radis/settings/base.py`
- `DECISION_MODEL_MAX_INPUT_TOKENS`: Only for a server that cuts long reports silently: an answer whose input token count reaches this value is rejected. Leave unset for D3, which rejects a long report itself
- `LABELING_GATE_YES_THRESHOLD`: P(yes) from which a gate counts as Yes (default `0.5`)
- `LABELING_LABEL_BATCH_SIZE`: Most label questions in one request (default `30`, 1..64)
- `LABELING_JOB_PRIORITY`: Procrastinate priority for labeling jobs (default `1`).
- `LABELING_TASK_BATCH_SIZE`: Reports per labeling task (default `100`).
- `LABELING_CONCURRENCY_LIMIT`: Reports labeled concurrently per task (default `4`).
- `LABELING_GATE_BATCH_SIZE`: Gate questions in one request (default `10`, 1..64).
- `LABELING_SCAN_CRON`: Cron for the periodic incremental scan (default `0 2 * * *`).

Worker-crash recovery (`radis.core`):

- `ANALYSIS_STALLED_WORKER_GRACE_SECONDS`: Heartbeat silence before a worker counts as dead when repairing stale analysis tasks (default `30`; must never be set below 30 — Procrastinate itself declares workers stalled at 30 s).
- `ANALYSIS_SWEEP_CRON`: Cron for the periodic sweep that repairs tasks left `IN_PROGRESS` by killed workers (default `* * * * *`).

Labeling uses its own client (`radis.core.utils.decision_client`) with its own rate-limit gate, so a 429 from the decision endpoint does not pause LLM calls or the other way round. Its tasks still run on the `llm` queue in `llm_worker`.

PostgreSQL parallelism (compose-only overrides, not in `example.env` — set in `.env`
only to override the compose file's default):

- `POSTGRES_MAX_PARALLEL_WORKERS_PER_GATHER`: Parallel workers per query node scanning
  the report index (default `4`, raised from PostgreSQL's own default of `2`)
- `POSTGRES_MAX_PARALLEL_WORKERS`, `POSTGRES_MAX_WORKER_PROCESSES`: Cluster-wide worker
  pool sizes (each defaults to `8`, PostgreSQL's own default). Raise together with
  `POSTGRES_MAX_PARALLEL_WORKERS_PER_GATHER` on a larger host
- `POSTGRES_SHARED_BUFFERS`: PostgreSQL's shared memory buffer (default `128MB`,
  PostgreSQL's own default)
- `POSTGRES_MAINTENANCE_WORK_MEM`: memory for VACUUM and index builds (default
  `64MB`, PostgreSQL's own default). Raise for the migration window on a large
  embedded archive so the pgsearch 0005 HNSW rebuild assembles its graph in
  memory (a 1.7M-vector corpus built in 7m36s with `16GB` and 7 workers), and
  for the manual rebuilds in the admin guide's compaction section
- `POSTGRES_MAX_PARALLEL_MAINTENANCE_WORKERS`: parallel workers per index build
  (default `2`, PostgreSQL's own default); also capped by
  `POSTGRES_MAX_PARALLEL_WORKERS`
- `POSTGRES_SHM_SIZE_BYTES`: tmpfs size of the container's `/dev/shm` in bytes
  (default `1073741824` = 1 GiB — a cap, not a reservation; Docker's own 64 MB
  default is too small for parallel queries). Parallel maintenance
  pre-allocates its whole `maintenance_work_mem` budget here, so keep it at
  least as large as `POSTGRES_MAINTENANCE_WORK_MEM`

## Git Worktrees

In a linked worktree (e.g. `.claude/worktrees/<name>`, into which Claude Code copies the files listed in `.worktreeinclude`), every `uv run cli` command except `init-workspace` first gives the worktree a slot N in its `.env`: the host ports from `docker-compose.dev.yml` shifted by N × 100 (slot 1: web 8100, Postgres 5532, debugger 5778) and `STACK_NAME=radis_wt<N>_<name>`, so it runs its own containers, volumes and database, with session cookies that don't log the main checkout out. The first command picks the slot, skipping any whose ports are in use, and later commands keep it. In a worktree git can't read (its `.git` file points at a path that doesn't exist here, or git refuses it as another user's), these commands stop with an error instead, since its `.env` is still the main checkout's. Values changed by hand in the worktree's `.env` stay; `uv run cli worktree-env --slot N` picks another slot, and with it a new stack name, so an empty database. VS Code's `.vscode/launch.json` attaches to 5678, the main checkout's debugger; in a worktree, attach to its `REMOTE_DEBUGGING_PORT` instead. Before deleting a worktree, run `uv run cli compose-down -- -v`. A worktree deleted without that leaves its stack behind, or only its volumes if it was stopped without `-v`: `docker compose ls -a` lists the projects that still have containers, and `docker volume ls --filter label=com.docker.compose.project --format '{{.Label "com.docker.compose.project"}}' | sort -u` those that still have volumes. For a project named after a worktree that `git worktree list` no longer shows, `docker compose -p <project> down -v` removes its containers, volumes and network, and `docker images --filter label=com.docker.compose.project=<project>` lists the images it leaves for `docker image rm`. Details: adit-radis-shared's `adit_radis_shared/cli/worktree_env.py`.

If a stack fails because a host port is taken ("port is already allocated", "address already in use"), another program holds it: leave that program alone. Set a free port for that variable in this checkout's `.env`; in a worktree, later `uv run cli` commands keep it.

## Code Standards

- **Style Guide**: Google Python Style Guide
- **Line Length**: 100 characters (Ruff), 120 for templates (djlint)
- **Type Checking**: pyright in basic mode (migrations excluded)
- **Linting**: Ruff with E, F, I, DJ, UP rules
- **Comments**: only where the code cannot speak for itself; explain *why*, not *what*
- **No history in comments**: describe the code as it is, not how it changed — that
  belongs in the commit message (docstrings too)
- **Keep the docs in sync**: when a change adds a feature or alters behaviour that the
  docs describe (`README.md`, `docs/`, this file, in-app help templates), update them in
  the same PR

### Templates and Cotton Components

For each piece of markup, the first line that fits decides:

1. **Page skeleton**: `{% extends %}` and `{% block %}`
2. **Rendered from Python** (HTMX response, mail): a template named `_name.html`,
   which pages show with `{% include %}`. It may use components, but is never a component itself:
   rendered directly, the defaults in `<c-vars>` replace the values from the context
3. **Takes parameters or is used more than once**: a [Cotton](https://django-cotton.com) component,
   never `{% include ... with ... %}`
4. **Splits up one page or layout**: `{% include %}`

Template tags return values, not markup. The exception is `bootstrap_icon`.

Lay out a form in its template, with `<c-form-fields :form="form" />` for all fields below each other or
`<c-form-errors>` and one `<c-form-field>` per field for anything else. CSS classes, placeholders, and
Alpine and HTMX attributes belong there, too, not into the Python form. To filter a table by one field,
use `<c-table-heading title="Tasks" :filter-field="filter.form.status" />` and set `strict = False` in
the view, as an invalid filter then falls back to the default with a notice above the table.

Before writing markup, look for a component:

- **adit-radis-shared** (`common/templates/cotton/`): `page-heading`, `table-heading`, `pagination`,
  `detail-row`, `action-button` (POST button with an optional confirmation), `dialog`, `help-button`,
  `job-table`, `job-actions`, `task-actions`, `form-field`, `form-fields`, `form-control`,
  `form-errors`, `filter-form`. What ADIT needs, too, belongs there
- **RADIS** (`templates/cotton/` of an app): `expandable-text`, `formset`, `range-slider`,
  `report-header`, `report-buttons`, `report-labels`, `output-field-list`, `output-field-form`,
  `filter-question-form`, `subscription-form`

When writing one:

- Declare every attribute and named slot that the component reads, with a default:
  `<c-vars title="" :job="None" :class="None" />` (djlint rejects `class=""`). An undeclared one falls
  back to a page variable of the same name
- Read only what context processors provide (`request`, `user`, `csrf_token`, `report_panel_buttons`)
  from the page, pass everything else as an attribute
- Use slots, not `{% block %}`: a page can't override a block of a component
- Pass text whose line breaks are shown (`pre-line`) as an attribute (`:text="report.body"`), as a slot
  also contains the line breaks of the template
- Never put a value into inline JavaScript, but into a data attribute (see `action_button.html` in
  adit-radis-shared)
- Test it with the `render` fixture in `radis/core/tests/test_components.py`: `from_string()` alone
  does not compile the Cotton syntax

## Key Dependencies

- **adit-radis-shared**: Shared infrastructure (accounts, token auth, CLI commands, UI components)
- **radis-client/**: Official Python client library for API access (included in repo)
- **pgvector**: PostgreSQL extension for vector similarity search
- **procrastinate**: PostgreSQL-backed async task queue
- **channels/daphne**: WebSocket support for real-time features
- **openai**: Client for OpenAI-compatible LLM APIs

## Testing

- **Framework**: pytest with pytest-django, pytest-playwright, pytest-asyncio
- **Acceptance tests**: Marked with `@pytest.mark.acceptance`, require dev containers
- **Test locations**: `radis/*/tests/` directories within each app
- **Factories**: factory-boy with Faker for test data generation
- **Timeout**: 60 seconds per test

## Pull Requests

- Before opening a pull request with a larger change, run a structured code review of the whole
  diff (in Claude Code: `/code-review`). Larger means anything that changes behaviour beyond a
  few obvious lines. In doubt, review.
- Add a security review (`/security-review`), whatever the size, if the change touches
  authentication or tokens, which reports a user may see (groups, withdrawn reports), the report
  API, what is sent to the LLM or embedding endpoint or secrets, or adds a third-party component.
- Fix what the reviews find, or say why not. Minor findings count too if the fix is cheap.
- Every commit after the review is reviewed too, also before the pull request is open, but only
  for what it changed. Run `/code-review <first>^..<last>` if it changes behaviour beyond a few
  obvious lines, or a prompt or an instruction for agents beyond a typo. Otherwise read the diff;
  in doubt, run the review. For a merge with conflicts, review the output of
  `git show --remerge-diff <merge>`. If a commit touches what the security review is for, also run
  `/security-review`, which always reads the whole branch as committed. Do this unasked, before
  you report the work as done, and say which you did.
- The description says what each review found, what was done about it, and what was not tested.

## API Examples

Using `radis-client` for programmatic access:

```python
from datetime import UTC, date, datetime

from radis_client import RadisClient, ReportData

# Initialize client
client = RadisClient(server_url="https://radis.example.com", auth_token="your-token")

# Create a new report (every field is required)
data = ReportData(
    document_id="DOC-12345",
    language="en",
    # Group IDs, not names. The token's user must be staff and, unless a superuser, in these groups
    groups=[1],
    pacs_aet="PACS1",
    pacs_name="Main PACS",
    pacs_link="https://pacs.example.com/studies/1.2.3",
    patient_id="PAT-001",
    patient_birth_date=date(1980, 1, 15),
    patient_sex="M",
    study_description="CT Thorax",
    study_datetime=datetime(2024, 3, 15, 10, 30, tzinfo=UTC),
    study_instance_uid="1.2.3",
    accession_number="ACC-001",
    modalities=["CT"],
    metadata={"series_instance_uid": "1.2.3.4"},
    body="Findings: No acute abnormality...",
)
report = client.create_report(data)

# Retrieve a report
report = client.retrieve_report("DOC-12345", full=True)

# Update a report (always the full report, partial updates are not supported)
data.body = "Updated findings..."
client.update_report("DOC-12345", data, upsert=True)
```

## Troubleshooting

Plain `docker compose` does not find the project, and the compose files require `PROJECT_VERSION`
(any value will do). Where a command below says `docker compose`, run
`PROJECT_VERSION=dev docker compose -f docker-compose.base.yml -f docker-compose.dev.yml -p radis_dev`
instead (in production with `docker-compose.prod.yml` and `-p radis_prod`). If `.env` sets
`STACK_NAME`, as in every worktree, put that name after `-p`, or you reach the main checkout's
stack.

### Search Not Returning Expected Results

- Check the report is not withdrawn (Django Admin → Reports, filter By withdrawn)
- Check the `vector` extension is installed in PostgreSQL
- Verify report has `body` text indexed
- Check search provider is configured in settings
- Review QueryParser syntax for complex queries

### LLM Operations Failing

- Verify `LLM_BASE_URL`, `LLM_API_KEY` and `LLM_DEFAULT_MODEL` are set (the key must be non-empty, but a provider that ignores it accepts any placeholder)
- Check the right logs for the failing path: chat and query generation run in `web` (`docker compose logs web`), while extraction, subscription and labeling tasks run in `llm_worker` (`docker compose logs llm_worker`)
- Ensure the endpoint is reachable from inside the containers, not just from the host.
  Note the single quotes, so the variables are expanded in the container and not by your shell:
  `docker compose exec web sh -c 'curl -sf -H "Authorization: Bearer $LLM_API_KEY" "$LLM_BASE_URL/models"'`
- If the endpoint runs on the host, it must listen on more than loopback: Ollama needs
  `OLLAMA_HOST=0.0.0.0`, otherwise containers get "connection refused" even though the name resolves
- If the provider rejects requests with a 400, check the `?param=value` part of the model setting for parameters it doesn't support
- Confirm the endpoint serves the configured model and supports structured outputs
- If one feature misbehaves, check whether it has its own `LLM_<FEATURE>_MODEL` override

### Semantic Mode Missing or Unavailable

- Confirm `EMBEDDINGS_MODEL` is set — empty is the documented way to run full-text only, and the
  search page then has no mode select or description
- Check `docker compose logs embeddings_worker` for failed subjobs
- Reports ingested before the model was configured have no vector; run
  `docker compose exec web ./manage.py embed_pending` to backfill them
- A semantic search whose embedding fails shows a notice and no list (with the wait when the
  service is rate limiting, during which no new semantic search is offered), and the `web` log
  names the cause; full-text searches never call the service. A query embedding waits at most
  `EMBEDDINGS_QUERY_REQUEST_TIMEOUT_SECONDS` plus the gate budget
- Verify the endpoint serves the model: `docker compose exec web sh -c 'curl -sf -H
  "Authorization: Bearer ${EMBEDDINGS_API_KEY:-$LLM_API_KEY}"
  "${EMBEDDINGS_BASE_URL:-$LLM_BASE_URL}/models"'`
- Leaving `EMBEDDINGS_BASE_URL` unset (the normal case, since it inherits
  `LLM_BASE_URL`) can point embeddings at an endpoint that serves chat but not
  `/v1/embeddings` — a gateway route that only forwards chat, or an Ollama where the
  embedding model was never `ollama pull`ed. This surfaces as `openai.NotFoundError` or
  `openai.BadRequestError`, logged differently depending on the path: a search request
  (`docker compose logs web`) logs the full traceback once per `(EMBEDDINGS_BASE_URL,
  MODEL)` configuration, then a single-line WARNING on every semantic search after that until the
  configuration changes — one traceback followed by repeating WARNINGs is this working as
  designed, not a new problem. An embedding subjob (`docker compose logs
  embeddings_worker`) is a separate code path with no such throttle, so each subjob still
  logs its own error on every invocation. Fix by pulling/serving the embedding model on
  that endpoint, or by setting `EMBEDDINGS_BASE_URL` explicitly to an endpoint that does
  serve `/v1/embeddings`.

### Worker Not Processing Tasks

- Check worker logs: `docker compose logs default_worker`
- Verify Procrastinate is running: `docker compose ps`
- Check PostgreSQL connection
- Ensure task is in correct queue (`default` vs `llm` vs `embeddings`)

### Report Import Issues

- Validate document_id is unique
- Check that all fields are sent (see "API Examples"). Only `pacs_link`, `study_description`,
  `study_instance_uid`, `accession_number`, `modalities` and `metadata` may be empty
- Check the token's user is staff, otherwise the API answers 403
- Verify group exists and user has access
- Check date formats match ISO 8601

### Subscription Notifications Not Sending

- Verify email settings in environment variables
- Check subscription criteria matches new reports
- Review subscription task logs
- Ensure background worker is processing subscription queue

### Labels Not Appearing

- Confirm `DECISION_MODEL_URL` is set: while it is empty, the scan does nothing and **Run backfill now** is refused
- Confirm the label exists and is `active`
- Check the log of the job's tasks in Django Admin. `HTTP 400` usually means the report exceeds the decision server's context length; it fails again on every backfill
- Ensure a backfill has run or the periodic scan (`LABELING_SCAN_CRON`) has ticked since the label was created or the report was created/updated (any report update marks its labels stale and triggers re-labeling)
- A label or group edit marks results stale only when its definition actually changed (`definition_updated_at`: a label's group, name or description; a group's gate question); a no-op save or an `active` toggle changes nothing; to force a re-run without a text change use the changelist action **Mark selected as stale**. Results stale because of a definition change are regenerated by a manual backfill; the periodic scan only reaches them on reports created or updated since its last run
- Check the group gate was answered `YES` for the report (a `NO` gate skips per-label classification)
- Verify the result is a surfacing bucket (`PRESENT`/`LIKELY`/`POSSIBLE`); `ABSENT`/`UNMENTIONED` never surface
- Use `uv run cli shell` + `labels_status` (or `manage.py labels_status`) to inspect corpus-wide counts and the scan checkpoint
