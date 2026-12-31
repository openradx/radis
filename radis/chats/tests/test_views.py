"""Async tests for the chats views (the app previously had zero tests).

These cover the LLM-backed flows -- chat creation (system-prompt assembly,
title generation), multi-turn updates (history assembly via get_role_display) --
plus ownership/permission behaviour.

The async LLM is mocked at the ``openai.AsyncOpenAI`` boundary used by
``AsyncChatClient``. The mock CAPTURES every ``chat.completions.create`` call so
we can assert the assembled message history reaches the model. Each call returns
a fresh awaitable (the view calls ``chat()`` more than once per request).
"""

import re
from html import unescape
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from adit_radis_shared.accounts.factories import GroupFactory, UserFactory
from channels.db import database_sync_to_async
from django.conf import settings
from django.test import AsyncClient, Client
from django.urls import reverse
from django.utils import timezone

from radis.chats.models import Chat, ChatMessage, ChatRole
from radis.core.utils.rate_limit import RateLimited
from radis.reports.factories import ReportFactory
from radis.reports.models import Report

# HTMX marker header. Passed via ``headers=`` so the test client sets HTTP_HX_REQUEST,
# which the views require (a missing header raises SuspiciousOperation -> 400).
HX_HEADERS = {"HX-Request": "true"}


@pytest.fixture(autouse=True)
def _disable_debug_toolbar(settings):
    """The dev env (example.env) sets FORCE_DEBUG_TOOLBAR=true, which makes the
    debug toolbar try to render on every HTML response and then fail to reverse
    its 'djdt' URLs (not in the test URLconf). Force it off for these tests --
    this mirrors radis.settings.test."""
    settings.DEBUG_TOOLBAR_CONFIG = {"SHOW_TOOLBAR_CALLBACK": lambda request: False}


class _AsyncCapture:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []


def make_capturing_async_openai_mock(*contents: str) -> tuple[MagicMock, _AsyncCapture]:
    """Fake ``openai.AsyncOpenAI``.

    ``contents`` are returned in order across successive ``chat.completions.create``
    calls (the last is reused if more calls happen). Each call yields a fresh
    awaitable and records the request kwargs.
    """
    capture = _AsyncCapture()
    responses = list(contents)

    async def fake_create(**kwargs: Any) -> MagicMock:
        capture.calls.append(kwargs)
        idx = min(len(capture.calls) - 1, len(responses) - 1)
        content = responses[idx]
        return MagicMock(choices=[MagicMock(message=MagicMock(content=content))])

    openai_mock = MagicMock()
    openai_mock.chat.completions.create = fake_create
    return openai_mock, capture


def assert_form_replaces_itself(content: str) -> None:
    """The response brings its own #chat-with-form, so an inner swap would nest two of them."""
    assert content.count('hx-target="#chat-with-form"') == 1
    assert content.count('hx-swap="outerHTML"') == 1


def assert_prompt_grows_and_submits_on_enter(content: str) -> None:
    """The Alpine directives of the prompt, see core.js, only work inside of an x-data."""
    [textarea] = re.findall(r"<textarea[^>]*>", content)
    assert {"x-data", "x-grow", "x-prompt", 'rows="1"'} <= set(textarea.rstrip(">").split())


def assert_is_chat_partial(content: str) -> None:
    """The HTMX response holds the out-of-band heading and the form, not a whole page."""
    assert "<html" not in content
    assert content.count('<div id="chat-heading" hx-swap-oob="true">') == 1
    assert content.count('<div id="chat-with-form">') == 1
    assert_form_replaces_itself(content)
    assert_prompt_grows_and_submits_on_enter(content)


def assert_is_chat_page(content: str) -> None:
    assert content.count("<html") == 1
    assert content.count('<div id="chat-heading"') == 1
    assert content.count('<div id="chat-with-form">') == 1
    assert_form_replaces_itself(content)
    assert_prompt_grows_and_submits_on_enter(content)


async def _login(user) -> AsyncClient:
    client = AsyncClient()
    await database_sync_to_async(client.force_login)(user)
    return client


async def _create_user_with_active_group():
    """A user whose active group is the group the test's reports are put into."""

    def _create():
        user = UserFactory.create(is_active=True)
        group = GroupFactory.create()
        user.groups.add(group)
        user.active_group = group
        user.save()
        return user, group

    return await database_sync_to_async(_create)()


