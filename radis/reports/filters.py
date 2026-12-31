import django_filters
from django import forms

from .models import Modality, Report


class ReportFilter(django_filters.FilterSet):
    patient_id = django_filters.CharFilter(label="Patient ID", lookup_expr="exact")
    modalities = django_filters.ModelMultipleChoiceFilter(
        queryset=Modality.objects.order_by("code"),
        field_name="modalities__code",
        to_field_name="code",
    )
    study_date_from = django_filters.DateFilter(
        label="Study date from",
        field_name="study_datetime",
        lookup_expr="date__gte",
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    study_date_till = django_filters.DateFilter(
        label="Study date till",
        field_name="study_datetime",
        lookup_expr="date__lte",
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    study_description = django_filters.CharFilter(
        label="Study description", lookup_expr="icontains"
    )

    class Meta:
        model = Report
        fields = ("patient_id",)
