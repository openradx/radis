import re

import pytest
from adit_radis_shared.accounts.factories import GroupFactory, UserFactory
from adit_radis_shared.accounts.models import User
from django.contrib.messages import get_messages
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from pytest_mock import MockerFixture

from radis.collections.factories import CollectionFactory
from radis.collections.views import CollectionSelectView
from radis.reports.factories import LanguageFactory, ReportFactory
from radis.reports.models import Report


def create_test_report():
    """Create a report with a supported language."""
    language = LanguageFactory.create(code="en")
    return ReportFactory.create(language=language)


def create_user_with_active_group():
    user = UserFactory.create(is_active=True)
    group = GroupFactory.create()
    user.groups.add(group)
    user.active_group = group
    user.save()
    return user, group


@pytest.mark.django_db
def test_collection_list_view(client: Client):
    user = UserFactory.create(is_active=True)
    client.force_login(user)

    response = client.get("/collections/")
    assert response.status_code == 200


@pytest.mark.django_db
def test_collection_list_view_num_reports_excludes_withdrawn(client: Client):
    user = UserFactory.create(is_active=True)
    collection = CollectionFactory.create(owner=user)
    live = create_test_report()
    withdrawn = create_test_report()
    collection.reports.add(live, withdrawn)
    Report.objects.filter(pk=withdrawn.pk).update(withdrawn_at=timezone.now())
    client.force_login(user)

    response = client.get("/collections/")

    assert response.status_code == 200
    table_data = list(response.context["table"].data)
    annotated = next(c for c in table_data if c.pk == collection.pk)
    assert annotated.num_reports == 1
    # The membership row survives; only the count hides it.
    assert collection.reports.count() == 2


@pytest.mark.django_db
def test_collection_create_view_get(client: Client):
    user = UserFactory.create(is_active=True)
    client.force_login(user)

    response = client.get("/collections/create/")
    assert response.status_code == 200


@pytest.mark.django_db
def test_collection_create_view_post(client: Client):
    user = UserFactory.create(is_active=True)
    client.force_login(user)

    response = client.post("/collections/create/", {"name": "Test Collection"})
    assert response.status_code == 204


@pytest.mark.django_db
def test_collection_detail_view(client: Client):
    user = UserFactory.create(is_active=True)
    collection = CollectionFactory.create(owner=user)
    client.force_login(user)

    response = client.get(f"/collections/{collection.pk}/")
    assert response.status_code == 200


@pytest.mark.django_db
def test_collection_detail_view_keeps_name_out_of_script(client: Client):
    user = UserFactory.create(is_active=True)
    collection = CollectionFactory.create(owner=user, name='${1+1} `x` "y" <b>')
    client.force_login(user)

    response = client.get(f"/collections/{collection.pk}/")

    content = response.content.decode()
    assert f"data-confirm=\"Really delete collection '{escape(collection.name)}'?\"" in content
    assert re.findall(r'onsubmit="([^"]*)"', content) == ["return confirm(this.dataset.confirm)"]


@pytest.mark.django_db
def test_collection_detail_view_unauthorized(client: Client):
    user = UserFactory.create(is_active=True)
    other_user = UserFactory.create(is_active=True)
    collection = CollectionFactory.create(owner=other_user)
    client.force_login(user)

    response = client.get(f"/collections/{collection.pk}/")
    assert response.status_code == 404  # Should not see other user's collections


@pytest.mark.django_db
def test_collection_update_view_get(client: Client):
    user = UserFactory.create(is_active=True)
    collection = CollectionFactory.create(owner=user)
    client.force_login(user)

    response = client.get(f"/collections/{collection.pk}/update/")
    assert response.status_code == 200


@pytest.mark.django_db
def test_collection_update_view_post(client: Client):
    user = UserFactory.create(is_active=True)
    collection = CollectionFactory.create(owner=user)
    client.force_login(user)

    response = client.post(
        f"/collections/{collection.pk}/update/", {"name": "Updated Collection Name"}
    )
    assert response.status_code == 200


@pytest.mark.django_db
def test_collection_delete_view(client: Client):
    user = UserFactory.create(is_active=True)
    collection = CollectionFactory.create(owner=user)
    client.force_login(user)

    response = client.post(f"/collections/{collection.pk}/delete/")
    assert response.status_code == 302


@pytest.mark.django_db
def test_collection_export_view(client: Client):
    user = UserFactory.create(is_active=True)
    collection = CollectionFactory.create(owner=user)
    client.force_login(user)

    response = client.get(f"/collections/{collection.pk}/export/")
    assert response.status_code == 200
    expected_content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert response["Content-Type"] == expected_content_type


