from logging import getLogger
from typing import Any, cast

from adit_radis_shared.accounts.models import User
from adit_radis_shared.common.mixins import (
    PageSizeSelectMixin,
    RelatedFilterMixin,
    RelatedPaginationMixin,
)
from adit_radis_shared.common.types import AuthenticatedHttpRequest
from django.contrib import messages
from django.contrib.auth.mixins import (
    LoginRequiredMixin,
    PermissionRequiredMixin,
    UserPassesTestMixin,
)
from django.contrib.messages.views import SuccessMessageMixin
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Q, QuerySet
from django.forms.models import BaseInlineFormSet
from django.http import HttpResponse, HttpResponseRedirect
from django.shortcuts import redirect
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.text import slugify
from django.views.generic import CreateView, DeleteView, DetailView, UpdateView
from django_tables2 import SingleTableView

from radis.core.utils.excel_export import TooManyRowsError, create_excel_response
from radis.subscriptions.filters import SubscribedItemFilter, SubscriptionFilter
from radis.subscriptions.tables import SubscriptionTable

from .forms import (
    FilterQuestionFormSet,
    OutputFieldFormSet,
    SubscriptionForm,
)
from .models import SubscribedItem, Subscription
from .utils.exporters import export_subscribed_items

logger = getLogger(__name__)


class SubscriptionListView(LoginRequiredMixin, SingleTableView):
    model = Subscription
    table_class = SubscriptionTable
    filterset_class = SubscriptionFilter
    paginate_by = 30
    request: AuthenticatedHttpRequest

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        return context

    def get_queryset(self) -> QuerySet[Subscription]:
        live_item = Q(items__report__withdrawn_at__isnull=True)
        return (
            Subscription.objects.filter(owner=self.request.user)
            .annotate(num_reports=Count("items", filter=live_item))
            .annotate(
                num_new_reports=Count(
                    "items",
                    filter=live_item
                    & (
                        Q(items__created_at__gt=F("last_viewed_at"))
                        | Q(last_viewed_at__isnull=True)
                    ),
                )
            )
            .order_by("-created_at")
        )


class SubscriptionDetailView(LoginRequiredMixin, DetailView):
    model = Subscription
    template_name = "subscriptions/subscription_detail.html"

    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .filter(owner=self.request.user)
            .prefetch_related("filter_questions", "output_fields")
        )


class SubscriptionCreateView(
    LoginRequiredMixin, PermissionRequiredMixin, UserPassesTestMixin, CreateView
):
    template_name = "subscriptions/subscription_create.html"
    form_class = SubscriptionForm
    success_url = reverse_lazy("subscription_list")
    permission_required = "subscriptions.add_subscription"
    permission_denied_message = "You must be logged in and have an active group"
    request: AuthenticatedHttpRequest

    def test_func(self) -> bool | None:
        return self.request.user.active_group is not None

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        ctx = super().get_context_data(**kwargs)
        if self.request.POST:
            ctx["filter_formset"] = FilterQuestionFormSet(self.request.POST)
            ctx["output_formset"] = OutputFieldFormSet(self.request.POST)
        else:
            ctx["filter_formset"] = FilterQuestionFormSet()
            ctx["output_formset"] = OutputFieldFormSet()
        return ctx

    @transaction.atomic()
    def form_valid(self, form) -> HttpResponse:
        ctx = self.get_context_data()
        filter_formset: BaseInlineFormSet = ctx["filter_formset"]
        output_formset: BaseInlineFormSet = ctx["output_formset"]
        if filter_formset.is_valid() and output_formset.is_valid():
            user = self.request.user
            form.instance.owner = user
            active_group = user.active_group
            form.instance.group = active_group

            try:
                self.object: Subscription = form.save()
            except IntegrityError as e:
                if "unique_subscription_name_per_user" in str(e):
                    form.add_error("name", "A subscription with this name already exists.")
                    return self.form_invalid(form)
                raise e

            filter_formset.instance = self.object
            filter_formset.save()

            output_formset.instance = self.object
            output_formset.save()
            return HttpResponseRedirect(self.get_success_url())
        else:
            return self.form_invalid(form)


