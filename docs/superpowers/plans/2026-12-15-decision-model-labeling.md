# Decision Model Labeling Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Auto-labeling gets its gate answers and its five-bucket label answers from a decision model (D3 on vLLM) through a System One API, and no longer from the chat LLM.

**Architecture:** A small synchronous `httpx2` client in `radis/core/utils` posts questions to the endpoint behind its own rate-limit gate. A question module in `radis/labels/utils` builds the fixed wording and reads answers strictly. `label_report()` keeps its gate-then-label flow and stores each decision with its probabilities and model name.

**Tech Stack:** Django, PostgreSQL, Procrastinate, `httpx2` (already a dependency), pytest.

**Spec:** `docs/superpowers/specs/2026-11-26-decision-model-labeling-design.md`

## Global Constraints

- No LLM fallback and no switch between LLM and decision model.
- Nothing is stored from a request that was rejected, flagged as truncated, over the optional token limit, or missing or garbling any answer.
- Report text and response bodies never appear in `task.log`, exception messages, exception chains, or logs at WARNING and above.
- Question wording is fixed in code, in English, word for word as in the spec.
- Labeling tasks stay on the `llm` queue and the `llm_worker`.
- `DECISION_MODEL_URL` empty means labeling is off and RADIS still starts.
- Existing LLM results are neither changed nor marked stale.
- No test needs a real decision server.
- `AGENTS.md` code standards: 100 characters per line, comments explain why, no history in comments or docstrings.

## Review Focus

1. A report longer than the model's limit (HTTP 400): that report fails and is named in the task log without its text, the other reports of the task are labeled, and the task ends WARNING. (Task 5)
2. A 2xx answer that is not JSON, such as a proxy's HTML page: a clear error with no body text in the message or the traceback. (Task 2)
3. `Retry-After: 0` from a busy server: at least one second between attempts, not a busy loop. (Task 2)
4. Probabilities that are `NaN`, strings, booleans or outside [0, 1]: the request fails instead of storing a made-up bucket. (Task 3)
5. A job still queued when the URL is removed: its tasks end FAILURE with a message naming the setting, instead of hanging. (Task 6)

## Decisions made in this plan

These fill gaps the spec left open. Correct them before the build if you disagree.

- **`real` columns.** The spec's "about 20 bytes per row" needs 4-byte floats, and Django's `FloatField` is 8 bytes. A small `RealField` provides them.
- **Model name is `""` for LLM rows, not NULL.** Ruff's `DJ` rules, enabled here, forbid nullable text fields. The probability columns are nullable.
- **Fixed filter choices.** The admin's model filter offers "No model recorded (LLM)", the configured model, and "Another model". Listing distinct names would scan the whole results table on every page load.
- **A switched-off scan leaves the checkpoint alone,** so switching labeling on later covers the reports imported meanwhile.

## File Structure

| File | Responsibility |
|---|---|
| `radis/settings/base.py` | Decision settings and their validation; LLM labeling settings removed |
| `radis/core/utils/rate_limit.py` | Gate also understands a 429 that did not come from `openai` |
| `radis/core/utils/decision_client.py` (new) | HTTP exchange with a System One endpoint |
| `radis/labels/utils/questions.py` (new) | Builds questions, reads answers; no I/O |
| `radis/labels/fields.py` (new) | `RealField` |
| `radis/labels/models.py`, migration `0004` | New result columns |
| `radis/labels/labeling.py` | Flow: which questions to ask, what to store |
| `radis/labels/processors.py` | One client per task, shared by its threads |
| `radis/labels/tasks.py`, `admin.py`, templates | Switched-off behaviour, display, wording |
| `radis/labels/utils/prompts.py` | Deleted |

## Before Task 1

- [ ] Run `git fetch origin && git merge origin/main`. `main` has moved to Python 3.14 and added report withdrawal. As of 2026-12-15 neither changes `radis/labels`.
- [ ] Run `uv sync`, then rebuild and start the stack with `uv run cli compose-up -- --watch`.
- [ ] Run `uv run cli test -- radis/labels radis/core` and note the pass count. Expected: all pass.

Tests run inside the `web` container on a synced copy of the code. If a test that should fail passes, the copy is stale: check that the container has your edit before trusting any run.

---

### Task 1: Settings

**Files:**
- Modify: `radis/settings/base.py`, `example.env`
- Test: `radis/core/tests/test_decision_settings.py`