@pytest.mark.django_db
@pytest.mark.parametrize("is_owner", [True, False])
def test_collection_export_with_too_many_rows_shows_error(
    client: Client, mocker: MockerFixture, is_owner: bool
):
    mocker.patch("radis.core.utils.excel_export.MAX_ROWS", 1)
    staff = UserFactory.create(is_active=True, is_staff=True)
    collection = CollectionFactory.create(owner=staff if is_owner else UserFactory.create())
    collection.reports.add(create_test_report())
    client.force_login(staff)

    response = client.get(reverse("collection_export", args=[collection.pk]), follow=True)

    # The page after the redirect must be one that staff can open
    assert response.status_code == 200
    expected_url = (
        reverse("collection_detail", args=[collection.pk])
        if is_owner
        else reverse("collection_list")
    )
    assert response.redirect_chain == [(expected_url, 302)]
    (message,) = get_messages(response.wsgi_request)
    assert "can't be exported" in str(message)
    assert escape(str(message)) in response.content.decode()


@pytest.mark.django_db
def test_collection_select_view(client: Client):
    user = UserFactory.create(is_active=True)
    report = create_test_report()
    client.force_login(user)

    response = client.get(f"/collections/select/{report.pk}/")
    assert response.status_code == 200


@pytest.mark.django_db
def test_collection_select_view_add_report_in_active_group(client: Client):
    user, group = create_user_with_active_group()
    collection = CollectionFactory.create(owner=user)
    report = create_test_report()
    report.groups.add(group)
    client.force_login(user)

    response = client.post(
        f"/collections/select/{report.pk}/", {"action": "add", "collection": collection.pk}
    )

    assert response.status_code == 200
    assert collection.reports.contains(report)
    user.refresh_from_db()
    assert user.preferences["last_used_collection"] == collection.pk


@pytest.mark.django_db
def test_collection_select_view_does_not_undo_a_deactivation(rf: RequestFactory):
    user, group = create_user_with_active_group()
    collection = CollectionFactory.create(owner=user)
    report = create_test_report()
    report.groups.add(group)
    request = rf.post("/", {"action": "add", "collection": collection.pk})
    request.user = User.objects.get(pk=user.pk)
    # An admin deactivates the user after the request has loaded them.
    User.objects.filter(pk=user.pk).update(is_active=False)

    response = CollectionSelectView.as_view()(request, report_id=report.pk)

    assert response.status_code == 200
    user.refresh_from_db()
    assert not user.is_active
    assert user.preferences["last_used_collection"] == collection.pk


@pytest.mark.django_db
def test_collection_select_view_add_report_outside_active_group_is_not_found(client: Client):
    user, _group = create_user_with_active_group()
    collection = CollectionFactory.create(owner=user)
    report = create_test_report()
    report.groups.add(GroupFactory.create())
    client.force_login(user)

    response = client.post(
        f"/collections/select/{report.pk}/", {"action": "add", "collection": collection.pk}
    )

    assert response.status_code == 404
    assert not collection.reports.contains(report)


@pytest.mark.django_db
def test_collection_select_view_add_without_active_group_is_forbidden(client: Client):
    user = UserFactory.create(is_active=True)
    collection = CollectionFactory.create(owner=user)
    report = create_test_report()
    client.force_login(user)

    response = client.post(
        f"/collections/select/{report.pk}/", {"action": "add", "collection": collection.pk}
    )

    assert response.status_code == 403
    assert not collection.reports.contains(report)


@pytest.mark.django_db
def test_collection_select_view_remove_report_outside_active_group(client: Client):
    """A report collected while another group was active can still be removed."""
    user, _group = create_user_with_active_group()
    collection = CollectionFactory.create(owner=user)
    report = create_test_report()
    report.groups.add(GroupFactory.create())
    collection.reports.add(report)
    client.force_login(user)

    response = client.post(
        f"/collections/select/{report.pk}/", {"action": "remove", "collection": collection.pk}
    )

    assert response.status_code == 200
    assert not collection.reports.contains(report)


@pytest.mark.django_db
def test_collection_count_badge_view(client: Client):
    user, group = create_user_with_active_group()
    report = create_test_report()
    report.groups.add(group)
    client.force_login(user)

    response = client.get(f"/collections/count-badge/{report.pk}/")
    assert response.status_code == 200


