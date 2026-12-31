"""Tests for the Cotton components in the ``templates/cotton`` folders of all RADIS apps."""

from collections.abc import Callable
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from adit_radis_shared.accounts.factories import GroupFactory, UserFactory
from adit_radis_shared.common.utils.testing_helpers import add_user_to_group
from django import forms
from django.contrib.auth.models import AnonymousUser
from django.template import engines
from django.test import RequestFactory
from django.urls import reverse
from django_cotton.compiler_regex import CottonCompiler

from radis.core.form_fields import create_age_range_fields
from radis.extractions.forms import OutputFieldFormSet
from radis.extractions.models import OutputField, OutputType
from radis.reports.factories import LanguageFactory, ReportFactory

RADIS_DIR = Path(__file__).parents[2]

Render = Callable[..., str]


class ElementCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.elements: list[tuple[str, dict[str, str | None]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.elements.append((tag, dict(attrs)))


def find_all(html: str, tag: str) -> list[dict[str, str | None]]:
    collector = ElementCollector()
    collector.feed(html)
    return [attrs for name, attrs in collector.elements if name == tag]


@pytest.fixture
def render(rf: RequestFactory) -> Render:
    def _render(source: str, **context: Any) -> str:
        request = rf.get("/")
        request.user = context.pop("user", AnonymousUser())
        # Templates from a string bypass the loader that compiles the Cotton syntax
        template = engines["django"].from_string(CottonCompiler().process(source))
        return template.render(context, request)

    return _render


@pytest.mark.parametrize(
    "path", sorted(RADIS_DIR.glob("*/templates/cotton/*.html")), ids=lambda p: p.stem
)
def test_component_declares_its_attributes(path: Path):
    if path.stem == "formset_form":
        pytest.skip("reads nothing but its default slot")

    # Undeclared attributes fall back to page variables of the same name
    assert "<c-vars " in path.read_text()


@pytest.mark.parametrize("text", ["  a\n\n b ", "<b>x</b>", "{{ user }}", "True", "['a']", ""])
def test_expandable_text_shows_the_text_unchanged(render: Render, text: str):
    html = render("<c-expandable-text :text='report.body' />", report={"body": text})

    # Line breaks are shown, so the template must not add any
    expected = text.replace("<", "&lt;").replace(">", "&gt;").replace("'", "&#x27;")
    assert f"'pre-line': full}}\">{expected}</div>" in html


def test_expandable_text_labels_and_slot(render: Render):
    html = render(
        "<c-expandable-text text='x' show-label='More' hide-label='Less'>S</c-expandable-text>"
    )

    assert html.index("[More]") < html.index("[Less]") < html.index("S\n")


@pytest.mark.django_db
def test_report_header_renders_without_a_request():
    # The mail about new reports has none
    report = ReportFactory.create(
        language=LanguageFactory.create(code="en"), patient_id="0012", study_description="<b>"
    )
    template = engines["django"].from_string(
        CottonCompiler().process("<c-report-header :report='item.report' />")
    )

    html = template.render({"item": {"report": report}})

    assert "Patient ID: 0012" in html
    assert "Study Description: &lt;b&gt;" in html


@pytest.mark.django_db
@pytest.mark.parametrize("in_active_group", [True, False])
def test_report_buttons_enable_details_only_in_the_active_group(
    render: Render, in_active_group: bool
):
    report = ReportFactory.create(language=LanguageFactory.create(code="en"))
    user, group = UserFactory.create(), GroupFactory.create()
    add_user_to_group(user, group)
    if in_active_group:
        report.groups.add(group)

    html = render("<c-report-buttons :report='item' />", item=report, user=user)

    url = reverse("report_detail", args=[report.pk])
    [details] = [link for link in find_all(html, "a") if link.get("href") == url]
    assert ("aria-disabled" in details) is not in_active_group


@pytest.mark.django_db
def test_report_buttons_pass_the_report_to_the_registered_buttons(render: Render):
    report = ReportFactory.create(language=LanguageFactory.create(code="en"))
    # The page may show another report
    html = render(
        "<c-report-buttons :report='item' :details-button='False' />",
        item=report,
        report=ReportFactory.create(language=LanguageFactory.create(code="en")),
        user=UserFactory.create(),
    )

    assert reverse("report_detail", args=[report.pk]) not in html
    assert {button["hx-get"] for button in find_all(html, "button")} == {
        reverse("collection_select", args=[report.pk]),
        reverse("note_edit", args=[report.pk]),
    }
    assert f"{reverse('chat_create')}?report_id={report.pk}" in html


def test_output_field_list_takes_models_and_form_data(render: Render):
    data = {
        "name": "size",
        "description": "Size <mm>",
        "output_type": OutputType.SELECTION,
        "selection_options": ["a", "b"],
        "is_array": True,
    }
    source = "<c-output-field-list :fields='fields' class='mb-0' />"

    html = render(source, fields=[OutputField(**data)])

    # The empty dict is a form of the wizard that was not filled in
    assert html.split() == render(source, fields=[data, {}]).split()
    assert find_all(html, "ul")[0]["class"] == "mb-0"
    assert "Size &lt;mm&gt;" in html
    assert "multiple selection values" in html
    assert "<li>a</li><li>b</li>" in html


def test_output_field_list_leaves_out_unused_rows(render: Render):
    html = render(
        "<c-output-field-list :fields='fields' />", fields=[OutputField(name="x", description="y")]
    )

    assert "Data Type" in html
    assert "Array Output" not in html
    assert "Selections" not in html


def test_formset_renders_its_forms_and_the_template_for_new_ones(render: Render):
    class NameForm(forms.Form):
        name = forms.CharField()

    html = render(
        "<c-formset :formset='formset' legend='Names' add-form-label='Add Name' />",
        formset=forms.formset_factory(NameForm, extra=1)(),
    )

    assert "<legend>Names</legend>" in html
    assert "Add Name" in html
    assert {"form-TOTAL_FORMS", "form-0-name", "form-__prefix__-name"} <= {
        field.get("name") for field in find_all(html, "input")
    }


def test_formset_shows_the_fields_and_errors_of_an_output_field(render: Render):
    data = {
        "fields-TOTAL_FORMS": "1",
        "fields-INITIAL_FORMS": "0",
        "fields-0-name": "size",
        "fields-0-output_type": OutputType.SELECTION,
    }
    formset = OutputFieldFormSet(data, prefix="fields")
    assert not formset.is_valid()

    html = render(
        "<c-formset :formset='formset' form-component='output-field-form' />", formset=formset
    )

    names = [f.get("name") for tag in ("input", "select", "textarea") for f in find_all(html, tag)]
    for prefix in ("fields-0", "fields-__prefix__"):
        for name in ("id", "name", "output_type", "description", "selection_options", "is_array"):
            assert names.count(f"{prefix}-{name}") == 1
    for errors in formset.forms[0].errors.values():
        assert html.count(str(errors[0])) == 1


def test_output_field_form_marks_the_inputs_for_its_script(render: Render, settings):
    """extractions.js finds the hidden inputs of a field, also of a new one, by these attributes."""
    settings.EXTRACTION_MAX_SELECTION_OPTIONS = 3

    html = render(
        "<c-formset :formset='formset' form-component='output-field-form' />",
        formset=OutputFieldFormSet(prefix="fields"),
    )

    inputs = {field.get("name"): field for field in find_all(html, "input")}
    for prefix in ("fields-0", "fields-__prefix__"):
        options = inputs[f"{prefix}-selection_options"]
        assert (options["type"], options["data-selection-input"]) == ("hidden", "true")
        assert options["data-max-selection-options"] == "3"
        assert inputs[f"{prefix}-is_array"]["data-array-input"] == "true"


@pytest.mark.parametrize("show_errors", [True, False])
def test_range_slider_shows_its_errors_unless_the_page_does(render: Render, show_errors: bool):
    class AgeForm(forms.Form):
        age_from, age_till = create_age_range_fields()

    html = render(
        "<c-range-slider legend='Age' :from-field='form.age_from' :till-field='form.age_till'"
        " :show-errors='show_errors' />",
        form=AgeForm({"age_from": "-1", "age_till": "abc"}),
        show_errors=show_errors,
    )

    for message in ("Ensure this value is greater than or equal to 0.", "Enter a whole number."):
        assert (message in html) is show_errors
    [age_from, age_till] = find_all(html, "input")
    assert (age_from["x-ref"], age_till["x-ref"]) == ("fromInput", "tillInput")
