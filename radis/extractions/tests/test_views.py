from datetime import datetime, time, timedelta
from io import BytesIO

import pytest
from adit_radis_shared.accounts.factories import GroupFactory, UserFactory
from django.contrib.auth.models import Permission
from django.test import Client, override_settings
from django.utils import timezone
from openpyxl import load_workbook
from pytest_django.asserts import assertContains

from radis.core.models import AnalysisTask
from radis.extractions.factories import (
    ExtractionInstanceFactory,
    ExtractionJobFactory,
    ExtractionTaskFactory,
    OutputFieldFactory,
)
from radis.extractions.models import ExtractionInstance, ExtractionJob, OutputType
from radis.reports.factories import LanguageFactory, ModalityFactory, ReportFactory
from radis.reports.models import Report


def create_test_extraction_job(owner=None, group=None):
    if not owner:
        owner = UserFactory.create(is_active=True)
    if not group:
        group = GroupFactory.create()
    language = LanguageFactory.create(code="en")
    return ExtractionJobFactory.create(owner=owner, language=language, group=group)


def create_test_extraction_task(job=None):
    if not job:
        owner = UserFactory.create(is_active=True)
        job = create_test_extraction_job(owner=owner)
    return ExtractionTaskFactory.create(job=job)


def _hide_toolbar(_request):
    return False


EXPORT_COLUMNS = ("instance_id", "report_id", "document_id", "study_date", "is_processed")


def _read_rows(response) -> list[tuple]:
    sheet = load_workbook(BytesIO(response.content))["Results"]
    return list(sheet.iter_rows(values_only=True))


def _get_export_values(instance: ExtractionInstance) -> tuple:
    """Return the values of all export columns before "is_processed"."""
    report = instance.report
    study_date = timezone.localdate(report.study_datetime)
    # openpyxl reads a date cell as datetime
    study_midnight = datetime.combine(study_date, time())
    return (instance.pk, report.pk, report.document_id, study_midnight)


@pytest.mark.django_db
def test_extraction_job_list_view(client: Client):
    user = UserFactory.create(is_active=True)
    client.force_login(user)
    response = client.get("/extractions/jobs/")
    assert response.status_code == 200


@pytest.mark.django_db
@pytest.mark.parametrize("sort", ["created_at", "-created_at"])
def test_extraction_job_list_view_sorts_by_creation_date(client: Client, sort: str):
    user = UserFactory.create(is_active=True)
    jobs = [create_test_extraction_job(owner=user) for _ in range(2)]
    # The opposite order of the IDs, by which the table is sorted by default
    now = timezone.now()
    for age, job in enumerate(jobs):
        ExtractionJob.objects.filter(pk=job.pk).update(created_at=now - timedelta(days=age))
    client.force_login(user)

    response = client.get("/extractions/jobs/", {"sort": sort})

    table = response.context["table"]
    assert [column.header for column in table.columns].count("Created At") == 1
    assert "created" not in table.columns.names()
    expected = jobs[::-1] if sort == "created_at" else jobs
    assert [row.record.pk for row in table.rows] == [job.pk for job in expected]


@pytest.mark.django_db
def test_extraction_job_create_view_get(client: Client):
    user = UserFactory.create(is_active=True, is_staff=True)
    group = GroupFactory.create()
    user.groups.add(group)
    user.active_group = group
    user.save()

    permission = Permission.objects.get(codename="add_extractionjob")
    user.user_permissions.add(permission)

    client.force_login(user)
    response = client.get("/extractions/jobs/new/")
    assert response.status_code == 200


@pytest.mark.django_db
def test_extraction_job_detail_view(client: Client):
    user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=user)
    client.force_login(user)
    response = client.get(f"/extractions/jobs/{job.pk}/")
    assert response.status_code == 200


@pytest.mark.django_db
@pytest.mark.parametrize("path", ["/extractions/jobs/", "/extractions/jobs/{pk}/"])
def test_extraction_lists_show_everything_with_an_invalid_filter(client: Client, path: str):
    user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=user)
    create_test_extraction_task(job)
    client.force_login(user)

    response = client.get(path.format(pk=job.pk), {"status": "XX"})

    assert len(response.context["table"].rows) == 1
    assertContains(response, "Invalid filter, reset to default.")


