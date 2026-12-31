import django_filters

from .models import Collection


class CollectionFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr="search")

    class Meta:
        model = Collection
        fields = ("name",)