# --------------------------------------------------------------------------- #
# chat_create_view
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_create_chat_general_prompt_persists_messages_and_title():
    user = await database_sync_to_async(UserFactory.create)(is_active=True)
    client = await _login(user)

    openai_mock, capture = make_capturing_async_openai_mock("LLM answer", "Generated Title")
    with patch("openai.AsyncOpenAI", return_value=openai_mock):
        resp = await client.post(
            reverse("chat_create"),
            data={"prompt": "What is pneumonia?", "report_id": ""},
            headers=HX_HEADERS,
        )

    assert resp.status_code == 200

    chat = await database_sync_to_async(Chat.objects.get)()
    assert await database_sync_to_async(lambda: chat.owner)() == user
    assert await database_sync_to_async(lambda: chat.report)() is None
    # Title comes from the (stripped, punctuation-trimmed) second LLM response.
    assert chat.title == "Generated Title"

    assert resp["HX-Push-Url"] == reverse("chat_detail", args=[chat.pk])
    content = resp.content.decode()
    assert_is_chat_partial(content)
    assert "Chat: Generated Title" in content
    assert "What is pneumonia?" in content
    assert "LLM answer" in content
    # The next prompt continues the new chat instead of creating another one.
    assert f'hx-post="{reverse("chat_update", args=[chat.pk])}"' in content
    # The system prompt is internal.
    assert settings.CHAT_GENERAL_SYSTEM_PROMPT not in unescape(content)

    # Three messages stored in order: SYSTEM, USER, ASSISTANT.
    msgs = await database_sync_to_async(
        lambda: list(chat.messages.order_by("id").values_list("role", "content"))
    )()
    assert [m[0] for m in msgs] == [ChatRole.SYSTEM, ChatRole.USER, ChatRole.ASSISTANT]
    assert msgs[1][1] == "What is pneumonia?"
    assert msgs[2][1] == "LLM answer"

    # Two LLM calls: one for the answer, one for the title.
    assert len(capture.calls) == 2
    # The answer call sends the general system prompt + the user prompt.
    answer_messages = capture.calls[0]["messages"]
    assert answer_messages[0]["content"] == settings.CHAT_GENERAL_SYSTEM_PROMPT
    assert answer_messages[1]["content"] == "What is pneumonia?"
    # The title call passes max_completion_tokens (the answer call does not).
    assert "max_completion_tokens" not in capture.calls[0]
    assert capture.calls[1]["max_completion_tokens"] == 20


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_create_chat_with_report_embeds_report_body_in_system_prompt():
    user, group = await _create_user_with_active_group()
    report = await database_sync_to_async(ReportFactory.create)(body="UNIQUE-REPORT-FINDINGS-XYZ")
    await database_sync_to_async(report.groups.add)(group)
    client = await _login(user)

    openai_mock, capture = make_capturing_async_openai_mock("answer", "title")
    with patch("openai.AsyncOpenAI", return_value=openai_mock):
        resp = await client.post(
            reverse("chat_create"),
            data={"prompt": "Summarize", "report_id": str(report.pk)},
            headers=HX_HEADERS,
        )

    assert resp.status_code == 200

    chat = await database_sync_to_async(Chat.objects.get)()
    assert await database_sync_to_async(lambda: chat.report)() == report

    content = resp.content.decode()
    assert_is_chat_partial(content)
    assert content.count("UNIQUE-REPORT-FINDINGS-XYZ") == 1
    assert reverse("report_detail", args=[report.pk]) in content

    # The report body must be substituted into the system prompt that reaches the LLM.
    system_prompt = capture.calls[0]["messages"][0]["content"]
    assert "UNIQUE-REPORT-FINDINGS-XYZ" in system_prompt

    # And it must be persisted as the stored SYSTEM message.
    system_msg = await database_sync_to_async(
        lambda: chat.messages.get(role=ChatRole.SYSTEM).content
    )()
    assert "UNIQUE-REPORT-FINDINGS-XYZ" in system_msg


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_create_chat_with_report_outside_active_group_is_not_found():
    user, _group = await _create_user_with_active_group()
    other_group = await database_sync_to_async(GroupFactory.create)()
    report = await database_sync_to_async(ReportFactory.create)(body="OTHER-GROUP-FINDINGS")
    await database_sync_to_async(report.groups.add)(other_group)
    client = await _login(user)

    openai_mock, capture = make_capturing_async_openai_mock("answer", "title")
    with patch("openai.AsyncOpenAI", return_value=openai_mock):
        resp = await client.post(
            reverse("chat_create"),
            data={"prompt": "Summarize", "report_id": str(report.pk)},
            headers=HX_HEADERS,
        )

    # The report is not visible through the user's active group, so the POST must
    # behave like the GET path: not found, nothing sent to the LLM, nothing stored.
    assert resp.status_code == 404
    assert capture.calls == []
    assert await database_sync_to_async(Chat.objects.count)() == 0


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_create_chat_with_report_without_active_group_is_forbidden():
    user = await database_sync_to_async(UserFactory.create)(is_active=True)
    report = await database_sync_to_async(ReportFactory.create)(body="UNGROUPED-FINDINGS")
    client = await _login(user)

    openai_mock, capture = make_capturing_async_openai_mock("answer", "title")
    with patch("openai.AsyncOpenAI", return_value=openai_mock):
        resp = await client.post(
            reverse("chat_create"),
            data={"prompt": "Summarize", "report_id": str(report.pk)},
            headers=HX_HEADERS,
        )

    assert resp.status_code == 403
    assert capture.calls == []
    assert await database_sync_to_async(Chat.objects.count)() == 0


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_create_chat_post_without_htmx_is_rejected():
    user = await database_sync_to_async(UserFactory.create)(is_active=True)
    client = await _login(user)

    openai_mock, _ = make_capturing_async_openai_mock("a", "t")
    with patch("openai.AsyncOpenAI", return_value=openai_mock):
        # No HX header -> SuspiciousOperation -> 400.
        resp = await client.post(reverse("chat_create"), data={"prompt": "hi", "report_id": ""})

    assert resp.status_code == 400
    assert await database_sync_to_async(Chat.objects.count)() == 0


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_create_chat_with_blank_prompt_renders_the_form_error():
    user = await database_sync_to_async(UserFactory.create)(is_active=True)
    client = await _login(user)

    openai_mock, capture = make_capturing_async_openai_mock("answer", "title")
    with patch("openai.AsyncOpenAI", return_value=openai_mock):
        resp = await client.post(
            reverse("chat_create"), data={"prompt": " ", "report_id": ""}, headers=HX_HEADERS
        )

    assert resp.status_code == 200
    content = resp.content.decode()
    assert_is_chat_partial(content)
    assert "This field is required." in content
    assert capture.calls == []