@pytest.mark.django_db
def test_extraction_job_detail_view_unauthorized(client: Client):
    user = UserFactory.create(is_active=True)
    other_user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=other_user)
    client.force_login(user)
    response = client.get(f"/extractions/jobs/{job.pk}/")
    assert response.status_code == 404  # Unauthorized access should return 404


@pytest.mark.django_db
def test_extraction_job_delete_view_post(client: Client):
    user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=user)
    client.force_login(user)
    response = client.post(f"/extractions/jobs/{job.pk}/delete/")
    assert response.status_code == 302


@pytest.mark.django_db
def test_extraction_job_delete_unauthorized(client: Client):
    user = UserFactory.create(is_active=True)
    other_user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=other_user)
    client.force_login(user)
    response = client.post(f"/extractions/jobs/{job.pk}/delete/")
    assert response.status_code == 404  # Unauthorized access should return 404


@pytest.mark.django_db
def test_extraction_job_verify_view(client: Client):
    user = UserFactory.create(is_active=True, is_staff=True)
    job = create_test_extraction_job(owner=user)
    client.force_login(user)
    response = client.post(f"/extractions/jobs/{job.pk}/verify/")
    assert response.status_code == 302


@pytest.mark.django_db
def test_extraction_job_verify_unauthorized(client: Client):
    user = UserFactory.create(is_active=True, is_staff=False)
    job = create_test_extraction_job(owner=user)
    client.force_login(user)
    response = client.post(f"/extractions/jobs/{job.pk}/verify/")
    assert response.status_code == 403  # Non-staff users should get 403 Forbidden


@pytest.mark.django_db
def test_extraction_job_cancel_view_success(client: Client):
    user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=user)
    job.status = ExtractionJob.Status.PENDING
    job.save()
    client.force_login(user)
    response = client.post(f"/extractions/jobs/{job.pk}/cancel/")
    assert response.status_code == 302


@pytest.mark.django_db
def test_extraction_job_cancel_view_invalid_status(client: Client):
    user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=user)
    # Job starts with UNVERIFIED status, which is not cancelable
    client.force_login(user)
    response = client.post(f"/extractions/jobs/{job.pk}/cancel/")
    assert response.status_code == 400


@pytest.mark.django_db
def test_extraction_job_resume_view_success(client: Client):
    user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=user)
    job.status = ExtractionJob.Status.CANCELED
    job.save()
    client.force_login(user)
    response = client.post(f"/extractions/jobs/{job.pk}/resume/")
    assert response.status_code == 302


@pytest.mark.django_db
def test_extraction_job_resume_view_invalid_status(client: Client):
    user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=user)
    # Job starts with UNVERIFIED status, which is not resumable
    client.force_login(user)
    response = client.post(f"/extractions/jobs/{job.pk}/resume/")
    assert response.status_code == 400


@pytest.mark.django_db
def test_extraction_job_retry_view_success(client: Client):
    user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=user)
    job.status = ExtractionJob.Status.FAILURE
    job.save()
    client.force_login(user)
    response = client.post(f"/extractions/jobs/{job.pk}/retry/")
    assert response.status_code == 302


@pytest.mark.django_db
def test_extraction_job_retry_view_invalid_status(client: Client):
    user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=user)
    # Job starts with UNVERIFIED status, which is not retriable
    client.force_login(user)
    response = client.post(f"/extractions/jobs/{job.pk}/retry/")
    assert response.status_code == 400


@pytest.mark.django_db
def test_extraction_job_restart_view_success(client: Client):
    user = UserFactory.create(is_active=True, is_staff=True)
    job = create_test_extraction_job(owner=user)
    job.status = ExtractionJob.Status.SUCCESS
    job.save()
    client.force_login(user)
    response = client.post(f"/extractions/jobs/{job.pk}/restart/")
    assert response.status_code == 302


