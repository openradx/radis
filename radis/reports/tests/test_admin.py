"""Deleting reports in the Django admin.

A report takes its search index row, label results and gate answers with it. The admins
of those three types refuse every delete, which must not stop the report's own delete.
"""

import pytest
from adit_radis_shared.accounts.factories import UserFactory
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.auth.models import Permission
from django.test import Client
from django.urls import reverse

from radis.labels.factories import GateAnswerFactory, LabelResultFactory
from radis.labels.models import GateAnswer, LabelResult
from radis.pgsearch.models import ReportSearchIndex
from radis.reports import admin as reports_admin
from radis.reports.factories import ReportFactory
from radis.reports.models import Metadata, Report
from radis.reports.site import ReportsDeletedHandler

pytestmark = pytest.mark.django_db

MISSING_PERMISSION_TEXT = "permission to delete the following types of objects"


@pytest.fixture
def report() -> Report:
    """A report with every kind of row that only exists as part of a report."""
    report = ReportFactory.create()
    LabelResultFactory.create(report=report)
    GateAnswerFactory.create(report=report)
    assert ReportSearchIndex.objects.filter(report=report).exists()
    return report


@pytest.fixture
def deleted_by_handlers(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The document IDs each run of the delete handlers was given."""
    calls: list[list[str]] = []
    handler = ReportsDeletedHandler(
        name="recorder", handle=lambda reports: calls.append([r.document_id for r in reports])
    )
    monkeypatch.setattr(reports_admin, "reports_deleted_handlers", [handler])
    return calls


def assert_report_and_cascade_gone(report_id: int) -> None:
    assert not Report.objects.filter(pk=report_id).exists()
    assert not ReportSearchIndex.objects.filter(report_id=report_id).exists()
    assert not LabelResult.objects.filter(report_id=report_id).exists()
    assert not GateAnswer.objects.filter(report_id=report_id).exists()
    assert not Metadata.objects.filter(report_id=report_id).exists()


def test_delete_confirmation_asks_for_no_missing_permission(admin_client: Client, report: Report):
    response = admin_client.get(reverse("admin:reports_report_delete", args=[report.pk]))

    assert response.status_code == 200
    content = response.content.decode()
    assert MISSING_PERMISSION_TEXT not in content
    assert "Are you sure" in content


def test_delete_view_deletes_report_and_cascade(
    admin_client: Client,
    report: Report,
    deleted_by_handlers: list[list[str]],
    django_capture_on_commit_callbacks,
):
    report_id = report.pk

    with django_capture_on_commit_callbacks(execute=True):
        response = admin_client.post(
            reverse("admin:reports_report_delete", args=[report_id]), {"post": "yes"}
        )

    assert response.status_code == 302
    assert_report_and_cascade_gone(report_id)
    assert deleted_by_handlers == [[report.document_id]]


def test_delete_selected_action_deletes_reports_and_cascade(
    admin_client: Client,
    report: Report,
    deleted_by_handlers: list[list[str]],
    django_capture_on_commit_callbacks,
):
    other = ReportFactory.create()
    LabelResultFactory.create(report=other)
    report_ids = [report.pk, other.pk]
    data = {
        "action": "delete_selected",
        ACTION_CHECKBOX_NAME: [str(pk) for pk in report_ids],
    }
    changelist_url = reverse("admin:reports_report_changelist")

    confirmation = admin_client.post(changelist_url, data)

    assert confirmation.status_code == 200
    assert MISSING_PERMISSION_TEXT not in confirmation.content.decode()

    with django_capture_on_commit_callbacks(execute=True):
        response = admin_client.post(changelist_url, {**data, "post": "yes"})

    assert response.status_code == 302
    for report_id in report_ids:
        assert_report_and_cascade_gone(report_id)
    assert [sorted(ids) for ids in deleted_by_handlers] == [
        sorted([report.document_id, other.document_id])
    ]


def test_delete_needs_the_model_permission_of_cascaded_types(client: Client, report: Report):
    """Only the blanket refusal of the three admins is lifted. A staff user who may delete
    reports but holds no delete permission for a cascaded type is still stopped."""
    user = UserFactory.create(is_staff=True, is_active=True)
    user.user_permissions.set(
        Permission.objects.filter(
            codename__in=[
                "view_report",
                "delete_report",
                "delete_metadata",
                "delete_labelresult",
                "delete_gateanswer",
            ]
        )
    )
    client.force_login(user)
    url = reverse("admin:reports_report_delete", args=[report.pk])

    confirmation = client.get(url)

    assert MISSING_PERMISSION_TEXT in confirmation.content.decode()
    assert client.post(url, {"post": "yes"}).status_code == 403
    assert Report.objects.filter(pk=report.pk).exists()


@pytest.mark.parametrize("model", [ReportSearchIndex, LabelResult, GateAnswer])
def test_cascaded_row_cannot_be_deleted_on_its_own(admin_client: Client, report: Report, model):
    row = model.objects.get(report=report)
    opts = model._meta
    delete_url = reverse(f"admin:{opts.app_label}_{opts.model_name}_delete", args=[row.pk])
    changelist_url = reverse(f"admin:{opts.app_label}_{opts.model_name}_changelist")

    assert admin_client.get(delete_url).status_code == 403
    assert admin_client.post(delete_url, {"post": "yes"}).status_code == 403
    admin_client.post(
        changelist_url,
        {"action": "delete_selected", ACTION_CHECKBOX_NAME: [str(row.pk)], "post": "yes"},
    )

    assert model.objects.filter(pk=row.pk).exists()
    assert Report.objects.filter(pk=report.pk).exists()