# --------------------------------------------------------------------------- #
# chat_update_view (multi-turn history)
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_update_chat_sends_full_history_and_appends_turn():
    user = await database_sync_to_async(UserFactory.create)(is_active=True)
    client = await _login(user)

    # Seed a chat with an existing system/user/assistant turn.
    chat = await database_sync_to_async(Chat.objects.create)(owner=user, title="t")
    await database_sync_to_async(ChatMessage.objects.create)(
        chat=chat, role=ChatRole.SYSTEM, content="SYS-PROMPT"
    )
    await database_sync_to_async(ChatMessage.objects.create)(
        chat=chat, role=ChatRole.USER, content="first question"
    )
    await database_sync_to_async(ChatMessage.objects.create)(
        chat=chat, role=ChatRole.ASSISTANT, content="first answer"
    )

    openai_mock, capture = make_capturing_async_openai_mock("second answer")
    with patch("openai.AsyncOpenAI", return_value=openai_mock):
        resp = await client.post(
            reverse("chat_update", args=[chat.pk]),
            data={"prompt": "second question"},
            headers=HX_HEADERS,
        )

    assert resp.status_code == 200
    assert len(capture.calls) == 1

    # History is rebuilt from stored messages (roles lowercased via
    # get_role_display) + the new user prompt -- SYSTEM is NOT excluded here.
    sent = capture.calls[0]["messages"]
    assert sent == [
        {"role": "system", "content": "SYS-PROMPT"},
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "first answer"},
        {"role": "user", "content": "second question"},
    ]

    content = resp.content.decode()
    assert_is_chat_partial(content)
    shown = ["first question", "first answer", "second question", "second answer"]
    positions = [content.index(text) for text in shown]
    assert positions == sorted(positions)
    assert "SYS-PROMPT" not in content

    # The new user + assistant messages were persisted.
    roles = await database_sync_to_async(
        lambda: list(chat.messages.order_by("id").values_list("role", "content"))
    )()
    assert roles[-2] == (ChatRole.USER, "second question")
    assert roles[-1] == (ChatRole.ASSISTANT, "second answer")


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_update_chat_renders_an_error_when_the_llm_is_rate_limited():
    user = await database_sync_to_async(UserFactory.create)(is_active=True)
    client = await _login(user)
    chat = await database_sync_to_async(Chat.objects.create)(owner=user, title="t")
    await database_sync_to_async(ChatMessage.objects.create)(
        chat=chat, role=ChatRole.USER, content="first question"
    )

    with patch("radis.chats.views.AsyncChatClient.chat", side_effect=RateLimited):
        resp = await client.post(
            reverse("chat_update", args=[chat.pk]),
            data={"prompt": "second question"},
            headers=HX_HEADERS,
        )

    assert resp.status_code == 200
    content = resp.content.decode()
    assert_is_chat_partial(content)
    assert "The LLM service is busy." in content
    assert "first question" in content
    # The failed prompt stays in the form so that it can be sent again.
    assert "second question</textarea>" in content
    assert await database_sync_to_async(chat.messages.count)() == 1