@pytest.mark.django_db
def test_extraction_job_restart_view_invalid_status(client: Client):
    user = UserFactory.create(is_active=True, is_staff=True)
    job = create_test_extraction_job(owner=user)
    # Job starts with UNVERIFIED status, which is not restartable
    client.force_login(user)
    response = client.post(f"/extractions/jobs/{job.pk}/restart/")
    assert response.status_code == 400


@pytest.mark.django_db
def test_extraction_result_list_view(client: Client):
    user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=user)
    client.force_login(user)
    response = client.get(f"/extractions/jobs/{job.pk}/results/")
    assert response.status_code == 200


@pytest.mark.django_db
def test_extraction_result_list_view_hides_withdrawn_reports(client: Client):
    user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=user)
    task = create_test_extraction_task(job=job)
    language = LanguageFactory.create(code="en")
    live_report = ReportFactory.create(language=language)
    withdrawn_report = ReportFactory.create(language=language)
    live_instance = ExtractionInstanceFactory.create(task=task, report=live_report)
    withdrawn_instance = ExtractionInstanceFactory.create(task=task, report=withdrawn_report)
    Report.objects.filter(pk=withdrawn_report.pk).update(withdrawn_at=timezone.now())
    client.force_login(user)

    response = client.get(f"/extractions/jobs/{job.pk}/results/")

    assert response.status_code == 200
    assert live_instance in response.context["table"].data
    assert withdrawn_instance not in response.context["table"].data
    # The instance row survives; only the listing hides it.
    assert task.instances.count() == 2


@override_settings(DEBUG_TOOLBAR_CONFIG={"SHOW_TOOLBAR_CALLBACK": _hide_toolbar})
@pytest.mark.django_db
def test_extraction_result_download_view(client: Client):
    user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=user)

    OutputFieldFactory.create(job=job, name="field_one")
    OutputFieldFactory.create(job=job, name="field_two")
    OutputFieldFactory.create(job=job, name="field_bool")

    task = create_test_extraction_task(job=job)
    language = LanguageFactory.create(code="en")
    report = ReportFactory.create(language=language)
    instance = ExtractionInstanceFactory.create(
        task=task,
        report=report,
        is_processed=True,
        output={"field_one": "value", "field_two": 42, "field_bool": False},
    )

    client.force_login(user)
    response = client.get(f"/extractions/jobs/{job.pk}/results/download/")
    assert response.status_code == 200
    assert response["Content-Type"].endswith("spreadsheetml.sheet")
    assert f"extraction_job_{job.pk}" in response["Content-Disposition"]

    assert _read_rows(response) == [
        (*EXPORT_COLUMNS, "field_one", "field_two", "field_bool"),
        (*_get_export_values(instance), "yes", "value", 42, "no"),
    ]


@pytest.mark.django_db
def test_extraction_result_list_view_shows_null_value_as_empty_cell(client: Client):
    """A null answer (information not in the report) renders as an empty cell,
    not as the string "None" and not as the table's "—" placeholder."""
    user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=user)
    OutputFieldFactory.create(job=job, name="laenge_mm")
    OutputFieldFactory.create(job=job, name="region")
    task = create_test_extraction_task(job=job)
    language = LanguageFactory.create(code="en")
    report = ReportFactory.create(language=language)
    ExtractionInstanceFactory.create(
        task=task,
        report=report,
        is_processed=True,
        output={"laenge_mm": None, "region": "zervikal"},
    )

    client.force_login(user)
    response = client.get(f"/extractions/jobs/{job.pk}/results/")
    assert response.status_code == 200

    (row,) = response.context["table"].rows
    assert row.get_cell("laenge_mm") == ""
    assert row.get_cell("region") == "zervikal"
    html = response.content.decode()
    assert ">None<" not in html
    assert ">—<" not in html


