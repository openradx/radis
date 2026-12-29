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
from django.template.loader import render_to_string
from django.test import RequestFactory
from django.urls import reverse
from django_cotton.compiler_regex import CottonCompiler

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


def test_formset_template_passes_its_context_to_the_component():
    class NameForm(forms.Form):
        name = forms.CharField()

    formset = forms.formset_factory(NameForm, extra=1)()
    html = render_to_string(
        "core/_formset.html",
        {"formset": formset, "legend": "Names", "add_form_label": "Add Name"},
    )

    assert "<legend>Names</legend>" in html
    assert "Add Name" in html
    assert {"form-TOTAL_FORMS", "form-0-name", "form-__prefix__-name"} <= {
        field.get("name") for field in find_all(html, "input")
    }
