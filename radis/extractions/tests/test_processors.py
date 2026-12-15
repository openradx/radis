from typing import cast
from unittest.mock import DEFAULT, MagicMock, patch

import pytest
from adit_radis_shared.accounts.factories import UserFactory
from django.utils import timezone
from pydantic import BaseModel

from radis.chats.utils.testing_helpers import create_openai_client_mock
from radis.core.models import AnalysisJob, AnalysisTask
from radis.extractions.factories import (
    ExtractionInstanceFactory,
    ExtractionJobFactory,
    ExtractionTaskFactory,
)
from radis.extractions.processors import ExtractionTaskProcessor
from radis.extractions.utils.testing_helpers import create_extraction_task
from radis.reports.models import Report


class Output(BaseModel):
    foo: str


@pytest.mark.django_db
def test_resumed_task_skips_already_processed_instances():
    user = UserFactory.create()
    job = ExtractionJobFactory.create(owner=user, status=AnalysisJob.Status.IN_PROGRESS)
    task = ExtractionTaskFactory.create(job=job, status=AnalysisTask.Status.IN_PROGRESS)
    ExtractionInstanceFactory.create(task=task, is_processed=True)
    todo = ExtractionInstanceFactory.create(task=task, is_processed=False)

    with patch("radis.extractions.processors.LLMClient"):
        processor = ExtractionTaskProcessor(task)

    with patch.object(processor, "process_instance") as mock_process_instance:
        processor.process_task(task)

    assert mock_process_instance.call_count == 1
    assert mock_process_instance.call_args[0][0] == todo


@pytest.mark.django_db
def test_process_task_skips_instances_of_withdrawn_reports(monkeypatch):
    task = ExtractionTaskFactory.create()
    live = ExtractionInstanceFactory.create(task=task, is_processed=False)
    withdrawn = ExtractionInstanceFactory.create(task=task, is_processed=False)
    Report.objects.filter(pk=withdrawn.report.pk).update(withdrawn_at=timezone.now())

    processed: list[int] = []
    monkeypatch.setattr(
        ExtractionTaskProcessor,
        "process_instance",
        lambda self, instance: processed.append(instance.pk),
    )
    ExtractionTaskProcessor(task).process_task(task)

    assert processed == [live.pk]


@pytest.mark.django_db(transaction=True)
def test_process_task_warns_about_skipped_withdrawn_reports():
    task = ExtractionTaskFactory.create()
    ExtractionInstanceFactory.create(task=task, is_processed=False)
    withdrawn = ExtractionInstanceFactory.create(task=task, is_processed=False)
    Report.objects.filter(pk=withdrawn.report.pk).update(withdrawn_at=timezone.now())

    with patch("openai.OpenAI", return_value=create_openai_client_mock(Output(foo="bar"))):
        ExtractionTaskProcessor(task).process_task(task)

    assert task.status == AnalysisTask.Status.WARNING
    assert task.message == "1 report(s) skipped because they were withdrawn."


@pytest.mark.django_db(transaction=True)
def test_process_task_without_withdrawn_reports_leaves_the_status_alone():
    task = ExtractionTaskFactory.create(status=AnalysisTask.Status.IN_PROGRESS)
    ExtractionInstanceFactory.create(task=task, is_processed=False)

    with patch("openai.OpenAI", return_value=create_openai_client_mock(Output(foo="bar"))):
        ExtractionTaskProcessor(task).process_task(task)

    assert task.status == AnalysisTask.Status.IN_PROGRESS
    assert task.message == ""


@pytest.mark.django_db(transaction=True)
def test_report_withdrawn_while_its_instance_is_queued_is_not_sent_to_the_model(settings):
    # One worker thread, so the second instance waits while the first is at the LLM.
    settings.EXTRACTION_LLM_CONCURRENCY_LIMIT = 1
    task = create_extraction_task(num_output_fields=1, num_extraction_instances=2)
    reports = [instance.report for instance in task.instances.all()]
    openai_mock = create_openai_client_mock(Output(foo="bar"))
    parse = cast(MagicMock, openai_mock.beta.chat.completions.parse)

    def withdraw_the_waiting_report(**kwargs):
        if parse.call_count == 1:
            prompt = kwargs["messages"][0]["content"]
            waiting = [report.pk for report in reports if report.body not in prompt]
            Report.objects.filter(pk__in=waiting).update(withdrawn_at=timezone.now())
        return DEFAULT

    parse.side_effect = withdraw_the_waiting_report
    with patch("openai.OpenAI", return_value=openai_mock):
        ExtractionTaskProcessor(task).start()

    assert parse.call_count == 1
    assert not task.instances.get(report__withdrawn_at__isnull=False).is_processed
    task.refresh_from_db()
    assert task.status == AnalysisTask.Status.WARNING
    assert task.message == "1 report(s) skipped because they were withdrawn."


@pytest.mark.django_db(transaction=True)
def test_task_warns_about_a_skipped_report_that_was_restored_before_the_task_ended():
    task = create_extraction_task(num_output_fields=1, num_extraction_instances=2)
    skipped = task.instances.order_by("pk").first()
    assert skipped is not None
    Report.objects.filter(pk=skipped.report_id).update(withdrawn_at=timezone.now())
    openai_mock = create_openai_client_mock(Output(foo="bar"))
    parse = cast(MagicMock, openai_mock.beta.chat.completions.parse)

    def restore_the_skipped_report(**kwargs):
        Report.objects.filter(pk=skipped.report_id).update(withdrawn_at=None)
        return DEFAULT

    parse.side_effect = restore_the_skipped_report
    with patch("openai.OpenAI", return_value=openai_mock):
        ExtractionTaskProcessor(task).start()

    skipped.refresh_from_db()
    assert not skipped.is_processed
    task.refresh_from_db()
    assert task.status == AnalysisTask.Status.WARNING
    assert task.message == "1 report(s) skipped because they were withdrawn."