@override_settings(DEBUG_TOOLBAR_CONFIG={"SHOW_TOOLBAR_CALLBACK": _hide_toolbar})
@pytest.mark.django_db
def test_extraction_result_download_view_null_value_is_empty_cell(client: Client):
    user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=user)
    OutputFieldFactory.create(job=job, name="laenge_mm")
    OutputFieldFactory.create(job=job, name="region")
    OutputFieldFactory.create(job=job, name="malignant")
    task = create_test_extraction_task(job=job)
    language = LanguageFactory.create(code="en")
    report = ReportFactory.create(language=language)
    instance = ExtractionInstanceFactory.create(
        task=task,
        report=report,
        is_processed=True,
        output={"laenge_mm": None, "region": "zervikal", "malignant": None},
    )

    client.force_login(user)
    response = client.get(f"/extractions/jobs/{job.pk}/results/download/")
    assert response.status_code == 200

    assert _read_rows(response)[1] == (
        *_get_export_values(instance),
        "yes",
        None,
        "zervikal",
        None,
    )


@override_settings(DEBUG_TOOLBAR_CONFIG={"SHOW_TOOLBAR_CALLBACK": _hide_toolbar})
@pytest.mark.django_db
def test_extraction_result_download_view_unauthorized(client: Client):
    owner = UserFactory.create(is_active=True)
    other_user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=owner)
    client.force_login(other_user)
    response = client.get(f"/extractions/jobs/{job.pk}/results/download/")
    assert response.status_code == 404


@override_settings(DEBUG_TOOLBAR_CONFIG={"SHOW_TOOLBAR_CALLBACK": _hide_toolbar})
@pytest.mark.django_db
def test_extraction_result_download_view_no_instances(client: Client):
    user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=user)
    OutputFieldFactory.create(job=job, name="field_one")

    client.force_login(user)
    response = client.get(f"/extractions/jobs/{job.pk}/results/download/")
    assert response.status_code == 200

    assert _read_rows(response) == [(*EXPORT_COLUMNS, "field_one")]


@override_settings(DEBUG_TOOLBAR_CONFIG={"SHOW_TOOLBAR_CALLBACK": _hide_toolbar})
@pytest.mark.django_db
def test_extraction_result_download_view_no_output_fields(client: Client):
    user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=user)
    task = create_test_extraction_task(job=job)
    language = LanguageFactory.create(code="en")
    report = ReportFactory.create(language=language)
    instance = ExtractionInstanceFactory.create(
        task=task,
        report=report,
        is_processed=False,
        output={},
    )

    client.force_login(user)
    response = client.get(f"/extractions/jobs/{job.pk}/results/download/")
    assert response.status_code == 200

    assert _read_rows(response) == [
        EXPORT_COLUMNS,
        (*_get_export_values(instance), "no"),
    ]


@pytest.mark.django_db
def test_extraction_task_detail_view(client: Client):
    user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=user)
    task = create_test_extraction_task(job=job)
    client.force_login(user)
    response = client.get(f"/extractions/tasks/{task.pk}/")
    assert response.status_code == 200


@pytest.mark.django_db
def test_extraction_task_detail_view_hides_withdrawn_reports(client: Client):
    user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=user)
    task = create_test_extraction_task(job=job)
    language = LanguageFactory.create(code="en")
    live_report = ReportFactory.create(language=language)
    withdrawn_report = ReportFactory.create(language=language)
    live_instance = ExtractionInstanceFactory.create(task=task, report=live_report)
    withdrawn_instance = ExtractionInstanceFactory.create(task=task, report=withdrawn_report)
    Report.objects.filter(pk=withdrawn_report.pk).update(withdrawn_at=timezone.now())
    client.force_login(user)

    response = client.get(f"/extractions/tasks/{task.pk}/")

    assert response.status_code == 200
    assert live_instance in response.context["table"].data
    assert withdrawn_instance not in response.context["table"].data
    # The instance row survives; only the listing hides it.
    assert task.instances.count() == 2


@pytest.mark.django_db
def test_extraction_task_detail_unauthorized(client: Client):
    user = UserFactory.create(is_active=True)
    other_user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=other_user)
    task = create_test_extraction_task(job=job)
    client.force_login(user)
    response = client.get(f"/extractions/tasks/{task.pk}/")
    assert response.status_code == 404


