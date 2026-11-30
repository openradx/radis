# Label reports with the Clef decision model

Status: design, awaiting approval. Lines marked **(my call)** were decided by the author of
this document, not by the user, and are open to correction.

## Intent

RADIS auto-labeling asks a chat LLM two questions per report: a Yes/No gate per label group,
then a five-bucket classification per label. This change makes a decision model, Clef, answer
both, through a System One API. The LLM is no longer involved in labeling.

Why: the evaluation in `openradx/report-labeling-benchmark` (`results/README.md`) put RADIS's
own five-bucket question to Clef in the System One "choice" form and scored it against human
labels with RADIS's collapse rule (PRESENT, LIKELY, POSSIBLE = attached).

| | Clef, choice | LLM (Qwen3.8-27B, RADIS prompt) |
|---|---:|---:|
| Macro F1, CT-RATE (1,000 reports, 18 labels) | 0.928 | 0.924 |
| Macro F1, MIMIC-CXR (685 reports, 13 labels) | 0.789 | 0.780 |
| Median latency per report | 0.26 s | 1.73 s |

No significance test has been run, so the quality reading is "at least as good", not
"better". No answer was undecided in any run.

## Goals

- Every gate answer and every bucket that labeling stores comes from the decision model.
- The gate stays: a NO skips the group's labels for that report, exactly as today.
- The model is a configuration choice. Another decision model that speaks System One replaces
  Clef by changing the model name and URL, with no code change.
- Clef's input limit can never silently produce a label from a cut-off report.
- Each stored answer keeps the probabilities behind it and the name of the model that gave
  it, so close calls and the origin of a result can be inspected later.
- Everything that reads the stored decisions keeps working unchanged: staleness rules, scan
  and backfill jobs, badges, the search filter.

## Non-goals

- A fallback to the LLM, or a switch between the two. The user chose Clef only.
- An abstraction over "labelers". One System One client, called directly.
- Using the stored probabilities anywhere: no re-thresholding of stored gate answers, no
  confidence in badges or search. They are stored and shown read-only in the admin.
- The noul (yes/no) form for labels. Labels use the choice form, which is what scored best.
- The label lab from `spike/jev-label-lab`. Only its client and question wording are reused.
- Serving Clef. RADIS ships no inference server; the operator runs one (the benchmark repo's
  `serving/Dockerfile.vllm-jev` is a working example).
- A new queue or worker. Labeling tasks stay on the `llm` queue and the `llm_worker`
  **(my call)**: renaming a queue is a deployment change with no benefit here.

## Anti-goals

- A label or gate answer stored from a report the server truncated.
- A missing, malformed or undecided answer stored as if it were a decision.
- Report text or response bodies in `task.log`, exception messages or WARNING-level logs.

## What was measured, and what was not

The builder and the reader of the docs should know where this design leaves the evaluated
setup. None of these block the work; they are recorded so nobody quotes the benchmark for
them.

- **The gate was not measured.** The benchmark asked no gate. It did compare the noul and
  choice forms on label questions; the user decided the gate is asked as a noul.
- **Out-of-scope reports were not measured.** Both datasets put chest labels to chest reports.
- **Both datasets are English; the reports in the user's archive are German.** The questions
  are asked in English as measured, over a German report. Quality on German reports is
  unmeasured for Clef and for the LLM alike.
- **Clef scores all questions of a request jointly**, so an answer can depend on the other
  questions sent with it. The benchmark always sent a whole group (13 or 18 labels); RADIS
  sends only the labels that need an answer, which can be a single one.
- **Served by vllm-jev**, not the author's SGLang server; close decisions can differ.

## Constraints

Facts about the server, read from `mode-io/vllm-jev` at commit
`be75bc093af509161aca261a3ca7ce7d1bb96043` (`vllm_jev/clef.py`, `clef_export.py`), the commit
the benchmark pinned:

- Input limit of 16,384 tokens, fixed in the adapter. The questions are always kept whole;
  the report (`state`) loses tokens from its end. If the questions alone exceed the limit the
  request is rejected with an error.
