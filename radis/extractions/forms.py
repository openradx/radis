import json
import logging
from typing import Any, cast

from adit_radis_shared.accounts.models import User
from crispy_forms.helper import FormHelper
from crispy_forms.layout import HTML, Column, Div, Field, Layout, Row
from django import forms
from django.conf import settings
from django.db.models import QuerySet

from radis.core.form_fields import (
    create_age_range_fields,
    create_language_field,
    create_modality_field,
)
from radis.core.layouts import RangeSlider
from radis.reports.models import Language, Modality
from radis.search.site import FullTextSearch, SearchFilters
from radis.search.utils.query_parser import QueryParser, QueryTooDeepError

from .models import ExtractionJob, OutputField, OutputType
from .site import extraction_retrieval_provider
from .utils.validation import validate_selection_options

logger = logging.getLogger(__name__)


class SearchForm(forms.ModelForm):
    class Meta:
        model = ExtractionJob
        fields = [
            "title",
            "query",
            "language",
            "modalities",
            "study_date_from",
            "study_date_till",
            "study_description",
            "patient_sex",
            "age_from",
            "age_till",
        ]
        help_texts = {
            "title": "Title of the extraction job",
            "query": (
                "Search query to filter reports. "
                "This query was auto-generated from your extraction fields"
                " - you can edit or refine it."
            ),
        }
        widgets = {
            "query": forms.TextInput(attrs={"placeholder": "Auto-generated query (editable)"}),
        }

    def __init__(self, *args, **kwargs):
        self.user: User = kwargs.pop("user")

        super().__init__(*args, **kwargs)

        self.fields["query"].required = True
        if not settings.ENABLE_AUTO_QUERY_GENERATION:
            self.fields["query"].help_text = "Search query to filter reports."
            self.fields["query"].widget.attrs["placeholder"] = "Search query"
        self.fields["language"] = create_language_field(empty_label="All")
        self.fields["modalities"] = create_modality_field()
        self.fields["study_date_from"].widget = forms.DateInput(attrs={"type": "date"})
        self.fields["study_date_till"].widget = forms.DateInput(attrs={"type": "date"})
        age_from, age_till = create_age_range_fields()
        self.fields["age_from"] = age_from
        self.fields["age_till"] = age_till

        self.helper = FormHelper()
        self.helper.form_tag = False
        self.helper.disable_csrf = True
        self.helper.layout = self.build_layout()

    def build_layout(self):
        left_column_items: list[Any] = ["title"]
        if settings.ENABLE_AUTO_QUERY_GENERATION:
            # Query generation section (async HTMX)
            left_column_items.append(
                HTML('{% include "extractions/_query_generation_section.html" %}')
            )
        left_column_items.append("query")
        # Preview div from template include
        left_column_items.append(
            HTML('{% include "extractions/_search_preview_form_section.html" %}')
        )
        return Layout(
            Row(
                Column(*left_column_items),
                Column(
                    "language",
                    "modalities",
                    "study_date_from",
                    "study_date_till",
                    "study_description",
                    "patient_sex",
                    RangeSlider("Age range", "age_from", "age_till"),
                    css_class="col-3",
                    id="filters",
                ),
            )
        )

    def clean_query(self) -> str:
        query = self.cleaned_data["query"].strip()
        if not query:
            raise forms.ValidationError(
                "A search query is required. "
                "Please enter a query or go back to regenerate from fields."
            )
        try:
            query_node, fixes = QueryParser().parse(query)
        except QueryTooDeepError as err:
            raise forms.ValidationError(str(err)) from err
        if query_node is None:
            raise forms.ValidationError("Invalid query syntax")
        else:
            self.cleaned_data["query_node"] = query_node
        if len(fixes) > 0:
            query = QueryParser.unparse(query_node)
        return query

    def clean(self) -> dict[str, Any] | None:
        cleaned_data = super().clean()
        assert cleaned_data

        # If query validation failed, query_node won't exist - exit early
        if "query_node" not in cleaned_data:
            return cleaned_data

        active_group = self.user.active_group
        if active_group is None:
            raise forms.ValidationError("An active group is required to create an extraction job.")

        language = cast("Language | None", cleaned_data["language"])
        modalities = cast(QuerySet[Modality], cleaned_data["modalities"])

        # Counting stops one past the maximum: that is enough to refuse the search,
        # and keeps a query matching millions of reports from being counted in full.
        max_reports = settings.EXTRACTION_MAXIMUM_REPORTS_COUNT
        search = FullTextSearch(
            query=cleaned_data["query_node"],
            offset=0,
            limit=max_reports + 1,
            filters=SearchFilters(
                group=active_group.pk,
                language=language.code if language else "",
                modalities=list(modalities.values_list("code", flat=True)),
                study_date_from=cleaned_data["study_date_from"],
                study_date_till=cleaned_data["study_date_till"],
                study_description=cleaned_data["study_description"],
                patient_sex=cleaned_data["patient_sex"],
                patient_age_from=cleaned_data["age_from"],
                patient_age_till=cleaned_data["age_till"],
            ),
        )

        if extraction_retrieval_provider is None:
            raise forms.ValidationError("Extraction retrieval provider is not configured.")

        try:
            retrieval_count = extraction_retrieval_provider.count(search)
        except Exception:
            logger.exception("Counting the reports of an extraction search failed")
            raise forms.ValidationError("Failed to compute the report count. Please try again.")

        if retrieval_count > max_reports:
            raise forms.ValidationError(
                f"Your search matches more than {max_reports} reports, which is more than an "
                "extraction job may cover. Please refine your search query."
            )

        if retrieval_count == 0:
            raise forms.ValidationError(
                "Your search matches no reports, so there is nothing to extract. "
                "Please broaden your search query."
            )

        cleaned_data["retrieval_count"] = retrieval_count
        return cleaned_data


