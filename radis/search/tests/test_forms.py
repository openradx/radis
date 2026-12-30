import re
from datetime import date
from html import unescape

import pytest
from crispy_forms.layout import Field, Layout
from crispy_forms.utils import render_crispy_form
from django.template.loader import render_to_string

from radis.labels.factories import LabelFactory
from radis.reports.factories import LanguageFactory, ModalityFactory
from radis.search.forms import SearchForm
from radis.search.layouts import QueryInput


def get_layout_field_names(layout: Layout) -> list[str]:
    """Extract field names from top-level Field objects in a crispy Layout."""
    names: list[str] = []
    for item in layout.fields:
        if isinstance(item, Field):
            names.extend(str(f) for f in item.fields)
    return names


@pytest.mark.django_db
def test_labels_choices_are_active_and_alphabetical() -> None:
    """The labels field lists only active labels, ordered alphabetically by name."""
    LabelFactory.create(name="pneumonia", active=True)
    LabelFactory.create(name="aortic_aneurysm", active=True)
    LabelFactory.create(name="fracture", active=True)
    LabelFactory.create(name="legacy", active=False)

    form = SearchForm()
    choices = form.fields["labels"].choices  # type: ignore

    assert choices == [
        ("aortic_aneurysm", "aortic_aneurysm"),
        ("fracture", "fracture"),
        ("pneumonia", "pneumonia"),
    ]


@pytest.mark.django_db
def test_labels_field_is_optional() -> None:
    """A search with no label selection is valid."""
    # create a label so the field has choices and is rendered (submittable as empty)
    LabelFactory.create(name="edema", active=True)

    form = SearchForm(data={"query": "chest"})

    assert form.is_valid(), form.errors
    assert form.cleaned_data["labels"] == []


@pytest.mark.django_db
def test_labels_field_in_layout_when_active_labels_exist() -> None:
    """The labels field is rendered in the filters layout when active labels exist."""
    LabelFactory.create(name="edema", active=True)

    form = SearchForm()
    assert form.filters_helper.layout is not None
    field_names = get_layout_field_names(form.filters_helper.layout)

    assert "labels" in field_names


@pytest.mark.django_db
def test_language_field_offers_all_and_is_the_default() -> None:
    """The language filter offers 'All' as a choice and is pre-selected on an
    unbound form, so a plain search genuinely searches every language."""
    LanguageFactory.create(code="en")
    LanguageFactory.create(code="de")

    form = SearchForm()
    field = form.fields["language"]

    assert field.choices[0] == ("", "All")  # type: ignore[index]
    # No data and no initial -> the bound field's rendered value is falsy,
    # which is what makes the browser default to the first ("All") option.
    assert not form["language"].value()


@pytest.mark.django_db
def test_labels_field_absent_from_layout_when_no_active_labels() -> None:
    """With no active labels, the labels field is omitted so no empty listbox renders."""
    LabelFactory.create(name="legacy", active=False)

    form = SearchForm()
    assert form.filters_helper.layout is not None
    field_names = get_layout_field_names(form.filters_helper.layout)

    assert "labels" not in field_names
    assert form.fields["labels"].choices == []  # type: ignore


def _query_layout_names(form: SearchForm) -> list[str]:
    assert form.query_helper.layout is not None
    names: list[str] = []
    for item in form.query_helper.layout.fields:
        if isinstance(item, QueryInput):
            names.append(item.query_field)
            names.extend(f for f in (item.mode_field, item.description_field) if f)
    return names


@pytest.mark.django_db
def test_semantic_fields_exist_only_with_the_capability() -> None:
    with_capability = SearchForm(semantic=True)
    without = SearchForm()
    assert set(with_capability.fields) - set(without.fields) == {"mode", "description"}
    assert _query_layout_names(with_capability) == ["query", "mode", "description"]
    assert _query_layout_names(without) == ["query"]


@pytest.mark.django_db
def test_mode_choices_default_to_full_text() -> None:
    form = SearchForm(semantic=True)
    assert form.fields["mode"].choices == [("", "Full-text"), ("semantic", "Semantic")]  # type: ignore[attr-defined]
    bound = SearchForm({"query": "pneumothorax"}, semantic=True)
    assert bound.is_valid()
    assert bound.semantic_mode() is False
    assert SearchForm({"description": "free air", "mode": "semantic"}, semantic=True).is_valid()


@pytest.mark.django_db
def test_description_whitespace_is_collapsed() -> None:
    form = SearchForm({"mode": "semantic", "description": "  pleural \n air  "}, semantic=True)
    assert form.is_valid()
    assert form.cleaned_data["description"] == "pleural air"