**Interfaces:**
- Produces, in settings: `DECISION_MODEL_URL: str`, `DECISION_MODEL_API_KEY: str`, `DECISION_MODEL: ModelSpec | None`, `DECISION_MODEL_REQUEST_TIMEOUT_SECONDS: float`, `DECISION_MODEL_MAX_INPUT_TOKENS: int | None`, `LABELING_GATE_YES_THRESHOLD: float`, `LABELING_LABEL_BATCH_SIZE: int`, `LABELING_CONCURRENCY_LIMIT: int`, and the `DECISION_MODEL_RATE_LIMIT_*` / `DECISION_MODEL_TRANSIENT_RETRY_*` constants below.

- [ ] **Step 1: Write the failing tests**

```python
import pytest
from django.core.exceptions import ImproperlyConfigured

from radis.settings.base import (
    _int_between,
    _open_unit_interval,
    _optional_env,
    _resolve_decision_model,
    _resolve_decision_model_url,
)

URL = "http://gpu:8000/v1/systemone"


def test_blank_url_switches_labeling_off(monkeypatch):
    monkeypatch.setenv("DECISION_MODEL_URL", "  ")
    monkeypatch.setenv("DECISION_MODEL", "vllm-sr/d3")
    assert _resolve_decision_model_url() == ""
    assert _resolve_decision_model("") is None


@pytest.mark.parametrize("url", ["gpu:8000/v1/systemone", "ftp://gpu/x", "http://"])
def test_unusable_url_is_a_boot_error(monkeypatch, url):
    monkeypatch.setenv("DECISION_MODEL_URL", url)
    with pytest.raises(ImproperlyConfigured, match="DECISION_MODEL_URL"):
        _resolve_decision_model_url()


def test_url_without_a_model_is_a_boot_error(monkeypatch):
    monkeypatch.setenv("DECISION_MODEL", "")
    with pytest.raises(ImproperlyConfigured, match="DECISION_MODEL"):
        _resolve_decision_model(URL)


def test_model_params_are_parsed(monkeypatch):
    monkeypatch.setenv("DECISION_MODEL", "vllm-sr/d3?seed=1")
    spec = _resolve_decision_model(URL)
    assert spec is not None
    assert (spec.model, spec.params) == ("vllm-sr/d3", {"seed": 1})


@pytest.mark.parametrize("param", ["model=x", "state=x", "state.a=1", "questions=x"])
def test_params_may_not_replace_request_fields(monkeypatch, param):
    monkeypatch.setenv("DECISION_MODEL", f"vllm-sr/d3?{param}")
    with pytest.raises(ImproperlyConfigured, match="DECISION_MODEL"):
        _resolve_decision_model(URL)


@pytest.mark.parametrize("raw", ["0", "65", "x"])
def test_batch_size_out_of_range_names_the_setting(monkeypatch, raw):
    monkeypatch.setenv("LABELING_LABEL_BATCH_SIZE", raw)
    with pytest.raises(ImproperlyConfigured, match="LABELING_LABEL_BATCH_SIZE"):
        _optional_env("LABELING_LABEL_BATCH_SIZE", _int_between(1, 64), 30)


@pytest.mark.parametrize("raw", ["0", "1", "nan", "-0.1"])
def test_threshold_must_lie_strictly_between_0_and_1(raw):
    with pytest.raises(ValueError):
        _open_unit_interval(raw)
```

- [ ] **Step 2: Run them**

Run: `uv run cli test -- radis/core/tests/test_decision_settings.py`
Expected: ImportError for `_int_between`.

- [ ] **Step 3: Implement in `radis/settings/base.py`**

  - `_int_between(low: int, high: int | None = None) -> Callable[[str], int]` returns a parser that raises `ValueError` outside the range. `_open_unit_interval(raw: str) -> float` and `_positive_float(raw: str) -> float` raise likewise. All three are passed to the existing `_optional_env`, which adds the variable name.
  - `_resolve_decision_model_url() -> str` strips the value and requires an `http` or `https` scheme and a host (`urllib.parse.urlsplit`).
  - `_resolve_decision_model(url: str) -> ModelSpec | None` returns `None` for an empty URL. Otherwise the model is required, and top-level params named `model`, `state` or `questions` are refused.
  - Values:

```python
DECISION_MODEL_RATE_LIMIT_BACKOFF_BASE_SECONDS = 2.0
DECISION_MODEL_RATE_LIMIT_BACKOFF_MAX_SECONDS = 120.0
DECISION_MODEL_RATE_LIMIT_HEADER_CEILING_SECONDS = 1800.0
DECISION_MODEL_RATE_LIMIT_MAX_WAIT_SECONDS = 300.0
DECISION_MODEL_TRANSIENT_RETRY_ATTEMPTS = 2
DECISION_MODEL_TRANSIENT_RETRY_BASE_SECONDS = 1.0
```

| Setting | Parser | Default |
|---|---|---|
| `DECISION_MODEL_REQUEST_TIMEOUT_SECONDS` | `_positive_float` | `60.0` |
| `DECISION_MODEL_MAX_INPUT_TOKENS` | `_int_between(1)` | `None` |
| `LABELING_GATE_YES_THRESHOLD` | `_open_unit_interval` | `0.5` |
| `LABELING_LABEL_BATCH_SIZE` | `_int_between(1, 64)` | `30` |
| `LABELING_GATE_BATCH_SIZE` (existing) | `_int_between(1, 64)` | `10` |
| `LABELING_CONCURRENCY_LIMIT` | `_int_between(1)` | `4` |

- [ ] **Step 4: Add the new variables to `example.env`** in the auto-labeling block, with the meanings from the spec's settings table. `DECISION_MODEL_URL=` stays empty, with a comment showing `http://host:8000/v1/systemone` and `vllm-sr/d3`.

- [ ] **Step 5: Run** `uv run cli test -- radis/core/tests/test_decision_settings.py radis/core/tests/test_llm_settings.py`. Expected: PASS.

- [ ] **Step 6: Commit** with message `Add settings for the labeling decision model`.

---

### Task 2: Decision client

**Files:**
- Create: `radis/core/utils/decision_client.py`
- Modify: `radis/core/utils/rate_limit.py`
- Test: `radis/core/tests/test_decision_client.py`, `radis/core/tests/test_rate_limit.py`

**Interfaces:**
- Consumes: Task 1 settings.
- Produces:
  - `rate_limit.UpstreamRateLimited(Exception)` with `retry_after: float | None`
  - `rate_limit.parse_retry_after_headers(headers: Mapping[str, str]) -> float | None`
  - `decision_client.DecisionModelError(Exception)`
  - `decision_client.Decision`, a frozen dataclass: `answers: Mapping[str, object]`, `input_tokens: int | None`, `state_truncated: bool`
  - `decision_client.DecisionClient()`: `model_name: str`, `decide(state: str, questions: dict[str, dict]) -> Decision`, `close()`, context manager
  - `decision_client.DECISION_GATE: RateLimitGate`
  - `decision_client._build_http_client() -> httpx2.Client`, the test seam, as in `embedding_client.py`

- [ ] **Step 1: Write the failing tests**

`test_rate_limit.py`, using the file's existing fake clock helpers:

```python
def test_gate_waits_out_an_upstream_rate_limit():
    # Raise UpstreamRateLimited(5.0) once, then return "ok".
    # Assert the result is "ok" and the gate slept 5.0 seconds.
```

`test_decision_client.py`. A fixture sets the URL to `http://gpu:8000/v1/systemone`, the model to `ModelSpec("vllm-sr/d3", {"seed": 1})` and the key to `"secret"`, resets `DECISION_GATE`, patches `time.sleep` in `rate_limit` to record waits, and installs an `httpx2.MockTransport` through `_build_http_client`. `QUESTIONS = {"gate:1": {"type": "noul", "instructions": "Chest?"}}`.

| Test | Server answers | Assert |
|---|---|---|
| `test_posts_the_request_and_returns_the_answers` | 200 with `answers`, `usage.input_tokens` 700 | body equals `{"seed": 1, "model": "vllm-sr/d3", "state": "report", "questions": QUESTIONS}`; header `Bearer secret`; `input_tokens == 700`; `state_truncated is False` |
| `test_no_auth_header_without_a_key` | 200 | no `authorization` header |
| `test_reads_state_truncated` | 200 with `state_truncated: true` | `state_truncated is True` |
| `test_rate_limit_is_waited_out` | 429 with `retry-after: 7`, then 200 | succeeds; a wait of 7 s |
| `test_retry_after_zero_still_waits_a_second` | 429 with `retry-after: 0`, then 200 | succeeds; a wait of at least 1 s |
| `test_rate_limit_without_header_backs_off` | 429, then 200 | succeeds; a wait of 2 s |
| `test_server_errors_are_retried` | 503, 503, 200 | succeeds after 3 requests |
| `test_gives_up_after_the_retries` | always 503 | `DecisionModelError` matching `HTTP 503`; 3 requests |
| `test_connection_errors_are_retried` | `httpx2.ConnectError`, then 200 | succeeds |
| `test_client_errors_are_not_retried` | 400 | `DecisionModelError` matching `HTTP 400`; 1 request |
| `test_answer_without_answers_is_not_retried` | 200 `{}` | `DecisionModelError`; 1 request |
| `test_unconfigured_client_names_the_setting` | none (URL `""`, model `None`) | `DecisionModelError` matching `DECISION_MODEL_URL` |