@pytest.mark.django_db
def test_extraction_task_delete_view(client: Client):
    user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=user)
    task = create_test_extraction_task(job=job)
    task.status = AnalysisTask.Status.PENDING
    task.save()
    client.force_login(user)
    response = client.post(f"/extractions/tasks/{task.pk}/delete/")
    assert response.status_code == 302


@pytest.mark.django_db
def test_extraction_task_reset_view(client: Client):
    user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(
        owner=user,
    )
    task = create_test_extraction_task(job=job)
    task.status = AnalysisTask.Status.FAILURE
    task.save()
    client.force_login(user)
    response = client.post(f"/extractions/tasks/{task.pk}/reset/")
    assert response.status_code == 302


@pytest.mark.django_db
def test_extraction_update_preferences_view(client: Client):
    user = UserFactory.create(is_active=True)
    client.force_login(user)
    response = client.post(
        "/extractions/update-preferences/",
        {"extractions_search_provider": "pg_search"},
    )
    assert response.status_code == 200


@pytest.mark.django_db
def test_extraction_help_view(client: Client):
    user = UserFactory.create(is_active=True)
    client.force_login(user)
    response = client.get("/extractions/help/", HTTP_HX_REQUEST="true")
    assert response.status_code == 200


@pytest.mark.django_db
def test_extraction_help_view_unauthenticated(client: Client):
    response = client.get("/extractions/help/")
    assert response.status_code == 400


@pytest.mark.django_db
def test_unauthenticated_access_redirects_to_login(client: Client):
    user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=user)
    task = create_test_extraction_task(job=job)
    endpoints = [
        "/extractions/jobs/",
        "/extractions/jobs/new/",
        f"/extractions/jobs/{job.pk}/",
        f"/extractions/jobs/{job.pk}/delete/",
        f"/extractions/jobs/{job.pk}/verify/",
        f"/extractions/jobs/{job.pk}/results/",
        f"/extractions/tasks/{task.pk}/",
        "/extractions/update-preferences/",
    ]
    for endpoint in endpoints:
        response = client.get(endpoint)
        assert response.status_code == 302
        assert "/accounts/login/" in response["Location"]


@pytest.mark.django_db
def test_extraction_job_with_tasks(client: Client):
    user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=user)
    create_test_extraction_task(job=job)
    create_test_extraction_task(job=job)
    client.force_login(user)
    response = client.get(f"/extractions/jobs/{job.pk}/")
    assert response.status_code == 200


@pytest.mark.django_db
def test_extraction_instance_detail_view(client: Client):
    user = UserFactory.create(is_active=True)
    client.force_login(user)

    job = create_test_extraction_job(owner=user)
    task = create_test_extraction_task(job=job)
    language = LanguageFactory.create(code="en")
    report = ReportFactory.create(language=language)
    instance = ExtractionInstanceFactory.create(task=task, report=report)

    response = client.get(f"/extractions/instances/{instance.pk}/")
    assert response.status_code == 200


@pytest.mark.django_db
def test_extraction_instance_detail_view_404s_for_withdrawn_report(client: Client):
    user = UserFactory.create(is_active=True)
    client.force_login(user)

    job = create_test_extraction_job(owner=user)
    task = create_test_extraction_task(job=job)
    language = LanguageFactory.create(code="en")
    live_report = ReportFactory.create(language=language)
    withdrawn_report = ReportFactory.create(language=language)
    live_instance = ExtractionInstanceFactory.create(task=task, report=live_report)
    withdrawn_instance = ExtractionInstanceFactory.create(task=task, report=withdrawn_report)
    Report.objects.filter(pk=withdrawn_report.pk).update(withdrawn_at=timezone.now())

    live_response = client.get(f"/extractions/instances/{live_instance.pk}/")
    withdrawn_response = client.get(f"/extractions/instances/{withdrawn_instance.pk}/")

    assert live_response.status_code == 200
    assert withdrawn_response.status_code == 404