- At most 64 questions per request.
- The response carries `usage.input_tokens`. This server does not set `state_truncated`;
  other System One servers do (Ollaya's native endpoint), and some reject an over-long report
  with a 422 instead of cutting it.
- The server refuses a request naming a model it has not loaded.
- A noul answer is `{"noul": <P(true)>}`. A choice answer is
  `{"choice": ..., "probabilities": {<option>: <p>, ...}, "confidence": ...}`.

Sizing, from the benchmark's averages (2,740 input tokens for 13 bucket questions including
the report): a bucket question costs at most about 200 tokens, a gate noul less. These are
estimates; RADIS label descriptions may be longer.

Project rules that apply: `AGENTS.md` code standards (comments explain why, no history in
comments, docs updated in the same PR), `httpx2` is already a dependency, tests run in the
container.

## Approaches

1. **Talk System One directly (chosen by the user, 2026-11-26).** A small client in
   `radis/core/utils`, `label_report()` rewritten to use it, the LLM labeling prompts and
   schemas deleted. Smallest change that reproduces what was measured. A future model that
   does not speak System One would need the client reworked.
2. **A labeler interface with Clef as its one implementation.** Would let the LLM or a
   non-System One model plug in later. Rejected: structure for a case the user ruled out,
   guessed from a single implementation.
3. **Merge the spike's label lab and build on it.** Rejected: about 2,800 lines of comparison
   UI nobody asked for; the benchmark repo has replaced its purpose.

## Design

### Decided by the user

- Clef labels reports instead of the LLM; the LLM labeling path is removed.
- The gate stays and is asked as a noul.
- Approach 1.
- The model must be replaceable by a better decision model later.
- The token limit must be handled safely (the worked example was 100 labels in 20 groups).

### The client

`radis/core/utils/decision_client.py`, synchronous, over `httpx2`. Start from
`radis/labels_lab/decision_client.py` on `spike/jev-label-lab` and from the hardened copy the
benchmark vendored (`clients/system_one.py` in `openradx/report-labeling-benchmark`).

- One method that matters: `decide(state, questions)` posts
  `{**model params, "model", "state", "questions"}` to `DECISION_MODEL_URL` and returns the
  `answers` mapping plus `usage.input_tokens` and `state_truncated` when present.
- A 2xx response without an `answers` mapping is an error and is not retried.
- 429 goes through a `RateLimitGate` of its own, separate from the LLM's and the embedding
  gate, so a rate limit on one provider does not pause another. Transient failures
  (connection errors, timeouts, 5xx) are retried locally. `radis/core/utils/rate_limit.py` is
  typed to `openai` exceptions today; how to make it serve an `httpx2` client is left to the
  builder. Its knobs are plain constants in settings, following the `EMBEDDINGS_RATE_LIMIT_*`
  and `EMBEDDINGS_TRANSIENT_RETRY_*` pattern **(my call)**.
- Errors carry the HTTP status and our own wording, never the response body, which can echo
  the report.
- The client holds one connection pool per `label_report` batch or process, not one
  connection per request; where the pool lives is left to the builder.

### The questions

Wording is the benchmark's, word for word, because that is what was scored
(`decision_questions.py` there). It is fixed in the code and not configurable (decided by the
user, 2026-11-26): the question sentence and the five criteria are constants, in English.
Administrators control label names, descriptions and gate questions, as today.

Gate, one question per group, id `gate:<group id>`:

```json
{"type": "noul", "instructions": "<group.gate_question, stripped>"}
```

Label, one question per label, id `bucket:<label id>`:

```json
{
  "type": "choice",
  "instructions": "How strongly does the report support the finding \"<name>\"? Definition: <description>",
  "criteria": {
    "PRESENT": "the report clearly states this is present",
    "LIKELY": "the report strongly suggests it, without stating it outright",
    "POSSIBLE": "the report leaves it as a possibility / cannot be excluded",
    "ABSENT": "the report explicitly states this is not present",
    "UNMENTIONED": "the report does not address this at all"
  }
}
```