@pytest.mark.django_db
def test_collection_count_badge_view_for_report_outside_active_group(client: Client):
    user, _group = create_user_with_active_group()
    report = create_test_report()
    report.groups.add(GroupFactory.create())
    client.force_login(user)

    # Not visible through the active group and not collected: nothing to show.
    assert client.get(f"/collections/count-badge/{report.pk}/").status_code == 404

    # Collected earlier (e.g. under another active group): the badge keeps working.
    CollectionFactory.create(owner=user).reports.add(report)
    assert client.get(f"/collections/count-badge/{report.pk}/").status_code == 200


@pytest.mark.django_db
def test_collected_report_remove_view(client: Client):
    user = UserFactory.create(is_active=True)
    collection = CollectionFactory.create(owner=user)
    report = create_test_report()
    collection.reports.add(report)
    client.force_login(user)

    response = client.post(f"/collections/{collection.pk}/remove/{report.pk}/")
    assert response.status_code == 200


@pytest.mark.django_db
def test_collection_update_unauthorized(client: Client):
    user = UserFactory.create(is_active=True)
    other_user = UserFactory.create(is_active=True)
    collection = CollectionFactory.create(owner=other_user)
    client.force_login(user)

    response = client.get(f"/collections/{collection.pk}/update/")
    assert response.status_code == 404  # Should not be able to update other user's collections


@pytest.mark.django_db
def test_collection_delete_unauthorized(client: Client):
    user = UserFactory.create(is_active=True)
    other_user = UserFactory.create(is_active=True)
    collection = CollectionFactory.create(owner=other_user)
    client.force_login(user)

    response = client.post(f"/collections/{collection.pk}/delete/")
    assert response.status_code == 404  # Should not be able to delete other user's collections


@pytest.mark.django_db
def test_collection_export_unauthorized(client: Client):
    user = UserFactory.create(is_active=True)
    other_user = UserFactory.create(is_active=True)
    collection = CollectionFactory.create(owner=other_user)
    client.force_login(user)

    response = client.get(f"/collections/{collection.pk}/export/")
    assert response.status_code == 404  # Should not be able to export other user's collections


@pytest.mark.django_db
def test_collected_report_remove_unauthorized(client: Client):
    user = UserFactory.create(is_active=True)
    other_user = UserFactory.create(is_active=True)
    collection = CollectionFactory.create(owner=other_user)
    report = create_test_report()
    collection.reports.add(report)
    client.force_login(user)

    response = client.post(f"/collections/{collection.pk}/remove/{report.pk}/")
    assert response.status_code == 404  # Should not be able to remove from other user's collections


@pytest.mark.django_db
def test_collection_with_reports(client: Client):
    """Test collection detail view with reports"""
    user = UserFactory.create(is_active=True)
    collection = CollectionFactory.create(owner=user)
    report1 = create_test_report()
    report2 = create_test_report()
    collection.reports.add(report1, report2)
    client.force_login(user)

    response = client.get(f"/collections/{collection.pk}/")
    assert response.status_code == 200


@pytest.mark.django_db
def test_collection_detail_view_hides_withdrawn_reports(client: Client):
    user = UserFactory.create(is_active=True)
    collection = CollectionFactory.create(owner=user)
    live = create_test_report()
    withdrawn = create_test_report()
    collection.reports.add(live, withdrawn)
    Report.objects.filter(pk=withdrawn.pk).update(withdrawn_at=timezone.now())
    client.force_login(user)

    response = client.get(f"/collections/{collection.pk}/")

    assert response.status_code == 200
    reports = list(response.context["reports"])
    assert live in reports
    assert withdrawn not in reports
    # The membership row survives; only the listing hides it.
    assert collection.reports.count() == 2


@pytest.mark.django_db
def test_collection_select_view_add_withdrawn_report_is_not_found(client: Client):
    user, group = create_user_with_active_group()
    collection = CollectionFactory.create(owner=user)
    report = create_test_report()
    report.groups.add(group)
    Report.objects.filter(pk=report.pk).update(withdrawn_at=timezone.now())
    client.force_login(user)

    response = client.post(
        f"/collections/select/{report.pk}/", {"action": "add", "collection": collection.pk}
    )

    assert response.status_code == 404
    assert not collection.reports.contains(report)


@pytest.mark.django_db
def test_collection_count_badge_view_for_withdrawn_report_is_not_found(client: Client):
    user, group = create_user_with_active_group()
    report = create_test_report()
    report.groups.add(group)
    Report.objects.filter(pk=report.pk).update(withdrawn_at=timezone.now())
    client.force_login(user)

    response = client.get(f"/collections/count-badge/{report.pk}/")

    assert response.status_code == 404
