import django_filters

from .models import Note


class NoteFilter(django_filters.FilterSet):
    search = django_filters.CharFilter(field_name="text", lookup_expr="search")

    class Meta:
        model = Note
        fields = ("text",)
