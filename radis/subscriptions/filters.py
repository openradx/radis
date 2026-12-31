import django_filters
from django import forms

from radis.reports.models import Modality

from .models import SubscribedItem, Subscription


class SubscriptionFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr="search")

    class Meta:
        model = Subscription
        fields = ("name",)


class SubscribedItemFilter(django_filters.FilterSet):
    patient_id = django_filters.CharFilter(
        label="Patient ID",
        field_name="report__patient_id",
        lookup_expr="icontains",
    )
    study_description = django_filters.CharFilter(
        label="Study Description",
        field_name="report__study_description",
        lookup_expr="icontains",
    )
    study_date_from = django_filters.DateFilter(
        label="Study Date From",
        field_name="report__study_datetime",
        lookup_expr="date__gte",
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    study_date_till = django_filters.DateFilter(
        label="Study Date Till",
        field_name="report__study_datetime",
        lookup_expr="date__lte",
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    modalities = django_filters.ModelMultipleChoiceFilter(
        queryset=Modality.objects.filter(filterable=True).order_by("code"),
        field_name="report__modalities__code",
        to_field_name="code",
    )

    class Meta:
        model = SubscribedItem
        fields = ()