class SubscriptionUpdateView(LoginRequiredMixin, UpdateView):
    template_name = "subscriptions/subscription_update.html"
    form_class = SubscriptionForm
    model = Subscription
    request: AuthenticatedHttpRequest

    def get_success_url(self):
        return reverse("subscription_detail", kwargs={"pk": self.object.pk})

    def get_queryset(self) -> QuerySet[Subscription]:
        return (
            super()
            .get_queryset()
            .filter(owner=self.request.user)
            .prefetch_related("filter_questions", "output_fields")
        )

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        ctx = super().get_context_data(**kwargs)
        if self.request.POST:
            ctx["filter_formset"] = FilterQuestionFormSet(self.request.POST, instance=self.object)
            ctx["output_formset"] = OutputFieldFormSet(self.request.POST, instance=self.object)
        else:
            ctx["filter_formset"] = FilterQuestionFormSet(instance=self.object)
            ctx["output_formset"] = OutputFieldFormSet(instance=self.object)
        ctx["filter_formset"].extra = 0  # no additional empty form when editing
        ctx["output_formset"].extra = 0
        return ctx

    @transaction.atomic()
    def form_valid(self, form) -> HttpResponse:
        ctx = self.get_context_data()
        filter_formset = ctx["filter_formset"]
        output_formset = ctx["output_formset"]
        if filter_formset.is_valid() and output_formset.is_valid():
            try:
                self.object = form.save()
            except IntegrityError as e:
                if "unique_subscription_name_per_user" in str(e):
                    form.add_error("name", "A subscription with this name already exists.")
                    return self.form_invalid(form)
                raise e

            filter_formset.instance = self.object
            filter_formset.save()

            output_formset.instance = self.object
            output_formset.save()

            return super().form_valid(form)
        else:
            return self.form_invalid(form)


class SubscriptionDeleteView(LoginRequiredMixin, SuccessMessageMixin, DeleteView):
    model = Subscription
    success_url = reverse_lazy("subscription_list")
    success_message = "Subscription successfully deleted"

    def get_queryset(self) -> QuerySet[Subscription]:
        return super().get_queryset().filter(owner=self.request.user)


class SubscriptionInboxView(
    LoginRequiredMixin,
    RelatedPaginationMixin,
    RelatedFilterMixin,
    PageSizeSelectMixin,
    DetailView,
):
    model = Subscription
    template_name = "subscriptions/subscription_inbox.html"
    filterset_class = SubscribedItemFilter
    paginate_by = 10
    page_sizes = [10, 25, 50]

    def get_queryset(self) -> QuerySet[Subscription]:
        """Owner's subscriptions; staff can access all (consistent with the
        extraction results download)."""
        assert self.model
        model = cast(type[Subscription], self.model)
        user = cast(User, self.request.user)
        if user.is_staff:
            return model.objects.all()
        return model.objects.filter(owner=self.request.user)

    def get(self, request, *args, **kwargs):
        response = super().get(request, *args, **kwargs)
        self._update_last_viewed_at()
        return response

    def _update_last_viewed_at(self) -> None:
        """Mark the subscription as viewed by updating last_viewed_at timestamp.

        Only the owner's visit counts: a staff member viewing another user's
        inbox must not clear the owner's "new reports" indicator.
        """
        subscription = cast(Subscription, self.object)
        if subscription.owner_id != self.request.user.pk:
            return
        subscription.last_viewed_at = timezone.now()
        subscription.save(update_fields=["last_viewed_at"])

    def get_ordering(self) -> str:
        """Get the ordering from query parameters, defaulting to -created_at."""
        sort_by = self.request.GET.get("sort_by", "created_at")
        order = self.request.GET.get("order", "desc")

        # Define allowed sort fields to prevent injection
        allowed_fields = {
            "created_at": "created_at",
            "study_date": "report__study_datetime",
        }

        # Validate sort_by parameter
        if sort_by not in allowed_fields:
            sort_by = "created_at"

        # Validate order parameter
        if order not in ["asc", "desc"]:
            order = "desc"

        field = allowed_fields[sort_by]
        return field if order == "asc" else f"-{field}"

    def get_related_queryset(self) -> QuerySet[SubscribedItem]:
        subscription = cast(Subscription, self.get_object())
        ordering = self.get_ordering()
        return (
            SubscribedItem.objects.filter(subscription_id=subscription.pk)
            .filter(report__withdrawn_at__isnull=True)
            .select_related("subscription")
            .prefetch_related(
                "report",
                "subscription__output_fields",
            )
            .order_by(ordering)
        )

    def get_filter_queryset(self) -> QuerySet[SubscribedItem]:
        return self.get_related_queryset()

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)

        # Get validated sort parameters
        sort_by = self.request.GET.get("sort_by", "created_at")
        order = self.request.GET.get("order", "desc")

        # Define allowed sort fields (same as in get_ordering)
        allowed_fields = {
            "created_at": "created_at",
            "study_date": "report__study_datetime",
        }

        # Validate and default if invalid
        if sort_by not in allowed_fields:
            sort_by = "created_at"
        if order not in ["asc", "desc"]:
            order = "desc"

        # Add validated sort parameters to context for template rendering
        context["current_sort_by"] = sort_by
        context["current_order"] = order

        return context


