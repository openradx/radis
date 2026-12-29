"""Tests for the CSV export of extraction results."""

import csv
import io

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from radis.extractions.factories import (
    ExtractionInstanceFactory,
    ExtractionJobFactory,
    OutputFieldFactory,
)
from radis.extractions.models import ExtractionInstance
from radis.extractions.utils.csv_export import iter_extraction_result_rows
from radis.reports.factories import LanguageFactory, ReportFactory
from radis.reports.models import Report


@pytest.mark.django_db
def test_iter_extraction_result_rows_skips_withdrawn_reports():
    job = ExtractionJobFactory.create()
    language = LanguageFactory.create(code="en")
    live_report = ReportFactory.create(language=language)
    withdrawn_report = ReportFactory.create(language=language)
    live_instance = ExtractionInstanceFactory.create(
        task__job=job, report=live_report, is_processed=True
    )
    ExtractionInstanceFactory.create(task__job=job, report=withdrawn_report, is_processed=True)
    Report.objects.filter(pk=withdrawn_report.pk).update(withdrawn_at=timezone.now())

    rows = list(iter_extraction_result_rows(job))

    assert rows[0] == ["instance_id", "report_id", "is_processed"]
    assert rows[1:] == [[str(live_instance.pk), str(live_report.pk), "yes"]]
    # Both instance rows survive; only the export skips the withdrawn one.
    assert ExtractionInstance.objects.filter(task__job=job).count() == 2


@pytest.mark.django_db
def test_extraction_result_download_has_no_formula_for_other_separators(client: Client):
    job = ExtractionJobFactory.create()
    output = {
        "size;=1+1": "5 mm;=1+1",
        "side\t=1+1": "left\r\n=1+1",
        "note": 'none; "=1+1"',
        "codes": ["A-1;=1+1", "=1+1"],
        "change": -5,
    }
    for name in output:
        OutputFieldFactory.create(job=job, name=name)
    report = ReportFactory.create(language=LanguageFactory.create(code="en"))
    instance = ExtractionInstanceFactory.create(
        task__job=job, report=report, is_processed=True, output=output
    )
    client.force_login(job.owner)

    response = client.get(reverse("extraction_result_download", args=[job.pk]))

    body = response.getvalue().decode("utf-8-sig")  # type: ignore[attr-defined]
    for delimiter in (",", ";", "\t"):
        rows = csv.reader(io.StringIO(body, newline=""), delimiter=delimiter)
        cells = [cell for row in rows for cell in row]
        assert not [cell for cell in cells if cell.lstrip(' "').startswith(("=", "+", "-", "@"))]

    header, row = csv.reader(io.StringIO(body, newline=""))
    assert header[3:] == ["size;'=1+1", "side\t'=1+1", "note", "codes", "change"]
    assert row == [
        str(instance.pk),
        str(report.pk),
        "yes",
        "5 mm;'=1+1",
        "left\r\n'=1+1",
        'none;\' "=1+1"',
        "['A-1;'=1+1', '=1+1']",
        "'-5",
    ]