@pytest.mark.django_db
def test_extraction_instance_detail_view_404s_for_withdrawn_report_for_staff(client: Client):
    """Staff see every user's instances, but not one whose report is withdrawn."""
    client.force_login(UserFactory.create(is_active=True, is_staff=True))
    task = create_test_extraction_task(job=create_test_extraction_job())
    language = LanguageFactory.create(code="en")
    live_report = ReportFactory.create(language=language)
    withdrawn_report = ReportFactory.create(language=language)
    live_instance = ExtractionInstanceFactory.create(task=task, report=live_report)
    withdrawn_instance = ExtractionInstanceFactory.create(task=task, report=withdrawn_report)
    Report.objects.filter(pk=withdrawn_report.pk).update(withdrawn_at=timezone.now())

    live_response = client.get(f"/extractions/instances/{live_instance.pk}/")
    withdrawn_response = client.get(f"/extractions/instances/{withdrawn_instance.pk}/")

    assert live_response.status_code == 200
    assert withdrawn_response.status_code == 404


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url",
    ["/extractions/jobs/new/search-preview/", "/extractions/jobs/new/generate-query/"],
)
def test_htmx_endpoints_require_permission(client: Client, url: str):
    """Regression test for the add_extractionjob requirement on the HTMX endpoints."""
    user = UserFactory.create(is_active=True)
    client.force_login(user)

    method = client.get if url.endswith("search-preview/") else client.post
    response = method(url)
    assert response.status_code == 403


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url",
    ["/extractions/jobs/new/search-preview/", "/extractions/jobs/new/generate-query/"],
)
def test_htmx_endpoints_redirect_anonymous_users(client: Client, url: str):
    method = client.get if url.endswith("search-preview/") else client.post
    response = method(url)
    assert response.status_code == 302
    assert "/login" in response["Location"] or "/accounts" in response["Location"]


@override_settings(DEBUG_TOOLBAR_CONFIG={"SHOW_TOOLBAR_CALLBACK": _hide_toolbar})
@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [True, False])
def test_search_step_generates_a_query_only_when_enabled(client: Client, settings, enabled: bool):
    settings.ENABLE_AUTO_QUERY_GENERATION = enabled
    user = UserFactory.create(is_active=True)
    group = GroupFactory.create()
    user.groups.add(group)
    user.active_group = group
    user.save()
    user.user_permissions.add(Permission.objects.get(codename="add_extractionjob"))
    client.force_login(user)

    response = client.post(
        "/extractions/jobs/new/",
        {
            "extraction_job_wizard_view-current_step": "0",
            "0-TOTAL_FORMS": "1",
            "0-INITIAL_FORMS": "0",
            "0-0-name": "size",
            "0-0-description": "Size of the lesion",
            "0-0-output_type": "N",
        },
    )

    assert response.status_code == 200
    html = response.content.decode()
    assert 'name="1-query"' in html
    assert ("generate-query" in html) is enabled
    placeholder = "Auto-generated query (editable)" if enabled else "Search query"
    assert f'placeholder="{placeholder}"' in html


