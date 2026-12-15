"""Client for a System One decision endpoint: one round trip answers every question."""

import copy
from collections.abc import Mapping
from dataclasses import dataclass
from types import TracebackType
from typing import Self

import httpx2
from django.conf import settings

from radis.core.utils.rate_limit import (
    RateLimitGate,
    UpstreamRateLimited,
    parse_retry_after_headers,
    run_through_gate,
    with_transient_retries,
)

# Process-global so every caller in this worker process shares one backoff window, and
# separate from the LLM and embedding gates: a 429 from one provider must not pause another.
DECISION_GATE = RateLimitGate(
    base_seconds=settings.DECISION_MODEL_RATE_LIMIT_BACKOFF_BASE_SECONDS,
    backoff_max_seconds=settings.DECISION_MODEL_RATE_LIMIT_BACKOFF_MAX_SECONDS,
    header_ceiling_seconds=settings.DECISION_MODEL_RATE_LIMIT_HEADER_CEILING_SECONDS,
)

# A server answering "Retry-After: 0" must not turn the wait into a busy loop.
_MIN_RATE_LIMIT_WAIT_SECONDS = 1.0


class DecisionModelError(Exception):
    """The decision endpoint did not return a decision.

    The message holds the HTTP status and our own wording only: a response body can echo
    the report.
    """


class _TransientDecisionError(DecisionModelError):
    """A failure worth a local retry: the connection, a timeout or a 5xx."""


@dataclass(frozen=True)
class Decision:
    answers: Mapping[str, object]
    input_tokens: int | None  # None when the server does not report it
    state_truncated: bool


def _build_http_client() -> httpx2.Client:
    """Indirection so tests can swap in an httpx2.MockTransport."""
    return httpx2.Client()


class DecisionClient:
    """Holds one connection pool; safe to share between threads."""

    def __init__(self) -> None:
        spec = settings.DECISION_MODEL
        if not settings.DECISION_MODEL_URL or spec is None:
            raise DecisionModelError(
                "DECISION_MODEL_URL is not set, so no decision model is available."
            )
        self.model_name: str = spec.model
        self._params = spec.params
        self._url = settings.DECISION_MODEL_URL
        self._timeout = settings.DECISION_MODEL_REQUEST_TIMEOUT_SECONDS
        self._headers = {}
        if settings.DECISION_MODEL_API_KEY:
            self._headers["Authorization"] = f"Bearer {settings.DECISION_MODEL_API_KEY}"
        self._http = _build_http_client()

    def decide(self, state: str, questions: dict[str, dict]) -> Decision:
        """Ask `questions` about `state` in one request."""
        body = {
            **copy.deepcopy(self._params),
            "model": self.model_name,
            "state": state,
            "questions": questions,
        }
        return run_through_gate(
            DECISION_GATE,
            settings.DECISION_MODEL_RATE_LIMIT_MAX_WAIT_SECONDS,
            lambda: with_transient_retries(
                lambda: self._decide(body),
                settings.DECISION_MODEL_TRANSIENT_RETRY_ATTEMPTS,
                settings.DECISION_MODEL_TRANSIENT_RETRY_BASE_SECONDS,
                retryable=(_TransientDecisionError,),
            ),
        )

    def _decide(self, body: dict) -> Decision:
        # Errors are raised outside the except blocks: the original exception can quote the
        # body and would otherwise be chained to ours.
        response = None
        failure = ""
        try:
            response = self._http.post(
                self._url, json=body, headers=self._headers, timeout=self._timeout
            )
        except httpx2.RequestError as err:
            failure = type(err).__name__
        if response is None:
            raise _TransientDecisionError(f"The decision endpoint is unreachable ({failure}).")

        status = response.status_code
        if status == 429:
            retry_after = parse_retry_after_headers(response.headers)
            if retry_after is not None:
                retry_after = max(_MIN_RATE_LIMIT_WAIT_SECONDS, retry_after)
            raise UpstreamRateLimited(retry_after)
        if status >= 500:
            raise _TransientDecisionError(f"The decision endpoint answered HTTP {status}.")
        if not response.is_success:
            raise DecisionModelError(f"The decision endpoint answered HTTP {status}.")

        decision = _read_decision(response)
        if decision is None:
            raise DecisionModelError(
                f"The decision endpoint answered HTTP {status} without an 'answers' object."
            )
        return decision

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


def _read_decision(response: httpx2.Response) -> Decision | None:
    try:
        data = response.json()
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("answers"), dict):
        return None
    usage = data.get("usage")
    tokens = usage.get("input_tokens") if isinstance(usage, dict) else None
    # bool is an int to Python, but a true/false is no count.
    counted = isinstance(tokens, int) and not isinstance(tokens, bool)
    return Decision(
        answers=data["answers"],
        input_tokens=tokens if counted else None,
        # Any other value counts as cut, so an unexpected one never passes for a whole report.
        state_truncated=data.get("state_truncated") not in (None, False),
    )