# --------------------------------------------------------------------------- #
# Ownership / permissions
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_update_chat_owned_by_other_user_is_blocked():
    """Ownership is enforced on update: a non-owner gets a 404 (consistent with
    chat_detail_view / chat_delete_view) and the LLM is never consulted.
    """
    owner = await database_sync_to_async(UserFactory.create)(is_active=True)
    other = await database_sync_to_async(UserFactory.create)(is_active=True)
    chat = await database_sync_to_async(Chat.objects.create)(owner=owner, title="t")
    await database_sync_to_async(ChatMessage.objects.create)(
        chat=chat, role=ChatRole.SYSTEM, content="s"
    )

    client = await _login(other)
    openai_mock, capture = make_capturing_async_openai_mock("nope")
    with patch("openai.AsyncOpenAI", return_value=openai_mock):
        response = await client.post(
            reverse("chat_update", args=[chat.pk]),
            data={"prompt": "hello"},
            headers=HX_HEADERS,
        )
    assert response.status_code == 404

    # The LLM must never be consulted for a chat the user does not own.
    assert len(capture.calls) == 0
    # No new messages were appended to the victim's chat.
    assert await database_sync_to_async(chat.messages.count)() == 1


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_detail_view_only_returns_own_chat():
    owner = await database_sync_to_async(UserFactory.create)(is_active=True)
    other = await database_sync_to_async(UserFactory.create)(is_active=True)
    chat = await database_sync_to_async(Chat.objects.create)(owner=owner, title="t")

    # Owner can read it.
    owner_client = await _login(owner)
    resp_owner = await owner_client.get(reverse("chat_detail", args=[chat.pk]))
    assert resp_owner.status_code == 200

    # A different user cannot.
    other_client = await _login(other)
    resp_other = await other_client.get(reverse("chat_detail", args=[chat.pk]))
    assert resp_other.status_code == 404


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_chat_list_requires_login():
    client = AsyncClient()
    resp = await client.get(reverse("chat_list"))
    # LoginRequired -> redirect to login.
    assert resp.status_code == 302
    location = resp["Location"]
    assert "/login" in location or "next=" in location


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_create_chat_renders_an_error_when_the_provider_rejects_the_request():
    """A provider that rejects a configured model parameter must not 500 the chat view.

    Chat sends the model's params as extra_body, so a spec the endpoint dislikes turns
    every message into a BadRequestError; that has to degrade like a rate limit does.
    """
    from radis.chats.utils.testing_helpers import make_bad_request_error

    user = await database_sync_to_async(UserFactory.create)(is_active=True)
    client = await _login(user)

    openai_mock = MagicMock()
    openai_mock.chat.completions.create.side_effect = make_bad_request_error()

    with patch("openai.AsyncOpenAI", return_value=openai_mock):
        resp = await client.post(
            reverse("chat_create"),
            data={"prompt": "What is pneumonia?", "report_id": ""},
            headers=HX_HEADERS,
        )

    assert resp.status_code == 200
    # Nothing persisted, and no exception escaped the view.
    assert await database_sync_to_async(Chat.objects.count)() == 0

    # The user is told the request failed, and not that the service is merely busy:
    # a rejected parameter does not get better by trying again.
    content = resp.content.decode()
    assert_is_chat_partial(content)
    assert "The LLM service could not answer this request." in content
    assert "busy" not in content


# --------------------------------------------------------------------------- #
# Withdrawn reports
# --------------------------------------------------------------------------- #


