"""Runs label_report with the real DecisionClient and only the network replaced, pinning the
requests on the wire and the gate→label flow."""

import json

import httpx2
import pytest

from radis.core.models import AnalysisTask
from radis.core.utils import decision_client
from radis.core.utils.decision_client import DecisionClient
from radis.labels.factories import (
    LabelFactory,
    LabelGroupFactory,
    LabelingJobFactory,
    LabelingTaskFactory,
)
from radis.labels.labeling import label_report
from radis.labels.models import GateAnswer, LabelingJob, LabelResult
from radis.labels.processors import LabelingTaskProcessor
from radis.labels.tests.helpers import answer_questions
from radis.labels.utils.questions import build_gate_questions, build_label_questions
from radis.reports.factories import ReportFactory


class Endpoint:
    """A decision endpoint that answers from `gates` and `buckets` and records the bodies."""

    def __init__(self) -> None:
        self.gates: dict[int, float] = {}
        self.buckets: dict[int, str] = {}
        self.too_long: str | None = None  # a report the server rejects
        self.bodies: list[dict] = []

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        if body["state"] == self.too_long:
            return httpx2.Response(400, text=f"SECRET {body['state']}")
        answers = answer_questions(body["questions"], self.gates, self.buckets)
        return httpx2.Response(200, json={"answers": answers})


@pytest.fixture
def endpoint(monkeypatch) -> Endpoint:
    endpoint = Endpoint()
    monkeypatch.setattr(
        decision_client,
        "_build_http_client",
        lambda: httpx2.Client(transport=httpx2.MockTransport(endpoint.handle)),
    )
    return endpoint


@pytest.mark.django_db
def test_gate_then_labels_persist_results(endpoint):
    report = ReportFactory.create(body="CT thorax: dense consolidation in the right lower lobe.")
    group = LabelGroupFactory.create(name="Chest")
    present = LabelFactory.create(group=group, name="pneumonia")
    absent = LabelFactory.create(group=group, name="pneumothorax")
    endpoint.gates = {group.pk: 0.9}
    endpoint.buckets = {present.pk: "PRESENT", absent.pk: "ABSENT"}

    with DecisionClient() as client:
        label_report(report.pk, client)

    assert GateAnswer.objects.get(report=report, label_group=group).value == GateAnswer.Value.YES
    assert LabelResult.objects.get(report=report, label=present).value == LabelResult.Value.PRESENT
    assert LabelResult.objects.get(report=report, label=absent).value == LabelResult.Value.ABSENT
    assert len(endpoint.bodies) == 2


@pytest.mark.django_db
def test_requests_carry_the_report_and_the_built_questions(endpoint):
    report = ReportFactory.create(body="MRI head: no acute infarct.")
    group = LabelGroupFactory.create(name="Neuro", gate_question="Is this a head study?")
    label = LabelFactory.create(
        group=group, name="ischemic stroke", description="acute or chronic infarction"
    )
    endpoint.gates = {group.pk: 0.9}
    endpoint.buckets = {label.pk: "ABSENT"}

    with DecisionClient() as client:
        label_report(report.pk, client)

    common = {"model": "test-model", "state": "MRI head: no acute infarct."}
    assert endpoint.bodies == [
        {**common, "questions": build_gate_questions([group])},
        {**common, "questions": build_label_questions([label])},
    ]


@pytest.mark.django_db
def test_gate_no_skips_label_classification(endpoint):
    report = ReportFactory.create(body="Abdomen ultrasound: unremarkable.")
    group = LabelGroupFactory.create(name="Chest")
    label = LabelFactory.create(group=group, name="pneumonia")
    endpoint.gates = {group.pk: 0.1}

    with DecisionClient() as client:
        label_report(report.pk, client)

    assert len(endpoint.bodies) == 1
    assert GateAnswer.objects.get(report=report, label_group=group).value == GateAnswer.Value.NO
    assert not LabelResult.objects.filter(report=report, label=label).exists()


@pytest.mark.django_db(transaction=True)
def test_a_report_that_is_too_long_fails_alone(endpoint, caplog):
    label = LabelFactory.create()
    normal = ReportFactory.create(body="lungs clear")
    long = ReportFactory.create(body="far too long")
    endpoint.gates = {label.group_id: 0.9}
    endpoint.buckets = {label.pk: "ABSENT"}
    endpoint.too_long = "far too long"
    job = LabelingJobFactory.create(status=LabelingJob.Status.PENDING)
    task = LabelingTaskFactory.create(job=job, status=AnalysisTask.Status.PENDING)
    task.reports.add(normal, long)

    LabelingTaskProcessor(task).start()

    task.refresh_from_db()
    assert task.status == AnalysisTask.Status.WARNING
    assert task.message == "1 of 2 reports failed to label."
    assert f"Report {long.pk}: DecisionModelError" in task.log
    assert "HTTP 400" in task.log
    for text in (task.log, caplog.text):
        assert "SECRET" not in text
        assert "far too long" not in text
    assert LabelResult.objects.get(label=label).report == normal
