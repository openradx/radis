from io import BytesIO

import pytest
from django.contrib.messages import get_messages
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook
from pytest_mock import MockerFixture

from radis.extractions.factories import (
    ExtractionInstanceFactory,
    ExtractionJobFactory,
    OutputFieldFactory,
)
from radis.extractions.models import ExtractionInstance, OutputType
from radis.extractions.utils.exporters import export_extraction_results
from radis.reports.factories import LanguageFactory, ReportFactory
from radis.reports.models import Report


@pytest.mark.django_db
def test_export_skips_withdrawn_reports():
    job = ExtractionJobFactory.create()
    language = LanguageFactory.create(code="en")
    live_report = ReportFactory.create(language=language)
    withdrawn_report = ReportFactory.create(language=language)
    live_instance = ExtractionInstanceFactory.create(
        task__job=job, report=live_report, is_processed=True
    )
    ExtractionInstanceFactory.create(task__job=job, report=withdrawn_report, is_processed=True)
    Report.objects.filter(pk=withdrawn_report.pk).update(withdrawn_at=timezone.now())

    sheet = load_workbook(BytesIO(export_extraction_results(job).save()))["Results"]
    rows = list(sheet.iter_rows(values_only=True))

    assert rows[0] == ("instance_id", "report_id", "is_processed")
    assert rows[1:] == [(live_instance.pk, live_report.pk, "yes")]
    # Both instance rows survive; only the export skips the withdrawn one.
    assert ExtractionInstance.objects.filter(task__job=job).count() == 2


@pytest.mark.django_db
def test_download_keeps_text_and_numbers(client: Client):
    job = ExtractionJobFactory.create()
    output = {
        "=1+1": "=1+1",
        "id": "0012345",
        "note": "none;\n@SUM(1)",
        "codes": ["=1+1", "A-1"],
        "values": [1, -2.5],
        "change": -5,
        "size": 1.5,
        "malignant": False,
        "missing": None,
    }
    for name in output:
        OutputFieldFactory.create(job=job, name=name)
    report = ReportFactory.create(language=LanguageFactory.create(code="en"))
    ExtractionInstanceFactory.create(task__job=job, report=report, is_processed=True, output=output)
    client.force_login(job.owner)

    response = client.get(reverse("extraction_result_download", args=[job.pk]))

    header, row = load_workbook(BytesIO(response.content))["Results"].iter_rows()
    assert [cell.value for cell in header[3:]] == list(output)
    assert {cell.data_type for cell in header} == {"s"}
    assert [(cell.data_type, cell.value) for cell in row[3:]] == [
        ("s", "=1+1"),
        ("s", "0012345"),
        ("s", "none;\n@SUM(1)"),
        ("s", "=1+1; A-1"),
        ("s", "1; -2.5"),
        ("n", -5),
        ("n", 1.5),
        ("s", "no"),
        ("n", None),
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("output", [{"field": None}, {}, None])
@pytest.mark.parametrize(
    "output_type,is_array,number_format",
    [
        (OutputType.TEXT, False, "@"),
        (OutputType.SELECTION, False, "@"),
        (OutputType.BOOLEAN, False, "@"),
        (OutputType.NUMERIC, True, "@"),
        (OutputType.NUMERIC, False, "General"),
    ],
)
def test_missing_value_has_cell_format_of_field(
    output: dict | None, output_type: OutputType, is_array: bool, number_format: str
):
    job = ExtractionJobFactory.create()
    OutputFieldFactory.create(job=job, name="field", output_type=output_type, is_array=is_array)
    report = ReportFactory.create(language=LanguageFactory.create(code="en"))
    ExtractionInstanceFactory.create(task__job=job, report=report, output=output)

    sheet = load_workbook(BytesIO(export_extraction_results(job).save()))["Results"]

    assert (sheet["D2"].value, sheet["D2"].number_format) == (None, number_format)


@pytest.mark.django_db
def test_download_with_too_many_rows_shows_error(client: Client, mocker: MockerFixture):
    mocker.patch("radis.core.utils.excel_export.MAX_ROWS", 2)
    job = ExtractionJobFactory.create()
    language = LanguageFactory.create(code="en")
    for _ in range(2):
        ExtractionInstanceFactory.create(
            task__job=job, report=ReportFactory.create(language=language)
        )
    client.force_login(job.owner)

    response = client.get(reverse("extraction_result_download", args=[job.pk]))

    assert response.status_code == 302
    assert response["Location"] == job.get_absolute_url()
    (message,) = get_messages(response.wsgi_request)
    assert "can't be downloaded" in str(message)