@pytest.mark.django_db
def test_description_over_the_limit_is_invalid_in_semantic_mode() -> None:
    form = SearchForm({"mode": "semantic", "description": "a" * 1001}, semantic=True)
    assert not form.is_valid()
    assert "description" in form.errors


@pytest.mark.django_db
def test_semantic_mode_ignores_the_keyword_field() -> None:
    """Only a hand-made URL carries keywords in semantic mode; they must not block it."""
    form = SearchForm(
        {"mode": "semantic", "description": "free air", "query": "a" * 201}, semantic=True
    )
    assert form.is_valid(), form.errors
    assert form.cleaned_data["query"] == ""
    assert form.cleaned_data["description"] == "free air"


@pytest.mark.django_db
def test_full_text_mode_ignores_the_description_field() -> None:
    """Only a hand-made URL carries a description in full-text mode; it must not block it."""
    form = SearchForm({"query": "chest", "description": "a" * 1001}, semantic=True)
    assert form.is_valid(), form.errors
    assert form.cleaned_data["description"] == ""
    assert form.cleaned_data["query"] == "chest"


@pytest.mark.django_db
def test_query_over_200_characters_is_invalid() -> None:
    form = SearchForm({"query": "a" * 201})
    assert not form.is_valid()
    assert "query" in form.errors


@pytest.mark.django_db
def test_to_filters_carries_every_filter_field() -> None:
    LanguageFactory.create(code="en")
    form = SearchForm(
        {
            "query": "x",
            "language": "en",
            "study_description": "CT",
            "patient_sex": "F",
            "age_from": 20,
            "age_till": 60,
        },
        semantic=True,
    )
    assert form.is_valid(), form.errors
    filters = form.to_filters(7)
    assert filters.group == 7
    assert filters.language == "en"
    assert filters.study_description == "CT"
    assert filters.patient_sex == "F"
    assert (filters.patient_age_from, filters.patient_age_till) == (20, 60)
    assert filters.labels == []


@pytest.mark.django_db
def test_to_filters_carries_labels_modalities_and_dates() -> None:
    LabelFactory.create(name="edema", active=True)
    ModalityFactory.create(code="CT")
    form = SearchForm(
        {
            "query": "x",
            "labels": ["edema"],
            "modalities": ["CT"],
            "study_date_from": "2024-01-02",
            "study_date_till": "2024-03-04",
        }
    )
    assert form.is_valid(), form.errors
    filters = form.to_filters(7)
    assert filters.labels == ["edema"]
    assert filters.modalities == ["CT"]
    assert filters.study_date_from == date(2024, 1, 2)
    assert filters.study_date_till == date(2024, 3, 4)


@pytest.mark.django_db
def test_semantic_mode_follows_the_mode_field_and_the_capability() -> None:
    semantic = SearchForm({"mode": "semantic", "description": "x"}, semantic=True)
    assert semantic.is_valid()
    assert semantic.semantic_mode() is True

    # Without the capability the field does not exist, so a stale ?mode=semantic is ignored.
    stale = SearchForm({"mode": "semantic", "query": "x"})
    assert stale.is_valid()
    assert stale.semantic_mode() is False


def _row_html(form: SearchForm) -> str:
    """The rendered query row with whitespace collapsed, so assertions ignore indentation."""
    return " ".join(render_crispy_form(form, form.query_helper).split())


@pytest.mark.django_db
def test_query_row_without_the_capability_is_the_plain_search_row() -> None:
    html = _row_html(SearchForm())
    assert '<span class="input-group-text">Search</span>' in html
    for name in ("Search terms", "Clear search terms", "Search"):
        assert f'aria-label="{name}"' in html
    mode_bound = (
        'name="mode"',
        'name="description"',
        'id="description_row"',
        "x-show",
        ":disabled",
    )
    for absent in mode_bound:
        assert absent not in html


@pytest.mark.django_db
def test_query_row_with_the_capability_renders_the_select_and_both_rows() -> None:
    form = SearchForm(
        {"mode": "semantic", "query": "pneumothorax", "description": "free <air>"}, semantic=True
    )
    html = _row_html(form)
    assert '<option value="semantic" selected>Semantic</option>' in html
    assert 'x-model.fill="mode"' in html
    assert "input-group-text" not in html
    # Both values stay in the markup, so switching modes on the page keeps them.
    assert 'value="pneumothorax"' in html
    assert ">free &lt;air&gt;</textarea>" in html