@pytest.mark.django_db
def test_chat_list_hides_chats_on_withdrawn_reports(client: Client):
    user = UserFactory.create(is_active=True)
    Chat.objects.create(owner=user, title="general chat")
    report = ReportFactory.create()
    Chat.objects.create(owner=user, title="report chat", report=report)
    Report.objects.filter(pk=report.pk).update(withdrawn_at=timezone.now())
    client.force_login(user)

    response = client.get(reverse("chat_list"))

    content = response.content.decode()
    assert "chats/chats.css" in content
    assert "general chat" in content
    assert "report chat" not in content


@pytest.mark.django_db
def test_chat_detail_404s_when_report_withdrawn(client: Client):
    user = UserFactory.create(is_active=True)
    report = ReportFactory.create()
    chat = Chat.objects.create(owner=user, title="report chat", report=report)
    Report.objects.filter(pk=report.pk).update(withdrawn_at=timezone.now())
    client.force_login(user)

    response = client.get(reverse("chat_detail", args=[chat.pk]))

    assert response.status_code == 404


@pytest.mark.django_db
def test_chat_detail_still_serves_reportless_chats(client: Client):
    user = UserFactory.create(is_active=True)
    chat = Chat.objects.create(owner=user, title="general chat")
    client.force_login(user)

    response = client.get(reverse("chat_detail", args=[chat.pk]))

    assert response.status_code == 200


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_create_chat_post_with_withdrawn_report_is_not_found():
    user, group = await _create_user_with_active_group()
    report = await database_sync_to_async(ReportFactory.create)(body="WITHDRAWN-FINDINGS")
    await database_sync_to_async(report.groups.add)(group)
    await database_sync_to_async(Report.objects.filter(pk=report.pk).update)(
        withdrawn_at=timezone.now()
    )
    client = await _login(user)

    openai_mock, capture = make_capturing_async_openai_mock("answer", "title")
    with patch("openai.AsyncOpenAI", return_value=openai_mock):
        resp = await client.post(
            reverse("chat_create"),
            data={"prompt": "Summarize", "report_id": str(report.pk)},
            headers=HX_HEADERS,
        )

    assert resp.status_code == 404
    assert capture.calls == []
    assert await database_sync_to_async(Chat.objects.count)() == 0


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_create_chat_page_opens_for_a_live_report_only():
    user, group = await _create_user_with_active_group()
    live = await database_sync_to_async(ReportFactory.create)()
    gone = await database_sync_to_async(ReportFactory.create)()
    for report in (live, gone):
        await database_sync_to_async(report.groups.add)(group)
    await database_sync_to_async(Report.objects.filter(pk=gone.pk).update)(
        withdrawn_at=timezone.now()
    )
    client = await _login(user)

    live_resp = await client.get(reverse("chat_create"), {"report_id": live.pk})
    gone_resp = await client.get(reverse("chat_create"), {"report_id": gone.pk})

    assert live_resp.status_code == 200
    assert_is_chat_page(live_resp.content.decode())
    assert gone_resp.status_code == 404


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_update_chat_on_withdrawn_report_is_not_found():
    user = await database_sync_to_async(UserFactory.create)(is_active=True)
    report = await database_sync_to_async(ReportFactory.create)()
    chat = await database_sync_to_async(Chat.objects.create)(owner=user, title="t", report=report)
    await database_sync_to_async(ChatMessage.objects.create)(
        chat=chat, role=ChatRole.SYSTEM, content="SYS-PROMPT"
    )
    await database_sync_to_async(Report.objects.filter(pk=report.pk).update)(
        withdrawn_at=timezone.now()
    )
    client = await _login(user)

    openai_mock, capture = make_capturing_async_openai_mock("answer")
    with patch("openai.AsyncOpenAI", return_value=openai_mock):
        resp = await client.post(
            reverse("chat_update", args=[chat.pk]),
            data={"prompt": "another question"},
            headers=HX_HEADERS,
        )

    assert resp.status_code == 404
    assert capture.calls == []
    assert await database_sync_to_async(chat.messages.count)() == 1


@pytest.mark.django_db
def test_chat_on_a_live_report_stays_listed_and_readable(client: Client):
    user = UserFactory.create(is_active=True)
    chat = Chat.objects.create(owner=user, title="live report chat", report=ReportFactory.create())
    client.force_login(user)

    listing = client.get(reverse("chat_list"))
    detail = client.get(reverse("chat_detail", args=[chat.pk]))

    assert "live report chat" in listing.content.decode()
    assert detail.status_code == 200
    assert_is_chat_page(detail.content.decode())
