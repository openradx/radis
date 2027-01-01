from __future__ import annotations

from typing import Any, Protocol, cast, runtime_checkable

from adit_radis_shared.common.mixins import PageSizeSelectMixin
from adit_radis_shared.common.types import AuthenticatedHttpRequest
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.messages.views import SuccessMessageMixin
from django.core.exceptions import PermissionDenied, SuspiciousOperation
from django.db import IntegrityError
from django.db.models import Count, Q, QuerySet
from django.forms import ModelForm, modelform_factory
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse_lazy
from django.views.generic import CreateView, DeleteView, ListView, UpdateView, View
from django.views.generic.detail import SingleObjectMixin
from django_htmx.http import HttpResponseClientRefresh, trigger_client_event
from django_tables2 import SingleTableView

from radis.core.utils.excel_export import TooManyRowsError, create_excel_response
from radis.reports.models import Report

from .filters import CollectionFilter
from .models import Collection
from .tables import CollectionTable
from .utils.exporters import export_collection

LAST_USED_COLLECTION_PREFERENCE = "last_used_collection"


def _get_report_in_active_group(request: AuthenticatedHttpRequest, report_id: int) -> Report:
    """Resolve a report the way the report views do: through the user's active group,
    and only while it is not withdrawn.

    Reports outside that group are invisible elsewhere in RADIS, so they must not be
    reachable by id here either (the collection page renders the report body).
    """
    active_group = request.user.active_group
    if active_group is None:
        raise PermissionDenied("An active group is required to add reports to a collection.")
    return get_object_or_404(Report.objects.live(), id=report_id, groups=active_group)


@runtime_checkable
class AnnotatedCollection(Protocol):
    has_report: bool


class CollectionListView(LoginRequiredMixin, SingleTableView):
    model = Collection
    table_class = CollectionTable
    filterset_class = CollectionFilter
    paginate_by = 30
    request: AuthenticatedHttpRequest

    def get_template_names(self) -> list[str]:
        if self.request.htmx:
            return ["collections/_collection_list.html"]
        return ["collections/collection_list.html"]

    def get_queryset(self) -> QuerySet[Collection]:
        return (
            Collection.objects.filter(owner=self.request.user)
            .prefetch_related("reports")
            .annotate(num_reports=Count("reports", filter=Q(reports__withdrawn_at__isnull=True)))
        )


class CollectionCreateView(
    LoginRequiredMixin,
    CreateView,
):
    model = Collection
    template_name = "collections/_collection_create.html"
    form_class = modelform_factory(Collection, fields=["name"])

    def form_valid(self, form: ModelForm[Collection]) -> HttpResponse:
        form.instance.owner = self.request.user
        try:
            self.object = form.save()
        except IntegrityError as err:
            if "unique_collection_name_per_user" in str(err):
                form.add_error("name", "A collection with this name already exists.")
                return self.form_invalid(form)
            raise err

        response = HttpResponse(status=204)
        return trigger_client_event(response, "collectionListChanged")


class CollectionUpdateView(LoginRequiredMixin, UpdateView):
    model = Collection
    template_name = "collections/_collection_update.html"
    form_class = modelform_factory(Collection, fields=["name"])

    def get_queryset(self) -> QuerySet[Collection]:
        return super().get_queryset().filter(owner=self.request.user)

    def form_valid(self, form: ModelForm[Collection]) -> HttpResponse:
        form.instance.owner = self.request.user
        try:
            self.object = form.save()
        except IntegrityError as err:
            if "unique_collection_name_per_user" in str(err):
                form.add_error("name", "A collection with this name already exists.")
                return self.form_invalid(form)
            raise err

        return HttpResponseClientRefresh()


class CollectionDeleteView(LoginRequiredMixin, SuccessMessageMixin, DeleteView):
    model = Collection
    success_url = reverse_lazy("collection_list")
    success_message = "Collection successfully deleted"

    def get_queryset(self) -> QuerySet[Collection]:
        return super().get_queryset().filter(owner=self.request.user)


class CollectionExportView(LoginRequiredMixin, SingleObjectMixin, View):
    model = Collection
    request: AuthenticatedHttpRequest

    def get_queryset(self):
        if self.request.user.is_staff:
            return self.model.objects.all()
        return self.model.objects.filter(owner=self.request.user)

    def get(self, request, *args, **kwargs):
        # by overriding get() we have to call get_object() ourselves
        collection = cast(Collection, self.get_object())
        self.object = collection

        try:
            export = export_collection(collection)
        except TooManyRowsError as err:
            messages.error(request, f"The collection can't be exported. {err}")
            if collection.owner != request.user:
                # Staff can export the collections of others, but not open them
                return redirect("collection_list")
            return redirect("collection_detail", pk=collection.pk)

        return create_excel_response(export, f"collection_{collection.pk}.xlsx")


