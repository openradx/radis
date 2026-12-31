import django_filters

from radis.core.filters import AnalysisJobFilter, AnalysisTaskFilter

from .models import ExtractionInstance, ExtractionJob, ExtractionTask


class ExtractionJobFilter(AnalysisJobFilter):
    class Meta(AnalysisJobFilter.Meta):
        model = ExtractionJob


class ExtractionTaskFilter(AnalysisTaskFilter):
    class Meta(AnalysisTaskFilter.Meta):
        model = ExtractionTask


class ExtractionInstanceFilter(django_filters.FilterSet):
    class Meta:
        model = ExtractionInstance
        fields = ("is_processed",)