The criteria are built by walking `BucketValue`, so their order cannot drift. Line breaks in
a description are collapsed to spaces, as today **(my call)**. `state` is the report body.

Ids are keyed by database id, so two groups with the same gate question each get their own
answer (today they share one).

### The flow in `label_report()`

The shape stays: gate first, then labels for groups whose gate is YES. Which gates and labels
need work is decided exactly as today (missing, or older than the definition or the report).

1. **Gate.** The groups needing a gate answer go out in requests of at most
   `LABELING_GATE_BATCH_SIZE` questions. `P >= LABELING_GATE_YES_THRESHOLD` is YES, otherwise
   NO. Storing the answer, and deleting the group's results on a YES to NO change, are
   unchanged.
2. **Labels.** For each group whose gate is YES, only the labels whose result is missing or
   stale are asked, in one request, and only their answers are stored (decided by the user,
   2026-11-26). Fresh results in the group are not touched. Because Clef scores a request
   jointly, a label asked alone or in a subset may get a different answer than it would
   inside the whole group; the user accepted that in exchange for unchanged results staying
   unchanged.
3. **Large groups.** More labels to ask than `LABELING_LABEL_BATCH_SIZE` are sent as
   several requests of roughly equal size.

Reading the answers **(my call, following the benchmark's rule)**:

- Bucket: the highest of the five probabilities. It is decided only if all five came back as
  numbers in [0, 1] and they are not all equal; a tie at the top goes to the earlier bucket
  in `BucketValue` order. The server's own `choice` field is not used.
- Gate: the `noul` value, a number in [0, 1].
- A question with no answer, an undecided bucket or an unusable noul raises. Nothing from
  that request is stored.

Truncation: a response with `state_truncated` true, or with
`usage.input_tokens >= DECISION_MODEL_MAX_INPUT_TOKENS`, raises, and nothing from that
request is stored. A request that fits exactly is treated as cut; that is accepted.

A report too long to fit fails again on every manual backfill, which then ends WARNING. The
user accepted this for now (2026-11-26); RADIS keeps no record of such reports. The task log
names them and the admin guide explains the cause.

A response carrying neither signal also raises **(my call)**: without one, RADIS cannot tell
whether the report was read whole. A replacement server must therefore report
`usage.input_tokens` or `state_truncated`; the admin guide states this as a requirement on
the endpoint.

Failures behave as LLM failures do today: `_safe_label` records the report in the task log,
the task ends WARNING or FAILURE, values stored by earlier requests for the same report stay,
and the missing ones are picked up by the next run because they are still missing or stale.

### What is stored (decided by the user, 2026-11-26)

One migration adds nullable columns; rows the LLM produced keep them empty.

| Model | Stays | Added |
|---|---|---|
| `LabelResult` | `value` (the bucket) | the five bucket probabilities; the model name |
| `GateAnswer` | `value` (YES/NO) | P(yes); the model name |

- The probabilities are plain number columns, not JSON **(my call)**: about 20 bytes per row
  instead of several times that, on the largest labeling table.
- The model name is the name the request was sent with (`DECISION_MODEL` without its
  parameters) **(my call)**.
- The server's `confidence` field is not stored: it is server-specific and is not the highest
  probability.
- A row is written with its bucket, probabilities and model together, so they always describe
  the same answer.
- The read-only admin pages for label results and gate answers show the new fields, and the
  model name is a list filter **(my call)**, which is how an administrator finds the results
  still produced by the LLM (model empty).
- Nothing else reads the new columns.
- Changing `DECISION_MODEL` or `LABELING_GATE_YES_THRESHOLD` marks nothing stale and
  recalculates nothing **(my call, following the user's decision on existing results)**: an
  administrator marks results stale and runs a backfill.

### When no decision endpoint is configured (decided by the user, 2026-11-26)

`DECISION_MODEL_URL` empty means labeling is off, as an empty `EMBEDDINGS_MODEL` means no
semantic search: RADIS starts normally, the periodic scan does nothing, and "Run backfill now" in the admin refuses
with a message saying why. Existing labels keep surfacing. This keeps installs and
development setups without a decision server working. A URL without a model fails startup
**(my call)**. A configured endpoint that is down or unreachable is not this case: requests
fail and the task ends WARNING or FAILURE, as with an LLM outage today.

### Existing results (decided by the user, 2026-11-26)

Results and gate answers the LLM produced are left as they are and are not marked stale.
They are replaced as reports or definitions change. To re-label everything with Clef, an
administrator selects the labels and groups, runs **Mark selected as stale**, and starts a
backfill; the admin guide says so in its upgrade notes.

### Settings

New, in `example.env` and documented:

| Variable | Meaning | Default |
|---|---|---|
| `DECISION_MODEL_URL` | The System One decide endpoint itself, e.g. `http://host:8000/v1/systemone`. Empty: labeling off | empty |
| `DECISION_MODEL_API_KEY` | Sent as bearer token when set | empty |
| `DECISION_MODEL` | Model, in the `model[?param=value&...]` form of the LLM settings; params are merged into the request body and may not be `model`, `state` or `questions` | none; required when the URL is set |
| `DECISION_MODEL_REQUEST_TIMEOUT_SECONDS` | Timeout of one request | `60` |
| `DECISION_MODEL_MAX_INPUT_TOKENS` | Input size at which a response counts as truncated | `16384` |
| `LABELING_GATE_YES_THRESHOLD` | P(yes) from which a gate is YES, in (0, 1) | `0.5` |
| `LABELING_LABEL_BATCH_SIZE` | Most label questions in one request, 1..64 | `30` |
| `LABELING_CONCURRENCY_LIMIT` | Reports labeled concurrently per task; replaces `LABELING_LLM_CONCURRENCY_LIMIT` | `4` |

`LABELING_GATE_BATCH_SIZE` stays (default `10`) and is limited to 1..64. The defaults of
`0.5` and `4` are the benchmark's cutoff and concurrency; `30` leaves about 10,000 tokens for
the report by the estimate above.

Removed: `LLM_LABELING_MODEL` (and `labeling` from `LLM_FEATURES`), `LABELING_SYSTEM_PROMPT`,
`LABELING_GATE_SYSTEM_PROMPT`, `LABELING_LLM_CONCURRENCY_LIMIT`, and the `labels.E001` check.

### Code that goes

`radis/labels/utils/prompts.py`, the two schema builders and `gate_field_name` in
`radis/labels/utils/schemas.py` (`BucketValue` and `GateValue` stay), the default prompts in
settings, and the test doubles that fake the chat client.

### Documentation, same PR

`AGENTS.md` (labels app description, environment variables, "Labels Not Appearing"),
`docs/user-docs/admin-guide.md` (Auto-Labeling, the LLM settings list, upgrade notes, and a
troubleshooting entry for truncated reports), `example.env`, `README.md`, `docs/index.md`,
`docs/dev-docs/architecture.md`, `docs/dev-docs/contributing.md`, `docs/user-docs/user-guide.md`,
and the admin confirmation templates that speak of LLM calls. The admin guide states the
limits under "What was measured, and what was not" in a sentence or two.

### Tests

- Client: against an `httpx2.MockTransport`; success, 429 with and without `Retry-After`,
  5xx retry, non-retryable 4xx, no `answers`, no body text in errors.
- Questions and answer reading: exact request bodies; argmax, ties, incomplete and all-equal
  probabilities, missing answers, threshold edges.
- `label_report()`: the existing behaviours (gate YES/NO, YES to NO deletion, staleness, fresh
  gate reuse) with a fake decision client; only stale or missing labels asked; batch splitting; truncation by
  either signal stores nothing; labeling off when unconfigured.
- No test, including the acceptance test, needs a real decision server.

## Left to the builder

- Making the rate-limit and retry helpers serve a non-`openai` client.
- Module layout inside `radis/labels` for question building and answer reading.
- Whether an unset model with a set URL is reported by `ImproperlyConfigured` or a system
  check.
- How the admin's backfill button and the scan report "labeling is off".
- Exact wording of docs, messages and log lines.