class SubscriptionInboxDownloadView(LoginRequiredMixin, RelatedFilterMixin, DetailView):
    """Download subscription inbox items as Excel file.

    Applies the same filters as SubscriptionInboxView (ignoring pagination),
    but additionally excludes items without extraction results — the download
    is an export of extracted data, so filter-only items are omitted.
    """

    model = Subscription
    filterset_class = SubscribedItemFilter
    request: AuthenticatedHttpRequest

    def get_queryset(self) -> QuerySet[Subscription]:
        """Owner's subscriptions; staff can access all (consistent with the
        extraction results download)."""
        assert self.model
        model = cast(type[Subscription], self.model)
        user = cast(User, self.request.user)
        if user.is_staff:
            return model.objects.all()
        return model.objects.filter(owner=self.request.user)

    def get_ordering(self) -> str:
        """Get the ordering from query parameters (same logic as SubscriptionInboxView)."""
        sort_by = self.request.GET.get("sort_by", "created_at")
        order = self.request.GET.get("order", "desc")

        # Define allowed sort fields to prevent injection
        allowed_fields = {
            "created_at": "created_at",
            "study_date": "report__study_datetime",
        }

        # Validate sort_by parameter
        if sort_by not in allowed_fields:
            sort_by = "created_at"

        # Validate order parameter
        if order not in ["asc", "desc"]:
            order = "desc"

        field = allowed_fields[sort_by]
        return field if order == "asc" else f"-{field}"

    def get_related_queryset(self) -> QuerySet[SubscribedItem]:
        """Build queryset matching the inbox view (for filtering)."""
        subscription = cast(Subscription, self.get_object())
        ordering = self.get_ordering()
        return (
            SubscribedItem.objects.filter(subscription_id=subscription.pk)
            .filter(report__withdrawn_at__isnull=True)
            .exclude(extraction_results__isnull=True)  # Only items with results
            .exclude(extraction_results={})  # Only items with non-empty results
            .select_related("subscription")
            .prefetch_related(
                "report",
                "report__modalities",
                "subscription__output_fields",
            )
            .order_by(ordering)
        )

    def get_filter_queryset(self) -> QuerySet[SubscribedItem]:
        """Required by RelatedFilterMixin."""
        return self.get_related_queryset()

    def get(self, _request: AuthenticatedHttpRequest, *_args, **_kwargs) -> HttpResponse:
        subscription = cast(Subscription, self.get_object())

        # Manually instantiate the filterset to apply filters
        # (RelatedFilterMixin doesn't provide get_filtered_queryset())
        filterset_class = self.get_filterset_class()
        filterset_kwargs = self.get_filterset_kwargs(filterset_class)
        assert filterset_class is not None
        filterset = filterset_class(**filterset_kwargs)

        # Get the filtered queryset from filterset.qs
        filtered_items = filterset.qs

        try:
            export = export_subscribed_items(subscription, filtered_items)
        except TooManyRowsError as err:
            messages.error(self.request, f"The extractions can't be downloaded. {err}")
            return redirect("subscription_inbox", pk=subscription.pk)
        return create_excel_response(export, self._build_filename(subscription))

    def _build_filename(self, subscription: Subscription) -> str:
        """Generate a descriptive filename for the subscription."""
        slug = slugify(subscription.name) or "inbox"
        return f"subscription_{subscription.pk}_{slug}.xlsx"
