# **RADIS Architecture Documentation**

This document provides a comprehensive overview of RADIS's architecture, implementation details, and key components for developers.

## System Overview

RADIS (Radiology Report Archive and Discovery System) is a full-stack web application for managing and searching radiology reports. The system consists of a Django-based backend, PostgreSQL database with full-text search extensions, and server-side rendered web interface enhanced with HTMX for dynamic interactions.

RADIS inherits common functionality from **ADIT Radis Shared**, a shared library that provides core components including user authentication, token-based authentication, common utilities, and shared Django applications used by both ADIT and RADIS projects.

## High-Level Architecture

The RADIS platform provides report management, advanced search, AI-powered analysis, and collaborative features through coordinated Docker containers. Users access the system via **web browser** or **RADIS Client** (Python library for programmatic access), performing operations such as searching reports, creating collections, managing subscriptions, and analyzing reports with AI.

The system consists of three main components: a Django API server handling web UI and orchestration, a PostgreSQL database storing all persistent data and serving as the task queue, and background workers executing long-running AI operations. In production an `init` service runs migrations, static file collection and superuser creation before the other services start.

The Django apps are `core` (job/task base classes, crash recovery), `reports`, `search` (query parser, provider interface), `pgsearch` (PostgreSQL provider, embeddings), `extractions`, `labels`, `subscriptions`, `collections`, `notes` and `chats`.

## Backend Architecture

**Django Web/API Server**: Central coordination engine providing REST API endpoints, authentication, user/session management, static assets, and task orchestration. Creates job/task records in PostgreSQL and schedules background work.

**PostgreSQL Database**: System of record storing user accounts, reports, collections, subscriptions, task queue entries, execution history, and search indexes. Full-text search uses PostgreSQL's built-in `tsvector`; the pg_vector extension stores report embeddings for semantic search.

**Background Workers**: Docker containers polling PostgreSQL for tasks: extractions and subscription processing with LLMs, labeling with a decision model, and report embeddings.

### Procrastinate Task Queue System