@pytest.mark.django_db
def test_the_semantic_option_is_disabled_for_the_gate_wait() -> None:
    html = _row_html(SearchForm(semantic=True, semantic_wait=40.0))
    assert '<option value="semantic" disabled>Semantic</option>' in html
    assert "Semantic search is rate limited right now. Try again in about 40 seconds." in html


@pytest.mark.django_db
def test_a_semantic_url_during_the_wait_keeps_its_mode_selected_and_enabled() -> None:
    """A disabled option is left out of a submission, which would turn a resubmitted
    semantic search into an empty full-text one; the gate refuses the search instead."""
    form = SearchForm({"mode": "semantic", "description": "x"}, semantic=True, semantic_wait=40.0)
    html = _row_html(form)
    assert '<option value="semantic" selected>Semantic</option>' in html
    assert "Semantic search is rate limited right now. Try again in about 40 seconds." in html


@pytest.mark.django_db
def test_the_semantic_option_is_enabled_without_a_wait() -> None:
    html = _row_html(SearchForm(semantic=True))
    assert '<option value="semantic">Semantic</option>' in html
    assert "rate limited" not in html


@pytest.mark.django_db
def test_the_filters_are_the_same_in_both_modes() -> None:
    def names(form: SearchForm) -> list[str]:
        return re.findall(r'\bname="([^"]+)"', render_crispy_form(form, form.filters_helper))

    assert names(SearchForm(semantic=True)) == names(SearchForm())


def test_description_partial_escapes_its_value() -> None:
    html = render_to_string(
        "search/form_elements/description_input.html",
        {"description_value": "a </textarea><b>"},
    )
    assert ">a &lt;/textarea&gt;&lt;b&gt;</textarea>" in html


@pytest.mark.django_db
def test_the_inputs_carry_the_limits_the_form_validates() -> None:
    form = SearchForm(semantic=True)
    html = render_crispy_form(form, form.query_helper)
    query = re.search(r'<input\b[^>]*\bname="query"[^>]*>', html)
    description = re.search(r'<textarea\b[^>]*\bname="description"[^>]*>', html)
    assert query and 'maxlength="200"' in query.group(0)
    assert description and 'maxlength="1000"' in description.group(0)


@pytest.mark.django_db
def test_only_the_semantic_controls_are_cloaked_until_alpine_starts() -> None:
    """The description row would flash before Alpine has read the mode without x-cloak.
    The keyword row is the server-rendered default and stays uncloaked, so the page still
    searches without JavaScript."""
    form = SearchForm(semantic=True)
    html = render_crispy_form(form, form.query_helper) + render_crispy_form(
        form, form.filters_helper
    )
    tags = [unescape(tag) for tag in re.findall(r"<[^>]*\bx-show=[^>]*>", html)]
    keyword_rows = [tag for tag in tags if "mode !== 'semantic'" in tag]
    semantic_only = [tag for tag in tags if "mode === 'semantic'" in tag]
    assert len(keyword_rows) == 1 and len(semantic_only) == 1, tags
    assert not re.search(r"\bx-cloak\b", keyword_rows[0])
    assert all(re.search(r"\bx-cloak\b", tag) for tag in semantic_only), semantic_only


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("age_from", "abc", "Enter a whole number."),
        ("age_till", "abc", "Enter a whole number."),
        ("age_from", "-1", "Ensure this value is greater than or equal to 0."),
        ("age_till", "121", "Ensure this value is less than or equal to 120."),
    ],
)
def test_invalid_age_yields_form_error_instead_of_crashing(
    field: str, value: str, message: str
) -> None:
    """A rejected age field surfaces as a form error; clean() must not assume the key exists."""
    form = SearchForm(data={field: value})

    assert not form.is_valid()
    assert form.errors[field] == [message]


@pytest.mark.django_db
def test_ages_are_accepted_in_single_years() -> None:
    """The age slider steps in single years, so any whole age within range is valid."""
    form = SearchForm(data={"age_from": "15", "age_till": "65"})

    assert form.is_valid(), form.errors
    assert form.cleaned_data["age_from"] == 15
    assert form.cleaned_data["age_till"] == 65


@pytest.mark.django_db
def test_age_from_must_be_less_than_age_till() -> None:
    """The cross-field age check still fires when both fields are individually valid."""
    form = SearchForm(data={"age_from": "80", "age_till": "30"})

    assert not form.is_valid()
    assert "Age from must be less than age till" in form.non_field_errors()