@override_settings(DEBUG_TOOLBAR_CONFIG={"SHOW_TOOLBAR_CALLBACK": _hide_toolbar})
@pytest.mark.django_db
def test_generate_query_merges_into_current_session_state(client: Client):
    """Wizard writes that land while the LLM call is in flight must survive.

    The generation endpoint reads the wizard session, awaits a multi-second
    LLM call, and then persists its result. If it wrote back its pre-await
    snapshot wholesale, a search-step submit that happened during the await
    (current step, step data) would be discarded. It must instead merge only
    the generation keys into the backend's current state.
    """
    from importlib import import_module
    from unittest.mock import patch

    from django.conf import settings as django_settings

    user = UserFactory.create(is_active=True)
    user.user_permissions.add(Permission.objects.get(codename="add_extractionjob"))
    client.force_login(user)

    wizard_key = "wizard_extraction_job_wizard_view"
    session = client.session
    session[wizard_key] = {
        "step": "1",
        "step_data": {"0": {"formset": "data"}},
        "extra_data": {
            "output_fields_data": [
                {
                    "name": "finding",
                    "description": "main finding",
                    "output_type": "T",
                    "selection_options": [],
                    "is_array": False,
                }
            ]
        },
    }
    session.save()
    session_key = session.session_key
    engine = import_module(django_settings.SESSION_ENGINE)

    async def fake_generate(self, fields):
        # Simulate the user submitting the search step mid-generation: the
        # backend now holds newer wizard state than the endpoint's snapshot.
        store = engine.SessionStore(session_key)
        data = await store.aget(wizard_key, {})
        data["step"] = "2"
        data["step_data"]["1"] = {"1-query": "user refined query"}
        await store.aset(wizard_key, data)
        await store.asave()
        return "generated query", {
            "field_count": 1,
            "success": True,
            "generation_method": "llm",
            "error": None,
        }

    with patch(
        "radis.extractions.utils.query_generator.AsyncQueryGenerator.generate_from_fields",
        new=fake_generate,
    ):
        response = client.post("/extractions/jobs/new/generate-query/")

    assert response.status_code == 200

    data = engine.SessionStore(session_key).load()[wizard_key]
    # The concurrent wizard write survived ...
    assert data["step"] == "2"
    assert data["step_data"]["1"] == {"1-query": "user refined query"}
    # ... and the generation outcome was merged in.
    assert data["extra_data"]["generated_query"] == "generated query"
    assert data["extra_data"]["query_generation_attempted"] is True


@pytest.mark.parametrize(
    ("attempted", "succeeded", "current_query", "expected"),
    [
        # First render for a set of output fields: always fire.
        (False, False, "", True),
        (False, False, "typed", True),
        # Attempt succeeded: never re-fire (the static result box is shown).
        (True, True, "", False),
        (True, True, "generated query", False),
        # Attempt failed and the field is still empty: retry (can only fill
        # a gap, e.g. after a transient LLM error).
        (True, False, "", True),
        (True, False, "   ", True),
        # Attempt failed but the user typed a query: leave it alone.
        (True, False, "manual query", False),
    ],
)
def test_query_generation_needed_matrix(settings, attempted, succeeded, current_query, expected):
    from radis.extractions.views import ExtractionJobWizardView

    settings.ENABLE_AUTO_QUERY_GENERATION = True
    assert (
        ExtractionJobWizardView._query_generation_needed(
            attempted=attempted, succeeded=succeeded, current_query=current_query
        )
        is expected
    )


def test_query_generation_needed_respects_disabled_setting(settings):
    from radis.extractions.views import ExtractionJobWizardView

    settings.ENABLE_AUTO_QUERY_GENERATION = False
    assert (
        ExtractionJobWizardView._query_generation_needed(
            attempted=False, succeeded=False, current_query=""
        )
        is False
    )


@pytest.mark.django_db
def test_extraction_job_wizard_persists_modalities(client: Client, settings):
    """The wizard saves the job with ``save(commit=False)``, so the many-to-many
    modalities filter only reaches the database through ``save_m2m()``."""
    settings.START_EXTRACTION_JOB_UNVERIFIED = False
    english = LanguageFactory.create(code="en")
    user = UserFactory.create(is_active=True)
    group = GroupFactory.create()
    user.groups.add(group)
    user.active_group = group
    user.save()
    user.user_permissions.add(Permission.objects.get(codename="add_extractionjob"))
    ct = ModalityFactory.create(code="CT", filterable=True)
    mr = ModalityFactory.create(code="MR", filterable=True)
    # The search step refuses a search matching nothing, so give the real provider a hit.
    report = ReportFactory.create(
        body="Findings: pneumonia.", language=english, modalities=[ct.code]
    )
    report.groups.add(group)
    client.force_login(user)

    url = "/extractions/jobs/new/"
    step_field = "extraction_job_wizard_view-current_step"

    response = client.post(
        url,
        {
            step_field: "0",
            "0-TOTAL_FORMS": "1",
            "0-INITIAL_FORMS": "0",
            "0-MIN_NUM_FORMS": "1",
            "0-MAX_NUM_FORMS": "5",
            "0-0-name": "finding",
            "0-0-description": "The main finding of the report",
            "0-0-output_type": OutputType.TEXT,
            "0-0-selection_options": "[]",
            "0-0-is_array": "false",
        },
    )
    assert response.status_code == 200

    response = client.post(
        url,
        {
            step_field: "1",
            "1-title": "Modality filtered job",
            "1-query": "pneumonia",
            "1-language": "",
            "1-modalities": [str(ct.pk), str(mr.pk)],
            "1-study_date_from": "",
            "1-study_date_till": "",
            "1-study_description": "",
            "1-patient_sex": "",
            "1-age_from": "",
            "1-age_till": "",
        },
    )
    assert response.status_code == 200

    response = client.post(url, {step_field: "2", "2-send_finished_mail": ""})
    assert response.status_code == 302

    job = ExtractionJob.objects.get(title="Modality filtered job")
    assert set(job.modalities.values_list("code", flat=True)) == {"CT", "MR"}


