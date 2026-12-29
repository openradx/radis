from collections.abc import Iterator
from typing import Any

from django.db.models import QuerySet
from django.utils import timezone

from radis.core.utils.excel_export import ExcelExport
from radis.subscriptions.models import SubscribedItem, Subscription


def export_subscribed_items(
    subscription: Subscription, queryset: QuerySet[SubscribedItem]
) -> ExcelExport:
    """Export the extraction results of the items in the (already filtered) queryset."""
    # One query for both, so that the columns stay aligned with the results,
    # which are stored by the primary key of the field.
    fields = list(subscription.output_fields.order_by("pk").values_list("pk", "name"))

    export = ExcelExport()
    export.add_sheet(
        "Extractions",
        [
            "subscribed_item_id",
            "report_id",
            "patient_id",
            "study_date",
            "study_description",
            "modalities",
            *(name for _, name in fields),
        ],
        _iter_rows(queryset, [str(pk) for pk, _ in fields]),
    )
    return export


def _iter_rows(queryset: QuerySet[SubscribedItem], field_keys: list[str]) -> Iterator[list[Any]]:
    items = queryset.select_related("report").prefetch_related("report__modalities")

    for item in items.iterator(chunk_size=1000):
        report = item.report
        results = item.extraction_results or {}
        yield [
            item.pk,
            report.pk,
            report.patient_id,
            timezone.localdate(report.study_datetime),
            report.study_description,
            ",".join(sorted(modality.code for modality in report.modalities.all())),
            *(results.get(key) for key in field_keys),
        ]
