import importlib
import re

import pytest
from adit_radis_shared.accounts.factories import GroupFactory, UserFactory
from adit_radis_shared.common.utils.testing_helpers import add_user_to_group
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from radis.reports.factories import LanguageFactory, ReportFactory
from radis.reports.models import Report
from radis.settings import base as settings_base

pytestmark = pytest.mark.django_db


def login_with_active_group(client: Client):
    user = UserFactory.create(is_active=True)
    group = GroupFactory.create()
    add_user_to_group(user, group)
    client.force_login(user)
    return user, group


def create_report_for(group) -> Report:
    report = ReportFactory.create(language=LanguageFactory.create(code="en"))
    report.groups.add(group)
    return report


def get_pacs_button(client: Client, pacs_link: str) -> str:
    """Render a report with the link and return the opening tag of its PACS button."""
    _, group = login_with_active_group(client)
    report = create_report_for(group)
    Report.objects.filter(pk=report.pk).update(pacs_link=pacs_link, pacs_name="Test PACS")

    response = client.get(reverse("report_detail", args=[report.pk]))

    [button] = re.findall(r"(<a [^>]*>)\s*Test PACS\s", response.content.decode())
    return button


@pytest.fixture
def _restore_base_settings_after_reload():
    """See the fixture of the same name in radis/core/tests/test_embeddings_settings.py."""
    yield
    importlib.reload(settings_base)


def test_report_detail_view_shows_live_report(client: Client):
    _, group = login_with_active_group(client)
    report = create_report_for(group)

    response = client.get(reverse("report_detail", args=[report.pk]))

    assert response.status_code == 200


def test_report_detail_view_404s_for_withdrawn_report(client: Client):
    _, group = login_with_active_group(client)
    report = create_report_for(group)
    Report.objects.filter(pk=report.pk).update(withdrawn_at=timezone.now())

    response = client.get(reverse("report_detail", args=[report.pk]))

    assert response.status_code == 404


def test_report_body_view_404s_for_withdrawn_report(client: Client):
    _, group = login_with_active_group(client)
    report = create_report_for(group)
    Report.objects.filter(pk=report.pk).update(withdrawn_at=timezone.now())

    response = client.get(reverse("report_body", args=[report.pk]))

    assert response.status_code == 404


def test_report_list_view_hides_withdrawn_reports(client: Client):
    _, group = login_with_active_group(client)
    live = create_report_for(group)
    withdrawn = create_report_for(group)
    Report.objects.filter(pk=withdrawn.pk).update(withdrawn_at=timezone.now())

    response = client.get(reverse("report_list"))

    assert response.status_code == 200
    reports = list(response.context["reports"])
    assert live in reports
    assert withdrawn not in reports


@pytest.mark.parametrize(
    "link", ["http://pacs.example/1", "HTTPS://pacs.example/1?a=1&b=2", "mypacs://study/1.2.3"]
)
def test_pacs_button_links_to_allowed_schemes(client: Client, settings, link: str):
    settings.PACS_LINK_SCHEMES = {"http", "https", "mypacs"}

    button = get_pacs_button(client, link)

    assert f'href="{escape(link)}"' in button
    assert "disabled" not in button


@pytest.mark.parametrize(
    "link",
    [
        "",
        "javascript:void(0)",
        "JavaScript:void(0)",
        " javascript:void(0)",
        "\x01javascript:void(0)",
        "java\nscript:void(0)",
        "data:text/html,x",
        "mypacs://study/1.2.3",
        "//pacs.example/1",
        "/pacs/1",
    ],
)
def test_pacs_button_is_disabled_for_other_links(client: Client, link: str):
    button = get_pacs_button(client, link)

    assert "href" not in button
    assert 'aria-disabled="true"' in button


def test_pacs_link_extra_schemes_are_read_from_the_environment(
    _restore_base_settings_after_reload, monkeypatch
):
    monkeypatch.setenv("PACS_LINK_EXTRA_SCHEMES", "MyPacs, other://,")

    reloaded = importlib.reload(settings_base)

    assert reloaded.PACS_LINK_SCHEMES == {"http", "https", "mypacs", "other"}
