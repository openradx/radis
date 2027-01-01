import json
import time
import traceback
from collections.abc import Callable

import httpx2
import pytest

from radis.core.utils import decision_client, rate_limit
from radis.core.utils.decision_client import DecisionClient, DecisionModelError
from radis.core.utils.model_spec import ModelSpec
from radis.core.utils.rate_limit import RateLimitGate

QUESTIONS = {"gate:1": {"type": "noul", "instructions": "Chest?"}}
ANSWERS = {"gate:1": {"noul": 0.9}}


class Server:
    """Answers the client's requests in turn, repeating the last answer, and records them."""

    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []
        self.replies: list[Callable[[], httpx2.Response]] = []

    def reply(self, *replies: Callable[[], httpx2.Response]) -> None:
        self.replies = list(replies)

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self.replies[min(len(self.requests), len(self.replies)) - 1]()


def ok(**extra) -> Callable[[], httpx2.Response]:
    return lambda: httpx2.Response(200, json={"answers": ANSWERS, **extra})


def status(code: int, **kwargs) -> Callable[[], httpx2.Response]:
    return lambda: httpx2.Response(code, **kwargs)


@pytest.fixture
def waits(monkeypatch) -> list[float]:
    """Records every wait instead of sleeping; the gate's clock moves on by it."""
    slept: list[float] = []
    gate = RateLimitGate(
        base_seconds=2.0,
        backoff_max_seconds=120.0,
        header_ceiling_seconds=1800.0,
        now=lambda: time.monotonic() + sum(slept),
        sleep=slept.append,
    )
    monkeypatch.setattr(decision_client, "DECISION_GATE", gate)
    monkeypatch.setattr(rate_limit.time, "sleep", slept.append)
    return slept


@pytest.fixture
def server(monkeypatch, settings, waits) -> Server:
    settings.DECISION_MODEL_URL = "http://gpu:8000/v1/systemone"
    settings.DECISION_MODEL = ModelSpec("vllm-sr/d3", {"seed": 1})
    settings.DECISION_MODEL_API_KEY = "secret"
    server = Server()
    monkeypatch.setattr(
        decision_client,
        "_build_http_client",
        lambda: httpx2.Client(transport=httpx2.MockTransport(server.handle)),
    )
    return server


def decide() -> decision_client.Decision:
    with DecisionClient() as client:
        return client.decide("report", QUESTIONS)


def test_posts_the_request_and_returns_the_answers(server):
    server.reply(ok(usage={"input_tokens": 700}))

    decision = decide()

    [request] = server.requests
    assert str(request.url) == "http://gpu:8000/v1/systemone"
    assert request.headers["authorization"] == "Bearer secret"
    assert json.loads(request.content) == {
        "seed": 1,
        "model": "vllm-sr/d3",
        "state": "report",
        "questions": QUESTIONS,
    }
    assert decision.answers == ANSWERS
    assert decision.input_tokens == 700
    assert decision.state_truncated is False


def test_model_name_leaves_out_the_parameters(server):
    with DecisionClient() as client:
        assert client.model_name == "vllm-sr/d3"


def test_no_auth_header_without_a_key(server, settings):
    settings.DECISION_MODEL_API_KEY = ""
    server.reply(ok())
    decide()
    assert "authorization" not in server.requests[0].headers


def test_the_configured_timeout_applies(server, settings):
    settings.DECISION_MODEL_REQUEST_TIMEOUT_SECONDS = 12.5
    server.reply(ok())
    decide()
    assert server.requests[0].extensions["timeout"]["read"] == 12.5


@pytest.mark.parametrize(
    ("sent", "truncated"),
    [(True, True), (1, True), ("true", True), (False, False), (None, False)],
)
def test_reads_state_truncated(server, sent, truncated):
    server.reply(ok(state_truncated=sent))
    assert decide().state_truncated is truncated


def test_missing_token_count_is_none(server):
    server.reply(ok())
    assert decide().input_tokens is None


def test_rate_limit_is_waited_out(server, waits):
    server.reply(status(429, headers={"retry-after": "7"}), ok())
    assert decide().answers == ANSWERS
    assert waits == [pytest.approx(7, abs=0.5)]


def test_retry_after_zero_still_waits_a_second(server, waits):
    server.reply(status(429, headers={"retry-after": "0"}), ok())
    assert decide().answers == ANSWERS
    assert waits == [pytest.approx(1, abs=0.5)]


def test_rate_limit_without_header_backs_off(server, waits):
    server.reply(status(429), ok())
    assert decide().answers == ANSWERS
    assert waits == [pytest.approx(2, abs=0.5)]


def test_server_errors_are_retried(server, waits):
    server.reply(status(503), status(503), ok())
    assert decide().answers == ANSWERS
    assert len(server.requests) == 3
    assert waits == [1.0, 2.0]


def test_gives_up_after_the_retries(server):
    server.reply(status(503))
    with pytest.raises(DecisionModelError, match="HTTP 503"):
        decide()
    assert len(server.requests) == 3


def test_connection_errors_are_retried(server):
    def refuse() -> httpx2.Response:
        raise httpx2.ConnectError("refused")

    server.reply(refuse, ok())
    assert decide().answers == ANSWERS


def test_client_errors_are_not_retried(server):
    server.reply(status(400))
    with pytest.raises(DecisionModelError, match="HTTP 400"):
        decide()
    assert len(server.requests) == 1


def test_answer_without_answers_is_not_retried(server):
    server.reply(status(200, json={}))
    with pytest.raises(DecisionModelError, match="answers"):
        decide()
    assert len(server.requests) == 1


@pytest.mark.parametrize(
    "reply",
    [
        status(400, text="SECRET REPORT"),
        status(503, text="SECRET REPORT"),
        status(200, text="<html>SECRET REPORT</html>"),
        status(200, json={"error": "SECRET REPORT"}),
    ],
    ids=["400", "503", "not-json", "no-answers"],
)
def test_errors_never_carry_the_response_body(server, caplog, reply):
    server.reply(reply)
    with pytest.raises(DecisionModelError) as excinfo:
        decide()
    assert "SECRET REPORT" not in "".join(traceback.format_exception(excinfo.value))
    assert "SECRET REPORT" not in caplog.text
    assert excinfo.value.__context__ is None


def test_unconfigured_client_names_the_setting(settings):
    settings.DECISION_MODEL_URL = ""
    settings.DECISION_MODEL = None
    with pytest.raises(DecisionModelError, match="DECISION_MODEL_URL"):
        DecisionClient()