```python
@pytest.mark.parametrize(
    "response",
    [
        httpx2.Response(400, text="SECRET REPORT"),
        httpx2.Response(503, text="SECRET REPORT"),
        httpx2.Response(200, text="<html>SECRET REPORT</html>"),
        httpx2.Response(200, json={"error": "SECRET REPORT"}),
    ],
)
def test_errors_never_carry_the_response_body(install, caplog, response):
    install(lambda request: response)
    with pytest.raises(DecisionModelError) as excinfo:
        DecisionClient().decide("SECRET REPORT", QUESTIONS)
    shown = "".join(traceback.format_exception(excinfo.value))
    assert "SECRET REPORT" not in shown
    assert "SECRET REPORT" not in caplog.text
    assert excinfo.value.__context__ is None
```

- [ ] **Step 2: Run** `uv run cli test -- radis/core/tests/test_decision_client.py`. Expected: ImportError.

- [ ] **Step 3: Extend `rate_limit.py`**

  Move the header reading out of `_parse_retry_after` into `parse_retry_after_headers`. Both `run_through_gate` functions also catch `UpstreamRateLimited` and use its `retry_after`. Change the default `RateLimited` message to `"Rate limit exceeded the wait budget"`, since the gate now serves providers that are not LLMs.

- [ ] **Step 4: Implement `decision_client.py`**

  Start from the benchmark's `clients/system_one.py`. Nest the calls as `LLMClient.extract_data` does: gate around transient retries around one exchange. One exchange maps to:
  - 429: `UpstreamRateLimited(max(1.0, seconds))`, or `UpstreamRateLimited(None)` without a usable header.
  - `httpx2.TransportError` or 5xx: a private `_TransientDecisionError(DecisionModelError)`, passed as `retryable`.
  - Any other status outside 2xx, invalid JSON, or no `answers` mapping: `DecisionModelError`.

  Messages use only the status, the exception's class name and fixed wording, e.g. `"The decision endpoint answered HTTP 400."`. Raise outside the `except` block, so the original exception, which can hold the body, is not chained. Copy the params per request with `copy.deepcopy`.

- [ ] **Step 5: Run** `uv run cli test -- radis/core radis/pgsearch radis/chats`. Expected: PASS.

- [ ] **Step 6: Commit** with message `Add a System One decision client`.

---

### Task 3: Questions and answers

**Files:**
- Create: `radis/labels/utils/questions.py`
- Test: `radis/labels/tests/unit/test_questions.py`

**Interfaces:**
- Consumes: `BucketValue` from `radis/labels/utils/schemas.py`.
- Produces:
  - `gate_key(group) -> str` (`"gate:<id>"`), `label_key(label) -> str` (`"bucket:<id>"`)
  - `build_gate_questions(groups: Iterable[LabelGroup]) -> dict[str, dict]`
  - `build_label_questions(labels: Iterable[Label]) -> dict[str, dict]`
  - `read_gate(answers: Mapping[str, object], group: LabelGroup) -> float`
  - `read_bucket(answers: Mapping[str, object], label: Label) -> BucketAnswer`
  - `BucketAnswer`, a frozen dataclass: `value: BucketValue`, `probabilities: dict[BucketValue, float]`
  - `DecisionAnswerError(Exception)`, whose message names only the question id and the problem
  - `split_evenly[T](items: Sequence[T], max_size: int) -> list[Sequence[T]]`

- [ ] **Step 1: Write the failing tests**

