from collections.abc import Iterator
from typing import Any

from radis.core.utils.excel_export import ExcelExport
from radis.extractions.models import ExtractionInstance, ExtractionJob


def export_extraction_results(job: ExtractionJob) -> ExcelExport:
    field_names = list(job.output_fields.order_by("pk").values_list("name", flat=True))

    export = ExcelExport()
    export.add_sheet(
        "Results",
        ["instance_id", "report_id", "is_processed", *field_names],
        _iter_rows(job, field_names),
    )
    return export


def _iter_rows(job: ExtractionJob, field_names: list[str]) -> Iterator[list[Any]]:
    # output holds values extracted from the report text, so a withdrawn report's
    # row is hidden like the report itself.
    instances = (
        ExtractionInstance.objects.filter(task__job=job, report__withdrawn_at__isnull=True)
        .order_by("pk")
        .values_list("pk", "report_id", "is_processed", "output")
    )

    for instance_id, report_id, is_processed, output in instances.iterator():
        values = output or {}
        yield [instance_id, report_id, is_processed, *(values.get(name) for name in field_names)]
