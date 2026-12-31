import django_filters

from .models import AnalysisJob, AnalysisTask


class AnalysisJobFilter(django_filters.FilterSet):
    class Meta:
        model: type[AnalysisJob]
        fields = ("status",)


class AnalysisTaskFilter(django_filters.FilterSet):
    class Meta:
        model: type[AnalysisTask]
        fields = ("status",)