```python
GROUP = SimpleNamespace(id=3, gate_question="  Is this a chest study?\n")
LABEL = SimpleNamespace(id=7, name="pneumonia", description="infection\nof the lung")


def _answers(**overrides):
    probabilities = {
        "PRESENT": 0.1, "LIKELY": 0.6, "POSSIBLE": 0.1, "ABSENT": 0.1, "UNMENTIONED": 0.1,
    } | overrides
    return {"bucket:7": {"choice": "ABSENT", "probabilities": probabilities, "confidence": 0.9}}


def test_gate_question():
    assert build_gate_questions([GROUP]) == {
        "gate:3": {"type": "noul", "instructions": "Is this a chest study?"}
    }


def test_label_question():
    question = build_label_questions([LABEL])["bucket:7"]
    assert question == {
        "type": "choice",
        "instructions": (
            'How strongly does the report support the finding "pneumonia"? '
            "Definition: infection of the lung"
        ),
        "criteria": {
            "PRESENT": "the report clearly states this is present",
            "LIKELY": "the report strongly suggests it, without stating it outright",
            "POSSIBLE": "the report leaves it as a possibility / cannot be excluded",
            "ABSENT": "the report explicitly states this is not present",
            "UNMENTIONED": "the report does not address this at all",
        },
    }
    assert list(question["criteria"]) == [bucket.value for bucket in BucketValue]


def test_highest_probability_wins_over_the_servers_choice():
    answer = read_bucket(_answers(), LABEL)
    assert answer.value == BucketValue.LIKELY
    assert answer.probabilities[BucketValue.LIKELY] == 0.6


def test_tie_goes_to_the_earlier_bucket():
    assert read_bucket(_answers(POSSIBLE=0.6), LABEL).value == BucketValue.LIKELY


@pytest.mark.parametrize("bad", [None, "0.6", True, float("nan"), -0.1, 1.1])
def test_unusable_probability_raises(bad):
    with pytest.raises(DecisionAnswerError, match="bucket:7"):
        read_bucket(_answers(LIKELY=bad), LABEL)


def test_all_equal_probabilities_are_no_decision():
    with pytest.raises(DecisionAnswerError):
        read_bucket(_answers(LIKELY=0.1), LABEL)


@pytest.mark.parametrize(
    "answers", [{}, {"bucket:7": None}, {"bucket:7": {"probabilities": {"PRESENT": 1.0}}}]
)
def test_missing_or_incomplete_answer_raises(answers):
    with pytest.raises(DecisionAnswerError):
        read_bucket(answers, LABEL)


def test_read_gate():
    assert read_gate({"gate:3": {"noul": 0.5}}, GROUP) == 0.5


@pytest.mark.parametrize(
    "answers", [{}, {"gate:3": {}}, {"gate:3": {"noul": True}}, {"gate:3": {"noul": 1.5}}]
)
def test_unusable_gate_raises(answers):
    with pytest.raises(DecisionAnswerError, match="gate:3"):
        read_gate(answers, GROUP)


@pytest.mark.parametrize(("count", "sizes"), [(0, []), (30, [30]), (31, [16, 15]), (61, [21, 20, 20])])
def test_split_evenly(count, sizes):
    chunks = split_evenly(range(count), 30)
    assert [len(chunk) for chunk in chunks] == sizes
    assert [item for chunk in chunks for item in chunk] == list(range(count))
```

- [ ] **Step 2: Run** `uv run cli test -- radis/labels/tests/unit/test_questions.py`. Expected: ImportError.
- [ ] **Step 3: Implement `questions.py`.** Build the criteria by walking `BucketValue`. One helper turns a raw value into a probability and rejects everything in the parametrized list.
- [ ] **Step 4: Run the same command.** Expected: PASS.
- [ ] **Step 5: Commit** with message `Build and read decision model questions for labeling`.

---

### Task 4: Result columns and admin

**Files:**
- Create: `radis/labels/fields.py`, `radis/labels/migrations/0004_decision_model_results.py`
- Modify: `radis/labels/models.py`, `radis/labels/admin.py`
- Test: `radis/labels/tests/test_models.py`, `radis/labels/tests/test_admin.py`

**Interfaces:**
- Produces:
  - `LabelResult`: `p_present`, `p_likely`, `p_possible`, `p_absent`, `p_unmentioned` (`RealField(null=True, blank=True)`)
  - `GateAnswer`: `p_yes`, same type
  - Both: `decision_model = CharField(max_length=255, blank=True, default="")`

- [ ] **Step 1: Write the failing tests**