@pytest.mark.django_db
def test_search_preview_refuses_a_cohort_above_the_maximum(client: Client, monkeypatch, settings):
    """The live counter runs through the search form, so a cohort above the maximum
    is shown as a refusal rather than as a number of reports to be processed."""
    from radis.extractions import forms as forms_module
    from radis.extractions.site import ExtractionRetrievalProvider

    settings.EXTRACTION_MAXIMUM_REPORTS_COUNT = 5
    LanguageFactory.create(code="en")
    user = UserFactory.create(is_active=True)
    group = GroupFactory.create()
    user.groups.add(group)
    user.active_group = group
    user.save()
    user.user_permissions.add(Permission.objects.get(codename="add_extractionjob"))
    client.force_login(user)
    monkeypatch.setattr(
        forms_module,
        "extraction_retrieval_provider",
        ExtractionRetrievalProvider(
            name="dummy",
            count=lambda search: min(50, search.limit or 50),
            retrieve=lambda _search: [],
        ),
    )

    response = client.get("/extractions/jobs/new/search-preview/", {"1-query": "pneumonia"})

    assert response.status_code == 200
    content = response.content.decode()
    assert "more than 5 reports" in content
    assert "will be retrieved" not in content


@pytest.mark.django_db
def test_retry_of_a_job_that_failed_before_creating_tasks_reruns_preparation(
    client: Client, django_capture_on_commit_callbacks
):
    """A job that failed while preparing (e.g. its search exceeded the maximum) has
    no tasks to re-enqueue, so retrying it must queue the preparation again instead
    of leaving it PENDING with nothing queued."""
    from unittest.mock import patch

    user = UserFactory.create(is_active=True)
    job = create_test_extraction_job(owner=user)
    job.status = ExtractionJob.Status.FAILURE
    job.save()
    client.force_login(user)

    with (
        patch.object(ExtractionJob, "delay", autospec=True) as mock_delay,
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = client.post(f"/extractions/jobs/{job.pk}/retry/")

    assert response.status_code == 302
    job.refresh_from_db()
    assert job.status == ExtractionJob.Status.PENDING
    mock_delay.assert_called_once()


@pytest.mark.django_db
def test_search_preview_refuses_an_empty_cohort(client: Client, monkeypatch):
    """A search matching nothing is shown as a refusal, not as "0 reports will be
    retrieved" with a green check mark."""
    from radis.extractions import forms as forms_module
    from radis.extractions.site import ExtractionRetrievalProvider

    LanguageFactory.create(code="en")
    user = UserFactory.create(is_active=True)
    group = GroupFactory.create()
    user.groups.add(group)
    user.active_group = group
    user.save()
    user.user_permissions.add(Permission.objects.get(codename="add_extractionjob"))
    client.force_login(user)
    monkeypatch.setattr(
        forms_module,
        "extraction_retrieval_provider",
        ExtractionRetrievalProvider(
            name="dummy", count=lambda _search: 0, retrieve=lambda _search: []
        ),
    )

    response = client.get("/extractions/jobs/new/search-preview/", {"1-query": "pneumonia"})

    assert response.status_code == 200
    content = response.content.decode()
    assert "matches no reports" in content
    assert "will be retrieved" not in content
