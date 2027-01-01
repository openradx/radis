from types import SimpleNamespace
from typing import Any

import pytest

from radis.labels.utils.questions import (
    DecisionAnswerError,
    build_gate_questions,
    build_label_questions,
    read_bucket,
    read_gate,
    split_evenly,
)
from radis.labels.utils.schemas import BucketValue

GROUP: Any = SimpleNamespace(id=3, gate_question="  Is this a chest study?\n")
LABEL: Any = SimpleNamespace(id=7, name="pneumonia", description="infection\nof the lung")


def _answers(**overrides):
    probabilities = {
        "PRESENT": 0.1,
        "LIKELY": 0.6,
        "POSSIBLE": 0.1,
        "ABSENT": 0.1,
        "UNMENTIONED": 0.1,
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


@pytest.mark.parametrize(
    ("count", "sizes"), [(0, []), (30, [30]), (31, [16, 15]), (61, [21, 20, 20])]
)
def test_split_evenly(count, sizes):
    chunks = split_evenly(range(count), 30)
    assert [len(chunk) for chunk in chunks] == sizes
    assert [item for chunk in chunks for item in chunk] == list(range(count))
