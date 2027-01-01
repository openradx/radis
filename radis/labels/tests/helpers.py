"""Test doubles for the decision model used by ``label_report``."""

from collections.abc import Mapping

from radis.core.utils.decision_client import Decision, DecisionClient
from radis.labels.utils.schemas import BucketValue


def answer_questions(
    questions: Mapping[str, dict],
    gates: Mapping[int, float],
    buckets: Mapping[int, str],
) -> dict[str, object]:
    """The answers of a decision endpoint: gates by group id, buckets by label id. A question
    about anything else stays unanswered."""
    answers: dict[str, object] = {}
    for key in questions:
        kind, _, raw_id = key.partition(":")
        pk = int(raw_id)
        if kind == "gate" and pk in gates:
            answers[key] = {"noul": gates[pk]}
        elif kind == "bucket" and pk in buckets:
            answers[key] = {
                "probabilities": {
                    bucket.value: 0.9 if bucket == buckets[pk] else 0.025 for bucket in BucketValue
                }
            }
    return answers


class FakeDecisionClient(DecisionClient):
    """Replaces ``DecisionClient`` and records the question ids of each request."""

    def __init__(
        self,
        gates: Mapping[int, float] | None = None,
        buckets: Mapping[int, str] | None = None,
        *,
        input_tokens: int | None = None,
        state_truncated: bool = False,
    ) -> None:
        # Skips the base constructor, which would open a connection pool.
        self.model_name = "test-model"
        self.gates = gates or {}
        self.buckets = buckets or {}
        self.input_tokens = input_tokens
        self.state_truncated = state_truncated
        self.gate_calls: list[list[str]] = []
        self.label_calls: list[list[str]] = []

    def decide(self, state: str, questions: dict[str, dict]) -> Decision:
        keys = list(questions)
        calls = self.gate_calls if keys[0].startswith("gate:") else self.label_calls
        calls.append(keys)
        return Decision(
            answers=answer_questions(questions, self.gates, self.buckets),
            input_tokens=self.input_tokens,
            state_truncated=self.state_truncated,
        )
