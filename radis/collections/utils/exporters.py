from collections.abc import Iterator
from typing import Any

from django.utils import timezone

from radis.core.utils.excel_export import ExcelExport

from ..models import Collection


def export_collection(collection: Collection) -> ExcelExport:
    export = ExcelExport()
    export.add_sheet(
        "Reports",
        [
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
        ],
        _iter_rows(collection),
    )
    return export


def _iter_rows(collection: Collection) -> Iterator[list[Any]]:
    reports = collection.reports.live().prefetch_related("modalities")  # type: ignore[attr-defined]

    for report in reports.iterator(chunk_size=1000):
        yield [
            report.document_id,
            report.pacs_name,
            report.patient_id,
            report.patient_birth_date,
            timezone.localdate(report.study_datetime),
            report.study_description,
            report.study_instance_uid,
            report.accession_number,
            ", ".join(modality.code for modality in report.modalities.all()),
            report.body,
        ]
