"""Tests for the mail a subscription job sends when it finishes."""

from datetime import UTC, date, datetime

import pytest
from adit_radis_shared.accounts.factories import GroupFactory, UserFactory
from adit_radis_shared.common.utils.testing_helpers import add_user_to_group
from django.urls import reverse

from radis.reports.factories import ReportFactory
from radis.reports.models import Modality, Report
from radis.subscriptions.factories import (
    SubscribedItemFactory,
    SubscriptionFactory,
    SubscriptionJobFactory,
    SubscriptionTaskFactory,
)
from radis.subscriptions.models import SubscribedItem, SubscriptionJob, SubscriptionTask
from radis.subscriptions.processors import SubscriptionTaskProcessor


def _make_job(
    reports_per_task: list[list[Report]], **job_kwargs
) -> tuple[SubscriptionJob, list[SubscriptionTask]]:
    """A PENDING job that mails its owner. The subscription has no filter questions or
    output fields, so every report is accepted without an LLM call."""
    user = UserFactory.create(is_active=True)
    group = GroupFactory.create()
    add_user_to_group(user, group, force_activate_group=True)
    subscription = SubscriptionFactory.create(owner=user, group=group, name="Chest follow-ups")
    job = SubscriptionJobFactory.create(
        subscription=subscription,
        owner=user,
        status=SubscriptionJob.Status.PENDING,
        send_finished_mail=True,
        **job_kwargs,
    )
    tasks = []
    for reports in reports_per_task:
        task = SubscriptionTaskFactory.create(job=job)
        for report in reports:
            report.groups.add(group)
            task.reports.add(report)
        tasks.append(task)
    return job, tasks


def _mail_bodies(mail) -> tuple[str, str]:
    """The plain-text and the HTML variant of a sent mail."""
    html = mail.alternatives[0][0]
    return mail.body, html


@pytest.mark.django_db(transaction=True)
def test_mail_covers_the_reports_of_every_task(mailoutbox):
    job, tasks = _make_job([[ReportFactory.create()], [ReportFactory.create()]])

    for task in tasks:
        SubscriptionTaskProcessor(task).start()

    job.refresh_from_db()
    assert job.status == SubscriptionJob.Status.SUCCESS
    assert SubscribedItem.objects.filter(job=job).count() == 2

    assert len(mailoutbox) == 1
    for body in _mail_bodies(mailoutbox[0]):
        assert "2 new reports" in body


@pytest.mark.django_db(transaction=True)
def test_mail_does_not_count_items_of_other_jobs(mailoutbox):
    job, tasks = _make_job([[ReportFactory.create()]])
    # An item another job of the same subscription added while this one was running.
    SubscribedItemFactory.create(subscription=job.subscription)

    SubscriptionTaskProcessor(tasks[0]).start()

    assert len(mailoutbox) == 1
    for body in _mail_bodies(mailoutbox[0]):
        assert "1 new report " in body


@pytest.mark.django_db(transaction=True)
def test_mail_contains_no_patient_data(mailoutbox):
    report = ReportFactory.create(
        patient_id="PAT-4711-XYZ",
        patient_sex="F",
        patient_birth_date=date(1950, 1, 1),
        study_datetime=datetime(2024, 3, 15, 10, 30, tzinfo=UTC),
        study_description="Zebrafish angiography",
    )
    report.modalities.set([Modality.objects.get_or_create(code="QQ")[0]])
    job, tasks = _make_job([[report]])

    SubscriptionTaskProcessor(tasks[0]).start()

    report.refresh_from_db()
    assert report.patient_age == 74

    assert len(mailoutbox) == 1
    for body in _mail_bodies(mailoutbox[0]):
        assert "PAT-4711-XYZ" not in body
        assert "Zebrafish angiography" not in body
        assert "QQ" not in body
        assert "74" not in body
        assert "Patient" not in body
        assert "Sex" not in body
        assert "Modalit" not in body
        assert "2024" not in body
        assert reverse("report_detail", args=[report.pk]) not in body


@pytest.mark.django_db(transaction=True)
def test_mail_links_to_inbox_and_subscription(mailoutbox):
    job, tasks = _make_job([[ReportFactory.create()]])

    SubscriptionTaskProcessor(tasks[0]).start()

    assert len(mailoutbox) == 1
    plain, html = _mail_bodies(mailoutbox[0])
    subscription = job.subscription
    inbox_path = reverse("subscription_inbox", args=[subscription.pk])
    detail_path = reverse("subscription_detail", args=[subscription.pk])
    assert f'{inbox_path}"' in html
    assert f'{detail_path}"' in html
    # The plain-text variant has no markup, so the addresses must be in the text.
    assert f"{inbox_path}\n" in plain
    assert f"{detail_path}\n" in plain
    assert "Chest follow-ups" in plain


@pytest.mark.django_db(transaction=True)
def test_no_mail_when_job_succeeds_without_new_reports(mailoutbox):
    report = ReportFactory.create()
    job, tasks = _make_job([[report]])
    # Already in the inbox from an earlier job, so this job adds nothing.
    SubscribedItemFactory.create(subscription=job.subscription, report=report)

    SubscriptionTaskProcessor(tasks[0]).start()

    job.refresh_from_db()
    assert job.status == SubscriptionJob.Status.SUCCESS
    assert mailoutbox == []


@pytest.mark.django_db(transaction=True)
def test_failed_job_mails_its_status_and_the_reports_it_did_add(mailoutbox):
    job, tasks = _make_job([[ReportFactory.create()], [ReportFactory.create()]])

    SubscriptionTaskProcessor(tasks[0]).start()
    failing = SubscriptionTaskProcessor(tasks[1])
    failing.process_task = _raise
    failing.start()

    job.refresh_from_db()
    assert job.status == SubscriptionJob.Status.FAILURE

    assert len(mailoutbox) == 1
    for body in _mail_bodies(mailoutbox[0]):
        assert "Failure" in body
        assert "1 new report " in body


@pytest.mark.django_db(transaction=True)
def test_failed_job_without_new_reports_still_mails_its_status(mailoutbox):
    job, tasks = _make_job([[ReportFactory.create()]])

    failing = SubscriptionTaskProcessor(tasks[0])
    failing.process_task = _raise
    failing.start()

    assert len(mailoutbox) == 1
    for body in _mail_bodies(mailoutbox[0]):
        assert "Failure" in body
        assert "new report" not in body


def _raise(task: SubscriptionTask) -> None:
    raise RuntimeError("LLM unavailable")