```python
@pytest.mark.django_db
def test_results_without_a_decision_model_keep_the_new_columns_empty():
    result = LabelResultFactory.create()
    gate = GateAnswerFactory.create()
    result.refresh_from_db()
    gate.refresh_from_db()
    assert (result.p_present, result.p_unmentioned, result.decision_model) == (None, None, "")
    assert (gate.p_yes, gate.decision_model) == (None, "")


@pytest.mark.django_db
def test_probabilities_are_stored_in_four_bytes():
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_name = 'labels_labelresult' AND column_name LIKE 'p\\_%%'"
        )
        assert cursor.fetchall() == [("real",)] * 5
```

  In `test_admin.py`, add `test_result_admin_filters_by_decision_model`, parametrized over both admins. Create one row with model `""`, one with `"vllm-sr/d3"` and one with `"old-model"`, with `settings.DECISION_MODEL = ModelSpec("vllm-sr/d3")`. Assert that `?decision_model=none`, `current` and `other` each list exactly the matching row. With `DECISION_MODEL = None`, assert that the page loads and "current" is not offered.

- [ ] **Step 2: Run** `uv run cli test -- radis/labels/tests/test_models.py radis/labels/tests/test_admin.py`. Expected: the new tests fail with AttributeError.
- [ ] **Step 3: Implement.** `RealField(models.FloatField)` overrides `db_type` to return `"real"`. Generate the migration with `docker compose ... exec web ./manage.py makemigrations labels -n decision_model_results` and copy it out of the container. It must only contain `AddField` operations.
- [ ] **Step 4: Extend both admins.** Add `decision_model` to `list_display`. Add `DecisionModelFilter(admin.SimpleListFilter)` with `parameter_name = "decision_model"` and the three fixed choices. The read-only detail pages show the new fields without further work.
- [ ] **Step 5: Run the same tests**, then `docker compose ... exec web ./manage.py makemigrations --check --dry-run`. Expected: PASS, and "No changes detected".
- [ ] **Step 6: Commit** with message `Store probabilities and model name with labeling results`.

---

### Task 5: Label with the decision model

**Files:**
- Modify: `radis/labels/labeling.py`, `radis/labels/processors.py`, `radis/labels/apps.py`, `radis/labels/utils/schemas.py`, `radis/settings/base.py`, `example.env`
- Delete: `radis/labels/utils/prompts.py`, `radis/labels/tests/unit/test_prompts.py`, `radis/labels/tests/unit/test_checks.py`
- Test: `radis/labels/tests/{conftest,helpers,test_labeling,test_labeling_integration,test_processor}.py`, `radis/labels/tests/unit/test_schemas.py`, `radis/core/tests/{test_llm_settings,test_llm_client}.py`

**Interfaces:**
- Consumes: everything from Tasks 1 to 4.
- Produces: `label_report(report_id: int, client: DecisionClient) -> None`

- [ ] **Step 1: Replace the test doubles**

  - `conftest.py`: an autouse fixture sets `DECISION_MODEL_URL = "http://gpu:8000/v1/systemone"`, `DECISION_MODEL = ModelSpec("test-model")` and `DECISION_MODEL_MAX_INPUT_TOKENS = None`, and resets `DECISION_GATE`.
  - `helpers.py`: `FakeDecisionClient(gates: dict[int, float] | None = None, buckets: dict[int, str] | None = None, *, input_tokens: int | None = None, state_truncated: bool = False)`, keyed by group and label id. `model_name` is `"test-model"`. `decide()` gives the wanted bucket 0.9 and the others 0.025, and records the question ids of each call in `gate_calls` and `label_calls`.

- [ ] **Step 2: Convert `test_labeling.py`** to pass the fake as the second argument. Every existing scenario and its stored-value assertions stay. `test_groups_sharing_a_gate_question…` becomes: both groups are asked, in one request, and each stores its own answer.

- [ ] **Step 3: Add the new tests**

```python
@pytest.mark.django_db
@pytest.mark.parametrize(("p_yes", "value"), [(0.5, "YES"), (0.49, "NO")])
def test_gate_threshold_and_stored_probability(p_yes, value):
    report = ReportFactory.create(body="lungs clear")
    label = LabelFactory.create()
    client = FakeDecisionClient({label.group_id: p_yes}, {label.pk: "ABSENT"})
    label_report(report.pk, client)
    gate = GateAnswer.objects.get(report=report)
    assert (gate.value, gate.decision_model) == (value, "test-model")
    assert gate.p_yes == pytest.approx(p_yes)


@pytest.mark.django_db
def test_result_stores_bucket_probabilities_and_model_together():
    report = ReportFactory.create(body="lungs clear")
    label = LabelFactory.create()
    label_report(report.pk, FakeDecisionClient({label.group_id: 0.9}, {label.pk: "LIKELY"}))
    result = LabelResult.objects.get(report=report, label=label)
    assert (result.value, result.decision_model) == ("LIKELY", "test-model")
    assert result.p_likely == pytest.approx(0.9)
    assert result.p_present == pytest.approx(0.025)
```

