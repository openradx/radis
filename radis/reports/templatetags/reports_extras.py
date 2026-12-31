import re
from typing import Any, cast

from adit_radis_shared.accounts.models import User
from django.conf import settings
from django.template import Library

from ..models import Report

register = Library()

URL_SCHEME_PATTERN = re.compile(r"([a-z][a-z0-9+.-]*):", re.IGNORECASE)


@register.filter
def allowed_pacs_link(link: str) -> str:
    """Return the link if its URL scheme is allowed, otherwise an empty string.

    The scheme must be spelled out at the very start: browsers ignore leading
    control characters and line breaks within a scheme, so anything that does not
    match exactly is refused instead of being interpreted here.
    """
    match = URL_SCHEME_PATTERN.match(link)
    if match and match[1].lower() in settings.PACS_LINK_SCHEMES:
        return link
    return ""


@register.simple_tag(takes_context=True)
def can_view_report(context: dict[str, Any], report: Report) -> bool:
    user = cast(User, context["request"].user)
    active_group = user.active_group
    if not active_group:
        return False
    return report.groups.filter(pk=active_group.pk).exists()