class OutputFieldForm(forms.ModelForm):
    """Form for one output field definition.

    ``selection_options`` (a JSON list) and ``is_array`` ("true"/"false") are
    hidden char fields because both are edited by a dynamic Alpine.js widget
    that re-renders on every change and syncs its state into these inputs.
    """

    selection_options = forms.CharField(
        required=False,
        widget=forms.HiddenInput(),
    )
    is_array = forms.CharField(
        required=False,
        widget=forms.HiddenInput(),
    )

    class Meta:
        model = OutputField
        fields = [
            "name",
            "description",
            "output_type",
            "selection_options",
            "is_array",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.fields["name"].required = True
        self.fields["description"].required = True
        self.fields["description"].widget = forms.Textarea(attrs={"rows": 3})
        self.fields["selection_options"].widget.attrs.update(
            {
                "data-selection-input": "true",
                "data-max-selection-options": str(settings.EXTRACTION_MAX_SELECTION_OPTIONS),
            }
        )
        self.fields["is_array"].widget.attrs.update(
            {
                "data-array-input": "true",
            }
        )

        initial_options = self.instance.selection_options if self.instance.pk else []
        self.initial["selection_options"] = json.dumps(initial_options)
        self.initial["is_array"] = "true" if self.instance.is_array else "false"

        self.helper = FormHelper()
        self.helper.form_tag = False
        self.helper.disable_csrf = True

        # Build the layout for selection options and array toggle button using crispy.
        fields = [
            Field("id", type="hidden"),
            Row(
                Column("name", css_class="col-md-7 col-12"),
                Column("output_type", css_class="col-md-4 col-10"),
                Column(
                    HTML(
                        '<button type="button" '
                        'class="btn btn-outline-secondary btn-sm array-toggle-btn '
                        'form-array-toggle" '
                        'data-array-toggle="true" '
                        'aria-pressed="false" '
                        'title="Toggle array output">[ ]</button>'
                    ),
                    css_class=(
                        "col-md-1 col-2 d-flex align-items-center "
                        "justify-content-end array-toggle-field"
                    ),
                ),
                css_class="g-3 align-items-start",
            ),
            "description",
            # Include the selection options widget partial template here.
            Div(
                HTML('{% include "extractions/_selection_options_field.html" %}'),
                css_class="selection-options-wrapper",
            ),
        ]

        if "DELETE" in self.fields:
            fields.insert(1, Field("DELETE", type="hidden"))

        self.helper.layout = Layout(Div(*fields))

    def clean_selection_options(self) -> list[str]:
        raw_value = self.cleaned_data.get("selection_options") or ""
        raw_value = raw_value.strip()
        if raw_value == "":
            return []

        try:
            parsed = json.loads(raw_value)
        except json.JSONDecodeError as exc:
            raise forms.ValidationError("Invalid selection data.") from exc

        return validate_selection_options(parsed)

    def clean_is_array(self) -> bool:
        raw_value = (self.cleaned_data.get("is_array") or "").strip().lower()
        if raw_value in {"1", "true", "on"}:
            return True
        return False

    def clean(self):
        cleaned_data = super().clean()
        if not cleaned_data:
            return cleaned_data

        output_type = cleaned_data.get("output_type")
        selection_options: list[str] = cleaned_data.get("selection_options") or []

        if output_type == OutputType.SELECTION:
            if not selection_options:
                self.add_error(
                    "selection_options",
                    "Add at least one selection to use the Selection type.",
                )
        else:
            if selection_options:
                self.add_error(
                    "selection_options",
                    "Selections are only allowed when Output Type is Selection.",
                )
                cleaned_data["selection_options"] = []

        return cleaned_data


OutputFieldFormSet = forms.inlineformset_factory(
    ExtractionJob,
    OutputField,
    form=OutputFieldForm,
    extra=0,
    min_num=1,
    max_num=5,
    validate_min=True,
    validate_max=True,
    can_delete=False,
)


class SummaryForm(forms.Form):
    send_finished_mail = forms.BooleanField(
        label="Notify me via Email when job is finished",
        required=False,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.helper = FormHelper()
        self.helper.form_tag = False
        self.helper.disable_csrf = True