RADIS uses [Procrastinate](https://procrastinate.readthedocs.io/en/stable/), a PostgreSQL-based task queue storing jobs directly in the database without external message brokers. Tasks are Python functions with decorators, supporting job scheduling, prioritization, retry logic, cancellation, and periodic task execution.

**RADIS Task Types**:

- **Default Queue**: `process_extraction_job`, `process_subscription_job`, `process_labeling_job`, `bulk_index_reports`, and the periodic tasks `subscription_launcher` (hourly), `incremental_label_scan` (nightly), `sweep_stale_tasks_periodic` (every minute), `retry_stalled_jobs` and `backup_db` (both from adit-radis-shared)
- **LLM Queue**: `process_extraction_task`, `process_subscription_task`, `process_labeling_task` (AI-intensive operations)
- **Embeddings Queue**: `embed_reports_task`

## Frontend Architecture

**Web UI**: Server-side rendered with Django templates and HTMX for dynamic interactions. Uses Bootstrap 5 for styling and Alpine.js for interactive components.

**RADIS Client**: Python package (`radis-client`) to create, retrieve, update and delete reports through the REST API. There is no search API.

## Docker Container Architecture

**Docker Compose**: RADIS employs a sophisticated multi-container architecture, optimized for local deployment on a single server using Docker Compose. This local-first approach ensures compliance with the strict data security requirements inherent in hospital and research environments where sensitive patient or research data is managed. Services can run with several replicas to meet the specific computational demands of the deployment site.

### Container Types

Container names are prefixed with the stack name, e.g. `radis_dev-web-1` in development and `radis_prod-web-1` in production.

**Web Container (`web`)**: Runs Django application serving web UI and REST API. Port 8000, published on the host only in development. Handles authentication, serves static files, enqueues tasks, and manages database connections. In production, runs with 3 replicas for high availability.

**Proxy Container (`proxy`)**: Production-only [Caddy](https://caddyserver.com/) server on ports 80/443 that terminates TLS and distributes the requests to the web replicas (see `caddy/Caddyfile`).

**Init Container (`init`)**: One-shot service that waits until PostgreSQL is healthy and then runs the migrations and the other bootstrap commands, in development also the creation of example data. The web and worker containers start after it succeeded.

**PostgreSQL Container (`postgres`)**: PostgreSQL database storing all data (users, reports, collections, subscriptions, tasks, logs, Procrastinate queue). Port 5432. Uses Docker volumes for persistence.

**Default Worker Container (`default_worker`)**: Processes background tasks in the default queue (job preparation for extractions, subscriptions and labeling, the periodic tasks listed above, database backups).

**LLM Worker Container (`llm_worker`)**: Executes AI-intensive tasks from the llm queue (extraction, subscription and labeling tasks). Uses `LLMClient` (`radis.core.utils.llm_client`) to talk to the configured LLM endpoint, and `DecisionClient` (`radis.core.utils.decision_client`) for labeling.

**Embeddings Worker Container (`embeddings_worker`)**: Drains the embeddings
queue — generating and storing report vectors for the semantic search mode, including
operator backfills started by `./manage.py embed_pending` or the admin action.

### LLM Configuration

**Model-Agnostic Architecture**: RADIS is model-agnostic and works with any LLM that provides an OpenAI-compatible API and supports structured outputs — extractions and subscriptions send a JSON schema as `response_format`, so an endpoint offering chat completions alone is not enough. It runs no inference server of its own — all inference is sent to an external endpoint configured through `LLM_BASE_URL` and `LLM_API_KEY`. That endpoint can be a commercial API (OpenAI, Azure OpenAI, …) or a server you run yourself (Ollama, vLLM, SGLang, llama.cpp).

**Per-Feature Models**: `LLM_DEFAULT_MODEL` sets the model every feature uses, and `LLM_CHATS_MODEL`, `LLM_QUERY_GENERATION_MODEL`, `LLM_EXTRACTIONS_MODEL` and `LLM_SUBSCRIPTIONS_MODEL` override it where a feature deserves a stronger or cheaper model. Each takes the form `model[?param=value&...]`, and those parameters are merged into the request body — so standard OpenAI fields (`temperature`, `top_p`, `seed`) and provider extensions (`reasoning_effort`) are configured alongside the model rather than globally. Values are read as JSON where possible, so `temperature=0` sends a number while `reasoning_effort=none` sends the string providers expect; a dotted key nests, giving vLLM and SGLang their `chat_template_kwargs.enable_thinking=false`. Specs are parsed at startup, so a malformed one is a boot error rather than a failure on the first request.

**Development**: The app containers talk to a provider running on the Docker host (`http://host.docker.internal:11434/v1` for Ollama); the compose services set `extra_hosts: host.docker.internal:host-gateway` so this also resolves on plain Linux Docker. The stack itself contains no inference service — see `docs/dev-docs/contributing.md` for running Ollama natively or as a standalone container.

**Production**: Points at whatever endpoint the deployment provides. No GPU is required on the RADIS nodes themselves.

**Structured Output**: Uses OpenAI's `beta.chat.completions.parse` API with Pydantic schemas as `response_format` parameter, ensuring LLM returns valid JSON matching defined schemas. Applied in extractions (custom field extraction) and subscriptions (yes/no question filtering).

**Embeddings**: Semantic search adds a second external service, an OpenAI-compatible
`/v1/embeddings` endpoint. `EMBEDDINGS_MODEL` both names the model
and switches the feature on — left unset, RADIS runs full-text search only, queues no
embedding work and never calls the service. It takes the same `model[?param=value&...]`
spec as the LLM models, so a provider supporting OpenAI's `dimensions` is asked for the
stored width directly instead of the client truncating a larger vector.
`EMBEDDINGS_BASE_URL` and `EMBEDDINGS_API_KEY` default to `LLM_BASE_URL` and
`LLM_API_KEY`: one endpoint serves both when the provider multiplexes models (OpenAI,
Ollama, a gateway), while a self-hosted vLLM or SGLang serves one model per process and
needs the override. The service has its own rate-limit gate — a 429 from the embedding
gateway must not pause inference — and its own worker (`embeddings_worker`) draining the
`embeddings` queue, so a million-report backfill cannot starve extractions.

## Search Architecture

RADIS uses a modular search architecture allowing different search providers to be plugged in:

**Search Provider Interface**: `radis/search/site.py` defines the request types and the registry. `Search` (filters, offset, limit) is the base; `FullTextSearch` carries the parsed keyword query; `SemanticSearch` carries the description text. A provider registers one `search(request)` callable, its paging cap and whether semantic search is available; extractions register `count` and `retrieve` over `FullTextSearch`; subscriptions register `filter` over `SearchFilters`. A `SearchResult` carries the count, its relation to the true total and the documents (full-text rank, similarity, score, an HTML-safe summary). A semantic search whose text cannot be embedded raises `SemanticSearchUnavailable`, carrying the embedding gate's remaining pause when a 429 closed it; the provider reports that pause through `semantic_wait`, and the search page offers no new semantic search for as long as it lasts.

- **PgSearch Provider**: Default implementation using PostgreSQL full-text search and pg_vector
- **Alternative Providers**: Other engines such as Vespa or ElasticSearch can be integrated through the same interface

**Query Parser**: Parses user queries with support for:

- `AND`, `OR` and `NOT` operators (uppercase; implicit AND between terms)
- Phrase search ("exact match")
- Grouping with parentheses
- Case-insensitive matching

Unsupported syntax (`-term`, `field:value`, wildcards) is stripped and the corrected query is shown to the user.

**Search Filters**: Applied on top of query:

- Language, modalities, study date range
- Study description, patient sex, patient age range
- Patient ID, labels, group access
- Created before/after and updated after timestamps (for subscriptions and labeling)
- Withdrawn reports are always excluded (not a user filter): every entry point filters on the mirrored `withdrawn` column, and a page built from a cached ranking checks it again

**Two modes**: A full-text search runs the single-table candidate query (up to `SEARCH_FTS_MAX_RESULTS` keyword hits ranked by `ts_rank` under each document's own text-search configuration) and returns exactly those hits, without calling the embedding service. A semantic search embeds the description and runs one HNSW scan under the same filters, capped at `SEARCH_HNSW_EF_SEARCH`, inside a transaction with `hnsw.iterative_scan = strict_order` when `SEARCH_SEMANTIC_ITERATIVE_SCAN` is on. Rankings are cached (`SEARCH_RANKING_CACHE_TIMEOUT_SECONDS`): keyword rankings whenever the cache is on, semantic lists only when the embedding succeeded as well. An embedding failure raises `SemanticSearchUnavailable` instead of returning a result; a query embedding is bounded by `EMBEDDINGS_QUERY_REQUEST_TIMEOUT_SECONDS`. Summaries are escaped in Python, because PostgreSQL drops only whole tag tokens from a headline and lets bare `<`, `>`, `&` and unfinished tags through; the highlight markers are control characters restored to `<em>` after escaping.

**Extraction retrieval**: Extraction jobs do not use the search page's ranking. The provider's `count()` and `retrieve()` select every report whose text matches the boolean query and the filters, unranked, ordered by report id and without the candidate cap, so a job covers the complete matching cohort. The only limit is `EXTRACTION_MAXIMUM_REPORTS_COUNT`; `count()` honours `Search.limit`, which callers set to one past that limit so an over-large cohort is refused without counting it in full.

**Text-search configurations**: reports are indexed with the PostgreSQL configuration for
their own language, so stemming matches the text — an English report stores "effusion" as
`effus`. Queries follow the same rule: with a language filter the search is restricted to
that language and built under its configuration; without one it is matched under every
configuration the known languages map to, one branch per configuration, so a filterless search still finds
stemmed terms in every language rather than only the ones a shared configuration happens
to agree with. Languages PostgreSQL has no dictionary for fall back to `simple`, which
does no stemming and therefore matches literally. An unset language filter is not confined
to subscriptions' "All" choice: the search form's language field is optional with no
explicit empty option, so a bookmarked or shared search URL missing `language=` — or the
search page's first, filter-less load — resolves the same way.

## Auto-Labeling

The `labels` app classifies reports against administrator-defined labels. It asks a decision model, not the LLM: `DecisionClient` posts the report and up to 64 questions to the System One endpoint in `DECISION_MODEL_URL`, and the answers are probabilities. Labeling is off while that setting is empty. Answers are checked before they are stored: a label request stores all of its answers or, when the report was rejected or cut or an answer is unusable, none. Gate answers are stored group by group, each just before that group's labels are asked, so a failure leaves the later groups for the next run and keeps what was stored before it. A `LabelGroup` has a Yes/No gate question; a report only gets the group's labels classified when the gate answers Yes. Each `Label` result is one of `PRESENT`, `LIKELY`, `POSSIBLE`, `ABSENT` or `UNMENTIONED`; the first three appear as badges and in the search filter. Each result keeps its five probabilities, each gate answer its P(yes), both with the name of the model. Work runs as `LabelingJob`/`LabelingTask` through the usual job/task pattern, either as a manual backfill from Django Admin or through the nightly `incremental_label_scan`, which labels reports updated since the `LabelingScanCheckpoint`. A result is stale when its label or report changed after it was generated.

## Worker Crash Recovery

A task left `IN_PROGRESS` by a killed worker is repaired by `radis.core.utils.recovery`: it is reset to `PENDING` and re-enqueued once its worker has sent no heartbeat for `ANALYSIS_STALLED_WORKER_GRACE_SECONDS`. The sweep runs on worker startup (`sweep_stale_tasks`) and periodically (`ANALYSIS_SWEEP_CRON`). A job whose preparation was interrupted is retried by the queue and starts preparation over, discarding half-created tasks. Embedding subjobs are plain queue jobs and rely on Procrastinate retries instead.
