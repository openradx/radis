from collections.abc import Iterator
from typing import Any

from django.utils import timezone

from radis.core.utils.excel_export import ExcelExport
from radis.extractions.models import ExtractionInstance, ExtractionJob, OutputField, OutputType


def export_extraction_results(job: ExtractionJob) -> ExcelExport:
    fields = list(job.output_fields.order_by("pk"))

    export = ExcelExport()
    export.add_sheet(
        "Results",
        [
            "instance_id",
            "report_id",
            "document_id",
            "study_date",
            "is_processed",
            *(field.name for field in fields),
        ],
        _iter_rows(job, fields),
    )
    return export


def get_field_value(field: OutputField, value: Any) -> Any:
    """Return what to export for the extracted value of a field.

    A missing value becomes an empty text, except for a number, so that its cell keeps what a user
    fills in as text, e.g. an ID with leading zeros.
    """
    is_number = field.output_type == OutputType.NUMERIC and not field.is_array
    return "" if value is None and not is_number else value


def _iter_rows(job: ExtractionJob, fields: list[OutputField]) -> Iterator[list[Any]]:
    # output holds values extracted from the report text, so a withdrawn report's
    # row is hidden like the report itself.
    instances = (
        ExtractionInstance.objects.filter(task__job=job, report__withdrawn_at__isnull=True)
        .order_by("pk")
        .values_list(
            "pk",
            "report_id",
            "report__document_id",
            "report__study_datetime",
            "is_processed",
            "output",
        )
    )

    for (
        instance_id,
        report_id,
        document_id,
        study_datetime,
        is_processed,
        output,
    ) in instances.iterator():
        values = output or {}
        yield [
            instance_id,
            report_id,
            document_id,
            timezone.localdate(study_datetime),
            is_processed,
            *(get_field_value(field, values.get(field.name)) for field in fields),
        ]
