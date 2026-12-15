from typing import Any

from adit_radis_shared.common.types import AuthenticatedHttpRequest
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.core.exceptions import ImproperlyConfigured
from django.core.paginator import Paginator
from django.http import Http404, HttpRequest
from django.shortcuts import render
from django.views import View

from radis.search.forms import SearchForm, semantic_wait_notice
from radis.search.utils.query_parser import QueryParser, QueryTooDeepError

from .site import (
    FullTextSearch,
    SearchRequest,
    SemanticSearch,
    SemanticSearchUnavailable,
    search_provider,
)


class SearchView(LoginRequiredMixin, UserPassesTestMixin, View):
    permission_denied_message = "You must be logged in and have an active group"
    paginate_by = 25
    page_sizes = [10, 25, 50]
    request: AuthenticatedHttpRequest

    def test_func(self) -> bool | None:
        return self.request.user.active_group is not None

    def get(self, request: AuthenticatedHttpRequest, *args, **kwargs):
        if search_provider is None:
            raise ImproperlyConfigured("Search provider is not configured.")

        semantic_wait = search_provider.semantic_wait() if search_provider.semantic else 0.0
        form = SearchForm(
            request.GET, semantic=search_provider.semantic, semantic_wait=semantic_wait
        )
        context: dict[str, Any] = {"form": form, "page_sizes": self.page_sizes}

        if not form.is_valid():
            return render(request, "search/search.html", context)

        page_number = self.get_page_number(request)
        page_size: int = self.get_page_size(request)

        if page_size * page_number > search_provider.max_results:
            # https://github.com/django/django/blob/6f7c0a4d66f36c59ae9eafa168b455e462d81901/django/views/generic/list.py#L76
            raise Http404(f"Invalid page {page_number}.")

        offset = (page_number - 1) * page_size
        context["offset"] = offset

        active_group = self.request.user.active_group

        # TODO: when no active group is selected show user a error
        assert active_group

        semantic_mode = form.semantic_mode()
        context["semantic_mode"] = semantic_mode

        search: SearchRequest
        if semantic_mode:
            description = form.cleaned_data["description"]
            if not description:
                context["mode_notice"] = "Semantic mode needs a description."
                return render(request, "search/search.html", context)
            search = SemanticSearch(
                text=description,
                filters=form.to_filters(active_group.pk),
                offset=offset,
                limit=page_size,
            )
        else:
            try:
                query_node, fixes = QueryParser().parse(form.cleaned_data["query"])
            except QueryTooDeepError as err:
                form.add_error("query", str(err))
                return render(request, "search/search.html", context)
            if query_node is None:
                return render(request, "search/search.html", context)
            if len(fixes) > 0:
                context["fixed_query"] = QueryParser.unparse(query_node)
            search = FullTextSearch(
                query=query_node,
                filters=form.to_filters(active_group.pk),
                offset=offset,
                limit=page_size,
            )

        try:
            result = search_provider.search(search)
        except SemanticSearchUnavailable as exc:
            context["unavailable_notice"] = (
                "Semantic search is unavailable right now."
                if exc.retry_after is None
                else semantic_wait_notice(exc.retry_after)
            )
            return render(request, "search/search.html", context)
        context["total_count"] = result.total_count
        context["total_relation"] = result.total_relation

        # We don't allow to paginate through all results, but the provider tells
        # us how many results it can return
        max_size = min(result.total_count, search_provider.max_results)
        paginator = Paginator(range(max_size), page_size)
        context["paginator"] = paginator
        context["page_obj"] = paginator.get_page(page_number)
        context["documents"] = result.documents

        return render(request, "search/search.html", context)

    def get_page_number(self, request: HttpRequest) -> int:
        page = request.GET.get("page") or 1
        try:
            page_number = max(int(page), 1)
        except ValueError:
            page_number = 1
        return page_number

    def get_page_size(self, request: HttpRequest) -> int:
        page_size = request.GET.get("per_page") or self.paginate_by
        try:
            page_size = max(1, min(int(page_size), 100))
        except ValueError:
            page_size = self.paginate_by
        return page_size