| Test | Setup | Assert |
|---|---|---|
| `test_large_group_is_split` | `LABELING_LABEL_BATCH_SIZE=2`, 3 labels | `label_calls` sizes `[2, 1]`; 3 results |
| `test_truncated_answer_stores_nothing` | `state_truncated=True` | `DecisionModelError`; no gates, no results |
| `test_token_limit_stores_nothing` | limit 16384; `input_tokens` 16384 and `None` | `DecisionModelError`; nothing stored |
| `test_large_token_sum_passes_without_a_limit` | no limit; `input_tokens=20700` | results stored |
| `test_one_bad_answer_stores_nothing_from_its_request` | 2 labels, only one answered | `DecisionAnswerError`; no results; the gate is kept |
| `test_earlier_requests_are_kept` | batch size 1, the second label unanswered | raises; the first label's result is stored |

- [ ] **Step 4: Convert `test_labeling_integration.py`** to the real `DecisionClient` over an `httpx2.MockTransport`. Keep the three scenarios and assert the exact request bodies, with `state` equal to the report body. Add:

```python
@pytest.mark.django_db(transaction=True)
def test_a_report_that_is_too_long_fails_alone(install_transport):
    # The handler answers 400 with text "SECRET" when state == "too long", else valid answers.
    # A task holds one such report and one normal report, run through LabelingTaskProcessor.
    # Assert: status WARNING; message "1 of 2 reports failed to label.";
    # the log names the long report and contains "HTTP 400";
    # neither "SECRET" nor "too long" is in the log; the normal report has its result.
```

- [ ] **Step 5: Run** `uv run cli test -- radis/labels`. Expected: failures, since `label_report()` takes one argument.

- [ ] **Step 6: Rewrite `label_report()`**

  Staleness rules, gate storing and the YES-to-NO deletion stay as they are. One helper sends a request and raises `DecisionModelError` when `state_truncated` is true, or when a limit is set and `input_tokens` is `None` or at least the limit. Gates go out in `batched(..., LABELING_GATE_BATCH_SIZE)`, labels in `split_evenly(..., LABELING_LABEL_BATCH_SIZE)`. Read every answer of a request before writing any. Write value, probabilities and `client.model_name` in one `update_or_create`, all rows of a request in one `transaction.atomic()`.

- [ ] **Step 7: Update the processor.** `process_task` opens one `DecisionClient` with `with`, around the thread pool, and passes it to `_safe_label(report_id, client)`. The pool uses `LABELING_CONCURRENCY_LIMIT`. Adjust the `label_report` stand-ins in `test_processor.py` to two arguments.

- [ ] **Step 8: Remove the LLM path**

  - Settings: `LABELING_SYSTEM_PROMPT`, `LABELING_GATE_SYSTEM_PROMPT`, both default prompts, `LABELING_LLM_CONCURRENCY_LIMIT`, and `"labeling"` in `LLM_FEATURES`.
  - `example.env`: the same variables and `LLM_LABELING_MODEL`.
  - `apps.py`: the `labels.E001` check. `schemas.py`: both schema builders and `gate_field_name`, with their tests.
  - `test_llm_settings.py` and `test_llm_client.py` use `labeling` as an example feature; use `extractions` or `subscriptions` instead.

- [ ] **Step 9: Run** `uv run cli test -- radis/labels radis/core` and `uv run cli lint`. Expected: PASS. Then run `grep -rnE "LLM_LABELING|LABELING_(GATE_)?SYSTEM_PROMPT|LABELING_LLM|E001|gate_field_name" radis example.env`. Expected: no output.

- [ ] **Step 10: Commit** with message `Label reports with the decision model instead of the LLM`.

---

### Task 6: Labeling switched off, and admin wording

**Files:**
- Modify: `radis/labels/tasks.py`, `radis/labels/admin.py`, `radis/labels/models.py` (comments), `radis/labels/templates/admin/labels/{mark_stale,definition_change}_confirmation.html`
- Test: `radis/labels/tests/{test_scan,test_admin,test_processor}.py`