class CollectionDetailView(
    LoginRequiredMixin,
    PageSizeSelectMixin,
    SingleObjectMixin,
    ListView,
):
    def get(self, request: HttpRequest, *args: Any, **kwargs: Any):
        self.object = self.get_object(queryset=Collection.objects.filter(owner=self.request.user))
        return super().get(request)

    def get_template_names(self) -> list[str]:
        request = cast(AuthenticatedHttpRequest, self.request)
        if request.htmx:
            return ["collections/_collection_detail.html"]
        return ["collections/collection_detail.html"]

    def get_queryset(self) -> QuerySet[Report]:
        return cast(Collection, self.object).reports.live()  # type: ignore[attr-defined]

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        context["collection"] = context["object"]
        context["reports"] = context["object_list"]
        return context


class CollectionSelectView(LoginRequiredMixin, View):
    def get(self, request: AuthenticatedHttpRequest, report_id: int) -> HttpResponse:
        addable_collections: list[Collection] = []
        removable_collections: list[Collection] = []
        collections = (
            Collection.objects.get_queryset().filter(owner=request.user).with_has_report(report_id)
        )
        for collection in collections:
            assert isinstance(collection, AnnotatedCollection)
            if collection.has_report:
                removable_collections.append(collection)
            else:
                addable_collections.append(collection)

        last_used_collection = request.user.preferences.get(LAST_USED_COLLECTION_PREFERENCE)

        return render(
            request,
            "collections/_collection_select.html",
            {
                "report_id": report_id,
                "addable_collections": addable_collections,
                "removable_collections": removable_collections,
                "last_used_collection": last_used_collection,
            },
        )

    def post(self, request: AuthenticatedHttpRequest, report_id: int) -> HttpResponse:
        action = request.POST.get("action")
        collection_id = request.POST.get("collection")

        collection = get_object_or_404(
            Collection.objects.filter(owner=request.user), pk=collection_id
        )

        response = HttpResponse(status=200)
        if action == "add":
            report = _get_report_in_active_group(request, report_id)
            if collection.reports.contains(report):
                raise SuspiciousOperation

            collection.reports.add(report)
            request.user.preferences[LAST_USED_COLLECTION_PREFERENCE] = collection.pk
            # Saving all fields could undo what an admin changes at the same time, such as a
            # deactivation.
            request.user.save(update_fields=["preferences"])
            response = trigger_client_event(response, f"collectedReportsChanged_{collection.pk}")
            response = trigger_client_event(response, f"collectionsOfReportChanged_{report_id}")
        elif action == "remove":
            # Removing only needs the report to be in the user's own collection, which
            # keeps reports collected under another active group removable.
            report = get_object_or_404(Report, id=report_id)
            if not collection.reports.contains(report):
                raise SuspiciousOperation

            collection.reports.remove(report)
            response = trigger_client_event(response, f"collectedReportsChanged_{collection.pk}")
            response = trigger_client_event(response, f"collectionsOfReportChanged_{report_id}")
        else:
            raise SuspiciousOperation(f"Invalid action: {action}")

        return response


class CollectionCountBadgeView(LoginRequiredMixin, View):
    def get(self, request: AuthenticatedHttpRequest, report_id: int) -> HttpResponse:
        # The badge is rendered next to reports the user can see and next to reports
        # already in one of the user's collections; any other id, and a withdrawn
        # report, is not found.
        visible = Q(collections__owner=request.user)
        if request.user.active_group is not None:
            visible |= Q(groups=request.user.active_group)
        report = get_object_or_404(Report.objects.live().filter(visible).distinct(), id=report_id)
        collection_count = Collection.objects.filter(
            owner=request.user, reports__id=report.pk
        ).count()
        return render(
            request,
            "collections/_collection_count_badge.html",
            {"report": report, "collection_count": collection_count},
        )


class CollectedReportRemoveView(LoginRequiredMixin, View):
    def post(self, request: AuthenticatedHttpRequest, pk: int, report_id: int) -> HttpResponse:
        collection = get_object_or_404(Collection.objects.filter(owner=request.user), pk=pk)
        report = get_object_or_404(Report, id=report_id)

        if not collection.reports.contains(report):
            raise SuspiciousOperation

        collection.reports.remove(report)

        return HttpResponseClientRefresh()
