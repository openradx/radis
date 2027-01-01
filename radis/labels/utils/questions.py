"""The labeling decisions as System One questions, and the way back from the answers."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from radis.labels.models import Label, LabelGroup

from .schemas import BucketValue

# The wording, criteria included, is what the benchmark scored, so it is not configurable.
_BUCKET_CRITERIA = {
    BucketValue.PRESENT: "the report clearly states this is present",
    BucketValue.LIKELY: "the report strongly suggests it, without stating it outright",
    BucketValue.POSSIBLE: "the report leaves it as a possibility / cannot be excluded",
    BucketValue.ABSENT: "the report explicitly states this is not present",
    BucketValue.UNMENTIONED: "the report does not address this at all",
}


class DecisionAnswerError(Exception):
    """A question came back without a usable answer."""


@dataclass(frozen=True)
class BucketAnswer:
    value: BucketValue
    probabilities: dict[BucketValue, float]


def gate_key(group: LabelGroup) -> str:
    return f"gate:{group.id}"


def label_key(label: Label) -> str:
    return f"bucket:{label.id}"


def build_gate_questions(groups: Iterable[LabelGroup]) -> dict[str, dict]:
    return {
        gate_key(group): {"type": "noul", "instructions": group.gate_question.strip()}
        for group in groups
    }


def build_label_questions(labels: Iterable[Label]) -> dict[str, dict]:
    return {
        label_key(label): {
            "type": "choice",
            "instructions": (
                f'How strongly does the report support the finding "{label.name}"? '
                f"Definition: {' '.join(label.description.split())}"
            ),
            "criteria": {bucket.value: _BUCKET_CRITERIA[bucket] for bucket in BucketValue},
        }
        for label in labels
    }


def read_gate(answers: Mapping[str, object], group: LabelGroup) -> float:
    """P(yes) of the group's gate question."""
    key = gate_key(group)
    probability = _probability(_field(answers.get(key), "noul"))
    if probability is None:
        raise DecisionAnswerError(f"No usable answer to {key}.")
    return probability


def read_bucket(answers: Mapping[str, object], label: Label) -> BucketAnswer:
    """The most probable bucket; a tie at the top goes to the earlier one."""
    key = label_key(label)
    raw = _field(answers.get(key), "probabilities")
    probabilities: dict[BucketValue, float] = {}
    for bucket in BucketValue:
        probability = _probability(_field(raw, bucket.value))
        if probability is None:
            raise DecisionAnswerError(f"No usable answer to {key}.")
        probabilities[bucket] = probability
    if len(set(probabilities.values())) == 1:
        raise DecisionAnswerError(f"Undecided answer to {key}.")
    # max() keeps the first of equal values.
    value = max(BucketValue, key=probabilities.__getitem__)
    return BucketAnswer(value=value, probabilities=probabilities)


def split_evenly[T](items: Sequence[T], max_size: int) -> list[Sequence[T]]:
    """As few chunks of at most `max_size` as possible, their sizes differing by at most one."""
    count = -(-len(items) // max_size)
    chunks = []
    start = 0
    for index in range(count):
        size = len(items) // count + (index < len(items) % count)
        chunks.append(items[start : start + size])
        start += size
    return chunks


def _field(container: object, key: str) -> object:
    return container.get(key) if isinstance(container, Mapping) else None


def _probability(value: object) -> float | None:
    # bool is an int to Python, but a true/false is no probability. NaN fails the comparison.
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        return None
    return float(value)
