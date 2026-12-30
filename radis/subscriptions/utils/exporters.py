from collections.abc import Iterator
from typing import Any

from django.db.models import QuerySet
from django.utils import timezone

from radis.core.utils.excel_export import ExcelExport
from radis.extractions.models import OutputField
from radis.extractions.utils.exporters import get_field_value
from radis.subscriptions.models import SubscribedItem, Subscription


def export_subscribed_items(
    subscription: Subscription, queryset: QuerySet[SubscribedItem]
) -> ExcelExport:
    """Export the extraction results of the items in the (already filtered) queryset."""
    # One query for both, so that the columns stay aligned with the results,
    # which are stored by the primary key of the field.
    fields = list(subscription.output_fields.order_by("pk"))

    export = ExcelExport()
    export.add_sheet(
        "Extractions",
        [
            "subscribed_item_id",
            "report_id",
            "document_id",
            "patient_id",
            "study_date",
            "study_description",
            "modalities",
            *(field.name for field in fields),
        ],
        _iter_rows(queryset, fields),
    )
    return export


def _iter_rows(
    queryset: QuerySet[SubscribedItem], fields: list[OutputField]
) -> Iterator[list[Any]]:
    items = queryset.select_related("report").prefetch_related("report__modalities")

    for item in items.iterator(chunk_size=1000):
        report = item.report
        results = item.extraction_results or {}
        yield [
            item.pk,
            report.pk,
            report.document_id,
            report.patient_id,
            timezone.localdate(report.study_datetime),
            report.study_description,
            ",".join(sorted(modality.code for modality in report.modalities.all())),
            *(get_field_value(field, results.get(str(field.pk))) for field in fields),
        ]