**Interfaces:**
- Consumes: `settings.DECISION_MODEL_URL`; empty means off.

- [ ] **Step 1: Write the failing tests**, each with `settings.DECISION_MODEL_URL = ""` and `settings.DECISION_MODEL = None`:

| Test | Assert |
|---|---|
| `test_scan_does_nothing_when_labeling_is_off` | with a checkpoint one hour old, an active label and a new report: no job, checkpoint unchanged |
| `test_scan_creates_no_checkpoint_when_labeling_is_off` | no `LabelingScanCheckpoint` row |
| `test_run_backfill_refuses_when_labeling_is_off` | 302; no `LabelingJob`; an error message containing `DECISION_MODEL_URL` |
| `test_queued_task_fails_clearly_when_labeling_is_off` | task status FAILURE; `task.message` contains `DECISION_MODEL_URL` |

- [ ] **Step 2: Run** `uv run cli test -- radis/labels`. Expected: the scan and backfill tests fail. The queued-task test may already pass through the client's own error.
- [ ] **Step 3: Implement.** The scan returns before it touches the checkpoint and logs at INFO. `run_backfill_view` refuses before it creates the job, with "Labeling is switched off: DECISION_MODEL_URL is not set."
- [ ] **Step 4: Replace LLM and prompt wording** in `admin.py`, `models.py` and the two templates with "decision model" and "request". Keep the statement of roughly one request per affected report. Remove the claims that a label's name is a schema field key. Check with `grep -rniE "llm|prompt|schema" radis/labels --include=*.py --include=*.html`: only mentions of the `llm` queue, of rows the LLM produced, and unrelated schema code may remain.
- [ ] **Step 5: Run** `uv run cli test -- radis/labels`. Expected: PASS.
- [ ] **Step 6: Commit** with message `Switch labeling off when no decision endpoint is configured`.

---

### Task 7: Documentation

**Files:**
- Modify: `AGENTS.md`, `KNOWLEDGE.md`, `README.md`, `docs/index.md`, `docs/dev-docs/architecture.md`, `docs/dev-docs/contributing.md`, `docs/user-docs/admin-guide.md`, `docs/user-docs/user-guide.md`

- [ ] **Step 1: Update the admin guide**

  - Auto-Labeling: the decision model answers gates and labels; the new settings; `LLM_LABELING_MODEL` and the prompt settings are gone.
  - Server: any System One endpoint that rejects an over-long report, flags it with `state_truncated`, or is covered by `DECISION_MODEL_MAX_INPUT_TOKENS`, which stays empty for D3. Example: `vllm/vllm-openai:v0.33.0` with `--model=vllm-sr/d3`, next to the chat LLM's server. The URL is the decide endpoint itself, not a base URL.
  - Upgrade notes: set `DECISION_MODEL_URL` and `DECISION_MODEL`, otherwise labeling is off; rename `LABELING_LLM_CONCURRENCY_LIMIT` to `LABELING_CONCURRENCY_LIMIT`; LLM results stay until **Mark selected as stale** and a backfill; time a few hundred reports on staging first.
  - Not measured: the gate, real German reports, reports outside the labels' scope, and backfill speed.
  - Troubleshooting: `HTTP 400` in a task log usually means the report exceeds the server's `--max-model-len`. It fails again on every backfill, which then ends with Warning.

- [ ] **Step 2: Update the other files** where they say an LLM labels reports or name a removed setting. `AGENTS.md` also gets the new variables, the `radis.labels` description and a first check under "Labels Not Appearing": `DECISION_MODEL_URL` is set. `contributing.md` needs another example in place of `LLM_LABELING_MODEL`, and a note that labeling is off in development by default.
- [ ] **Step 3: Check** with `grep -rnE "LLM_LABELING|LABELING_(GATE_)?SYSTEM_PROMPT|LABELING_LLM|labels\.E001" . --include=*.md --exclude-dir=superpowers --exclude-dir=.venv --exclude-dir=node_modules`. Expected: only the upgrade note's old name.
- [ ] **Step 4: Run the full check:** `uv run cli lint && uv run cli test`. Expected: PASS.
- [ ] **Step 5: Commit** with message `Document labeling with a decision model`.

## After the build

Not part of the code, and needs a GPU server: start D3 on staging, set the two variables, time a few hundred German reports, and look at the stored probabilities before the production backfill.
