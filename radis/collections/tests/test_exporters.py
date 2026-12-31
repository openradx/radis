"""Tests for ``export_collection`` (radis/collections/utils/exporters.py).

The view-level test only asserts the HTTP MIME type; here we actually open the
produced workbook with openpyxl and verify the header row plus the cell values
of collected reports (document fields, formatted dates, modalities).
"""

from datetime import UTC, date, datetime
from io import BytesIO

import pytest
from adit_radis_shared.accounts.factories import UserFactory
from django.utils import timezone
from openpyxl import load_workbook
from openpyxl.worksheet.worksheet import Worksheet

from radis.collections.factories import CollectionFactory
from radis.collections.utils.exporters import export_collection
from radis.reports.factories import LanguageFactory, ReportFactory
from radis.reports.models import Report

EXPECTED_HEADER = [
    "Document ID",
    "PACS",
    "Patient ID",
    "Patient Birth Date",
    "Study Date",
    "Study Description",
    "Study Instance UID",
    "Accession Number",
    "Modalities",
    "Content",
]


def _load_sheet(collection) -> Worksheet:
    return load_workbook(BytesIO(export_collection(collection).save()))["Reports"]


@pytest.mark.django_db
def test_export_header_row():
    collection = CollectionFactory.create(owner=UserFactory.create())
    ws = _load_sheet(collection)

    header = [cell.value for cell in ws[1]]
    assert header == EXPECTED_HEADER


@pytest.mark.django_db
def test_export_report_cell_values():
    language = LanguageFactory.create(code="en")
    report = ReportFactory.create(
        language=language,
        document_id="0012345",
        pacs_name="Test PACS",
        patient_id="PAT-12345",
        patient_birth_date=date(1980, 1, 15),
        study_datetime=datetime(2024, 3, 15, 10, 30, tzinfo=UTC),
        study_description="CT Thorax",
        study_instance_uid="1.2.3.4.5",
        accession_number="ACC-9999",
        body="Findings: no acute abnormality.",
        modalities=["CT", "PT"],
    )
    collection = CollectionFactory.create(owner=UserFactory.create())
    collection.reports.add(report)

    ws = _load_sheet(collection)

    # Exactly one data row beneath the header.
    rows = list(ws.iter_rows(min_row=2, values_only=True))
    assert len(rows) == 1
    row = rows[0]
    by_col = dict(zip(EXPECTED_HEADER, row))

    assert by_col["Document ID"] == "0012345"
    assert by_col["PACS"] == "Test PACS"
    assert by_col["Patient ID"] == "PAT-12345"
    assert by_col["Patient Birth Date"] == datetime(1980, 1, 15)
    assert by_col["Study Date"] == datetime(2024, 3, 15)
    assert by_col["Study Description"] == "CT Thorax"
    assert by_col["Study Instance UID"] == "1.2.3.4.5"
    assert by_col["Accession Number"] == "ACC-9999"
    # Modalities are joined with ", " in insertion order.
    modalities = by_col["Modalities"]
    assert isinstance(modalities, str)
    assert set(modalities.split(", ")) == {"CT", "PT"}
    assert by_col["Content"] == "Findings: no acute abnormality."


@pytest.mark.django_db
def test_export_multiple_reports_all_present():
    language = LanguageFactory.create(code="en")
    report1 = ReportFactory.create(language=language, patient_id="PAT-AAA")
    report2 = ReportFactory.create(language=language, patient_id="PAT-BBB")
    collection = CollectionFactory.create(owner=UserFactory.create())
    collection.reports.add(report1, report2)

    ws = _load_sheet(collection)

    rows = list(ws.iter_rows(min_row=2, values_only=True))
    pid_col = EXPECTED_HEADER.index("Patient ID")
    patient_ids = {str(row[pid_col]) for row in rows}
    assert patient_ids == {"PAT-AAA", "PAT-BBB"}


@pytest.mark.django_db
def test_export_empty_collection_has_header_only():
    collection = CollectionFactory.create(owner=UserFactory.create())
    ws = _load_sheet(collection)

    header = [cell.value for cell in ws[1]]
    assert header == EXPECTED_HEADER
    rows = list(ws.iter_rows(min_row=2, values_only=True))
    assert rows == []


@pytest.mark.django_db
def test_export_collection_skips_withdrawn_reports():
    user = UserFactory.create(is_active=True)
    collection = CollectionFactory.create(owner=user)
    language = LanguageFactory.create(code="en")
    live = ReportFactory.create(language=language, patient_id="live-patient")
    withdrawn = ReportFactory.create(language=language, patient_id="withdrawn-patient")
    collection.reports.add(live, withdrawn)
    Report.objects.filter(pk=withdrawn.pk).update(withdrawn_at=timezone.now())

    ws = _load_sheet(collection)

    pid_col = EXPECTED_HEADER.index("Patient ID")
    patient_ids = [row[pid_col] for row in ws.iter_rows(min_row=2, values_only=True)]
    assert patient_ids == ["live-patient"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "text", ["=1+1", "#N/A", "- item", "+1", "@name", "00123", "1E5", "TRUE", ""]
)
def test_export_writes_report_fields_as_unchanged_text(text):
    report = ReportFactory.create(
        language=LanguageFactory.create(code="en"), study_description=text, body=text
    )
    collection = CollectionFactory.create(owner=UserFactory.create())
    collection.reports.add(report)

    ws = _load_sheet(collection)

    for column in ("Study Description", "Content"):
        cell = ws.cell(row=2, column=EXPECTED_HEADER.index(column) + 1)
        assert (cell.value or "") == text
        if text:
            assert cell.data_type == "s"
            assert cell.quotePrefix


@pytest.mark.django_db
def test_export_notes_what_a_cell_cannot_hold():
    report = ReportFactory.create(
        language=LanguageFactory.create(code="en"), study_description="a\x0bb", body="x" * 40_000
    )
    collection = CollectionFactory.create(owner=UserFactory.create())
    collection.reports.add(report)

    workbook = load_workbook(BytesIO(export_collection(collection).save()))

    assert str(workbook["Reports"]["J2"].value).endswith("it has 40,000 characters.]")
    assert [cell.value for cell in workbook["Notes"]["B"]] == ["Cell", "F2", "J2"]
