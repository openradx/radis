from unittest.mock import patch

import pytest
from adit_radis_shared.accounts.factories import GroupFactory, UserFactory
from django.core import mail
from procrastinate.contrib.django.models import ProcrastinateJob

from radis.core.models import AnalysisJob, AnalysisTask
from radis.core.utils.model_utils import cancel_job
from radis.extractions import site as extraction_site
from radis.extractions.factories import ExtractionJobFactory, ExtractionTaskFactory
from radis.extractions.models import ExtractionInstance, ExtractionJob, ExtractionTask
from radis.extractions.site import ExtractionRetrievalProvider
from radis.extractions.tasks import process_extraction_job
from radis.pgsearch.providers import count as pgsearch_count
from radis.pgsearch.providers import retrieve as pgsearch_retrieve
from radis.reports.factories import LanguageFactory, ReportFactory
from radis.search.site import FullTextSearch


@pytest.mark.django_db
def test_process_extraction_job_only_enqueues_tasks_after_job_is_pending(monkeypatch):
    """
    Regression test for #197:
    Tasks must never be enqueued while the job is still PREPARING.
    """

    user = UserFactory.create(is_active=True)
    group = GroupFactory.create()
    language = LanguageFactory.create(code="en")

    job = ExtractionJob.objects.create(
        owner=user,
        group=group,
        title="Test Extraction",
        query="test",
        language=language,
        status=ExtractionJob.Status.PENDING,
    )

    doc_ids = ["DOC-1", "DOC-2"]
    for doc_id in doc_ids:
        ReportFactory.create(document_id=doc_id)

    provider = ExtractionRetrievalProvider(
        name="dummy",
        count=lambda _search: len(doc_ids),
        retrieve=lambda _search: doc_ids,
    )
    monkeypatch.setattr(extraction_site, "extraction_retrieval_provider", provider)

    enqueue_job_statuses: list[str] = []

    def fake_delay(self: ExtractionTask) -> None:
        enqueue_job_statuses.append(self.job.status)

    monkeypatch.setattr(ExtractionTask, "delay", fake_delay, raising=True)

    process_extraction_job(int(job.pk))

    assert enqueue_job_statuses  # at least one task was enqueued
    assert all(status == ExtractionJob.Status.PENDING for status in enqueue_job_statuses)


def _dummy_provider(doc_ids: list[str]) -> ExtractionRetrievalProvider:
    return ExtractionRetrievalProvider(
        name="dummy",
        count=lambda _search: len(doc_ids),
        retrieve=lambda _search: doc_ids,
    )


@pytest.mark.django_db
def test_refired_prep_job_in_preparing_rebuilds_partial_tasks(monkeypatch, settings):
    """A crash during preparation leaves a partial task set. Running the prep again must
    not accept it as complete: it drops the leftovers and prepares all batches."""
    settings.EXTRACTION_TASK_BATCH_SIZE = 2
    user = UserFactory.create(is_active=True)
    group = GroupFactory.create()
    doc_ids = [f"DOC-{i}" for i in range(5)]  # 3 batches of size 2
    for doc_id in doc_ids:
        ReportFactory.create(document_id=doc_id)
    monkeypatch.setattr(extraction_site, "extraction_retrieval_provider", _dummy_provider(doc_ids))

    job = ExtractionJobFactory.create(
        owner=user, group=group, query="test", status=AnalysisJob.Status.PREPARING
    )
    # Leftover from the crashed attempt: only the first batch was created.
    partial_task = ExtractionTaskFactory.create(job=job, status=AnalysisTask.Status.PENDING)

    with patch.object(ExtractionTask, "delay", autospec=True) as mock_delay:
        process_extraction_job(int(job.pk))

    job.refresh_from_db()
    assert job.status == AnalysisJob.Status.PENDING
    assert not ExtractionTask.objects.filter(pk=partial_task.pk).exists()
    assert job.tasks.count() == 3
    assert ExtractionInstance.objects.filter(task__job=job).count() == 5
    assert mock_delay.call_count == 3


@pytest.mark.django_db
def test_pending_job_with_tasks_only_enqueues_them(monkeypatch):
    """A crash after preparation finished (job PENDING, tasks created but not all
    enqueued) must not rebuild: existing tasks are kept and enqueued."""
    monkeypatch.setattr(
        extraction_site,
        "extraction_retrieval_provider",
        _dummy_provider(["MUST-NOT-BE-RETRIEVED"]),
    )
    user = UserFactory.create()
    job = ExtractionJobFactory.create(owner=user, status=AnalysisJob.Status.PENDING)
    task = ExtractionTaskFactory.create(job=job, status=AnalysisTask.Status.PENDING)

    with patch.object(ExtractionTask, "delay", autospec=True) as mock_delay:
        process_extraction_job(int(job.pk))

    job.refresh_from_db()
    assert job.status == AnalysisJob.Status.PENDING
    assert list(job.tasks.values_list("pk", flat=True)) == [task.pk]
    mock_delay.assert_called_once()


@pytest.mark.django_db
def test_extraction_prep_job_in_unexpected_status_is_ignored():
    user = UserFactory.create()
    job = ExtractionJobFactory.create(owner=user, status=AnalysisJob.Status.SUCCESS)

    process_extraction_job(int(job.pk))  # must not raise

    job.refresh_from_db()
    assert job.status == AnalysisJob.Status.SUCCESS


@pytest.mark.django_db
def test_process_extraction_job_with_no_language_matches_each_documents_own_config(monkeypatch):
    """An ExtractionJob with ``language=None`` ("All") must not silently
    restrict retrieval to a single language's text-search config -- mirrors
    ``radis.pgsearch.tests.test_language_config
    .test_documents_in_different_languages_are_each_matched_under_their_own_config``,
    but exercised end-to-end through the extraction task pipeline (real
    pgsearch provider, real ``ExtractionTask``/``ExtractionInstance``
    creation) with a job whose language is None.
    """
    user = UserFactory.create(is_active=True)
    group = GroupFactory.create()

    english = ReportFactory.create(
        document_id="EXTRACT-EN",
        body="Findings: large pleural effusion.",
        language=LanguageFactory.create(code="en"),
    )
    english.groups.add(group)
    german = ReportFactory.create(
        document_id="EXTRACT-DE",
        body="Befund: Pleuraergüsse beidseits.",
        language=LanguageFactory.create(code="de"),
    )
    german.groups.add(group)

    provider = ExtractionRetrievalProvider(
        name="pgsearch",
        count=pgsearch_count,
        retrieve=pgsearch_retrieve,
    )
    monkeypatch.setattr(extraction_site, "extraction_retrieval_provider", provider)
    monkeypatch.setattr(ExtractionTask, "delay", lambda self: None, raising=True)

    def matched_document_ids(query: str) -> set[str]:
        job = ExtractionJob.objects.create(
            owner=user,
            group=group,
            title="No-language extraction",
            query=query,
            language=None,
            status=ExtractionJob.Status.PENDING,
        )
        process_extraction_job(int(job.pk))
        return set(
            ExtractionInstance.objects.filter(task__job=job).values_list(
                "report__document_id", flat=True
            )
        )

    # Each query term is only stemmed/matched correctly under its own
    # document's language config -- 'effusion' under english, 'Pleuraerguss'
    # under german. With language=None both branches are searched, so each
    # query still reaches the document written in that language.
    assert matched_document_ids("effusion") == {english.document_id}
    assert matched_document_ids("Pleuraerguss") == {german.document_id}


@pytest.mark.django_db
def test_extraction_retrieval_never_calls_the_embedding_service(monkeypatch, settings):
    from radis.core.utils.model_spec import parse_model_spec
    from radis.search.site import FullTextSearch, SearchFilters
    from radis.search.utils.query_parser import QueryParser

    def must_not_embed(text: str, caller: str) -> list[float] | None:
        raise AssertionError("must not embed")

    settings.EMBEDDINGS_MODEL = parse_model_spec("qwen3")
    # Patched above the query-embedding cache, so a vector cached by an earlier test
    # cannot hide an embedding attempt.
    monkeypatch.setattr("radis.pgsearch.providers._embed_query_cached", must_not_embed)
    group = GroupFactory.create()
    report = ReportFactory.create(
        body="Befund: Pneumothorax links.", language=LanguageFactory.create(code="de")
    )
    report.groups.add(group)
    node, _ = QueryParser().parse("Pneumothorax")
    assert node is not None
    request = FullTextSearch(
        query=node,
        filters=SearchFilters(group=group.pk, language="de"),
        offset=0,
        limit=None,
    )

    assert pgsearch_count(request) == 1
    assert list(pgsearch_retrieve(request)) == [report.document_id]


@pytest.mark.django_db(transaction=True)
def test_crash_while_enqueueing_rolls_back_the_pending_flip(monkeypatch, settings):
    """The PENDING flip and the task enqueues commit together. If the worker dies mid-loop,
    nothing is committed: the job is still PREPARING and the re-run rebuilds from scratch,
    instead of a half-enqueued PENDING job whose remaining tasks nothing would ever enqueue."""
    settings.PROCRASTINATE_READONLY_MODELS = False
    settings.EXTRACTION_TASK_BATCH_SIZE = 2
    user = UserFactory.create(is_active=True)
    group = GroupFactory.create()
    doc_ids = [f"DOC-{i}" for i in range(4)]  # 2 batches of size 2
    for doc_id in doc_ids:
        ReportFactory.create(document_id=doc_id)
    monkeypatch.setattr(extraction_site, "extraction_retrieval_provider", _dummy_provider(doc_ids))

    job = ExtractionJobFactory.create(owner=user, group=group, status=ExtractionJob.Status.PENDING)

    real_delay = ExtractionTask.delay
    calls = {"n": 0}

    def dies_on_second_enqueue(self):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("worker killed mid-enqueue")
        real_delay(self)

    monkeypatch.setattr(ExtractionTask, "delay", dies_on_second_enqueue, raising=True)

    with pytest.raises(RuntimeError):
        process_extraction_job(int(job.pk))

    job.refresh_from_db()
    assert job.status == ExtractionJob.Status.PREPARING  # the flip rolled back
    assert not job.tasks.filter(queued_job__isnull=False).exists()  # so did the first enqueue
    task_pks = list(job.tasks.values_list("pk", flat=True))
    assert not ProcrastinateJob.objects.filter(
        task_name="radis.extractions.tasks.process_extraction_task", args__task_id__in=task_pks
    ).exists()


def _provider_matching(
    doc_ids: list[str], seen: dict[str, FullTextSearch]
) -> ExtractionRetrievalProvider:
    """A provider over ``doc_ids`` that counts the way the real one does: up to the
    search's limit. The searches it is asked are recorded under "count"/"retrieve"."""

    def count(search: FullTextSearch) -> int:
        seen["count"] = search
        return len(doc_ids) if search.limit is None else min(len(doc_ids), search.limit)

    def retrieve(search: FullTextSearch) -> list[str]:
        seen["retrieve"] = search
        return doc_ids

    return ExtractionRetrievalProvider(name="dummy", count=count, retrieve=retrieve)


@pytest.mark.django_db
def test_preparation_fails_the_job_when_the_cohort_has_outgrown_the_maximum(monkeypatch, settings):
    """A job can wait days for verification while the archive grows. Preparing it
    must re-check the maximum and fail it with a message rather than silently
    covering a cohort the form would have refused."""
    settings.EXTRACTION_MAXIMUM_REPORTS_COUNT = 2
    doc_ids = [f"DOC-{i}" for i in range(3)]
    for doc_id in doc_ids:
        ReportFactory.create(document_id=doc_id)
    monkeypatch.setattr(
        extraction_site, "extraction_retrieval_provider", _provider_matching(doc_ids, {})
    )
    job = ExtractionJobFactory.create(
        owner=UserFactory.create(), group=GroupFactory.create(), status=AnalysisJob.Status.PENDING
    )

    with patch.object(ExtractionTask, "delay", autospec=True) as mock_delay:
        process_extraction_job(int(job.pk))

    job.refresh_from_db()
    assert job.status == AnalysisJob.Status.FAILURE
    assert "more than 2 reports" in job.message
    assert job.ended_at is not None
    assert job.queued_job_id is None
    assert not job.tasks.exists()
    mock_delay.assert_not_called()


@pytest.mark.django_db
def test_preparation_failure_sends_the_finished_mail_when_requested(monkeypatch, settings):
    settings.EXTRACTION_MAXIMUM_REPORTS_COUNT = 1
    doc_ids = ["DOC-0", "DOC-1"]
    for doc_id in doc_ids:
        ReportFactory.create(document_id=doc_id)
    monkeypatch.setattr(
        extraction_site, "extraction_retrieval_provider", _provider_matching(doc_ids, {})
    )
    job = ExtractionJobFactory.create(
        owner=UserFactory.create(),
        group=GroupFactory.create(),
        status=AnalysisJob.Status.PENDING,
        send_finished_mail=True,
    )

    process_extraction_job(int(job.pk))

    assert len(mail.outbox) == 1
    assert job.owner.email in mail.outbox[0].to


@pytest.mark.django_db
def test_preparation_counts_with_a_bound_and_retrieves_without_one(monkeypatch, settings):
    settings.EXTRACTION_MAXIMUM_REPORTS_COUNT = 2
    doc_ids = ["DOC-0", "DOC-1"]
    for doc_id in doc_ids:
        ReportFactory.create(document_id=doc_id)
    seen: dict[str, FullTextSearch] = {}
    monkeypatch.setattr(
        extraction_site, "extraction_retrieval_provider", _provider_matching(doc_ids, seen)
    )
    job = ExtractionJobFactory.create(
        owner=UserFactory.create(), group=GroupFactory.create(), status=AnalysisJob.Status.PENDING
    )

    with patch.object(ExtractionTask, "delay", autospec=True):
        process_extraction_job(int(job.pk))

    job.refresh_from_db()
    assert job.status == AnalysisJob.Status.PENDING
    assert seen["count"].limit == 3
    assert seen["retrieve"].limit is None
    assert ExtractionInstance.objects.filter(task__job=job).count() == 2


@pytest.mark.django_db
def test_preparation_fails_the_job_when_the_search_matches_no_reports(monkeypatch, settings):
    """The form refuses an empty search, but the matching reports can be deleted while
    the job waits for verification. Without tasks nothing would ever end a PENDING
    job, so preparation must fail it instead."""
    settings.EXTRACTION_MAXIMUM_REPORTS_COUNT = 2
    monkeypatch.setattr(
        extraction_site, "extraction_retrieval_provider", _provider_matching([], {})
    )
    job = ExtractionJobFactory.create(
        owner=UserFactory.create(), group=GroupFactory.create(), status=AnalysisJob.Status.PENDING
    )

    with patch.object(ExtractionTask, "delay", autospec=True) as mock_delay:
        process_extraction_job(int(job.pk))

    job.refresh_from_db()
    assert job.status == AnalysisJob.Status.FAILURE
    assert "matches any reports" in job.message
    assert job.ended_at is not None
    assert job.queued_job_id is None
    assert not job.tasks.exists()
    mock_delay.assert_not_called()


@pytest.mark.django_db
def test_preparation_failure_does_not_overwrite_a_cancel_issued_during_the_count(
    monkeypatch, settings
):
    """Counting a large cohort takes a while, long enough for the user to cancel the
    PREPARING job. The failure the count then leads to must not replace that cancel,
    and no finished mail may claim the job failed."""
    settings.EXTRACTION_MAXIMUM_REPORTS_COUNT = 1
    doc_ids = ["DOC-0", "DOC-1"]
    for doc_id in doc_ids:
        ReportFactory.create(document_id=doc_id)
    provider = _provider_matching(doc_ids, {})

    def count_while_the_user_cancels(search: FullTextSearch) -> int:
        ExtractionJob.objects.filter(status=AnalysisJob.Status.PREPARING).update(
            status=AnalysisJob.Status.CANCELED
        )
        return provider.count(search)

    monkeypatch.setattr(
        extraction_site,
        "extraction_retrieval_provider",
        ExtractionRetrievalProvider(
            name="dummy", count=count_while_the_user_cancels, retrieve=provider.retrieve
        ),
    )
    job = ExtractionJobFactory.create(
        owner=UserFactory.create(),
        group=GroupFactory.create(),
        status=AnalysisJob.Status.PENDING,
        send_finished_mail=True,
    )

    process_extraction_job(int(job.pk))

    job.refresh_from_db()
    assert job.status == AnalysisJob.Status.CANCELED
    assert job.queued_job_id is None
    assert not job.tasks.exists()
    assert len(mail.outbox) == 0


def _prepared_job(monkeypatch, settings, doc_count: int, retrieve=None, **job_kwargs):
    """A job whose search matches ``doc_count`` reports, two per task."""
    settings.EXTRACTION_TASK_BATCH_SIZE = 2
    doc_ids = [f"DOC-{i}" for i in range(doc_count)]
    for doc_id in doc_ids:
        ReportFactory.create(document_id=doc_id)
    provider = ExtractionRetrievalProvider(
        name="dummy",
        count=lambda _search: len(doc_ids),
        retrieve=(lambda _search: retrieve(doc_ids)) if retrieve else (lambda _search: doc_ids),
    )
    monkeypatch.setattr(extraction_site, "extraction_retrieval_provider", provider)
    job_kwargs.setdefault("status", AnalysisJob.Status.PENDING)
    return ExtractionJobFactory.create(
        owner=UserFactory.create(is_active=True), group=GroupFactory.create(), **job_kwargs
    )


def _cancel_right_after_the_worker_loads_the_job(monkeypatch):
    """The user's cancel lands between the worker reading the job and its first write."""
    real_get = ExtractionJob.objects.get

    def get_then_cancel(*args, **kwargs):
        job = real_get(*args, **kwargs)
        cancel_job(real_get(pk=job.pk))
        return job

    monkeypatch.setattr(ExtractionJob.objects, "get", get_then_cancel)


@pytest.mark.django_db
def test_normal_preparation_ends_pending_with_every_task_enqueued_once(monkeypatch, settings):
    job = _prepared_job(monkeypatch, settings, doc_count=5)

    with patch.object(ExtractionTask, "delay", autospec=True) as mock_delay:
        process_extraction_job(int(job.pk))

    job.refresh_from_db()
    assert job.status == AnalysisJob.Status.PENDING
    assert job.queued_job_id is None
    assert job.tasks.count() == 3
    enqueued = [call.args[0].pk for call in mock_delay.call_args_list]
    assert sorted(enqueued) == sorted(job.tasks.values_list("pk", flat=True))


@pytest.mark.django_db
def test_cancel_during_retrieval_is_not_overwritten_by_the_pending_flip(monkeypatch, settings):
    """Regression test for #358: retrieving a large cohort takes long enough for the user
    to cancel the PREPARING job. The end of the preparation must not put the job back to
    PENDING and run it, and the tasks it created must end like the ones cancel_job saw."""

    def retrieve_while_the_user_cancels(doc_ids):
        yield from doc_ids[:3]
        cancel_job(ExtractionJob.objects.get())
        yield from doc_ids[3:]

    job = _prepared_job(
        monkeypatch, settings, doc_count=8, retrieve=retrieve_while_the_user_cancels
    )

    with patch.object(ExtractionTask, "delay", autospec=True) as mock_delay:
        process_extraction_job(int(job.pk))

    job.refresh_from_db()
    assert job.status == AnalysisJob.Status.CANCELED
    assert job.queued_job_id is None
    mock_delay.assert_not_called()
    assert set(job.tasks.values_list("status", flat=True)) == {AnalysisTask.Status.CANCELED}
    # The whole cohort is prepared, so resuming the job later covers all of it.
    assert job.tasks.count() == 4


@pytest.mark.django_db
def test_cancel_before_preparation_starts_is_not_overwritten(monkeypatch, settings):
    retrieved = []

    def retrieve(doc_ids):
        retrieved.append(True)
        return doc_ids

    job = _prepared_job(monkeypatch, settings, doc_count=2, retrieve=retrieve)
    _cancel_right_after_the_worker_loads_the_job(monkeypatch)

    with patch.object(ExtractionTask, "delay", autospec=True) as mock_delay:
        process_extraction_job(int(job.pk))

    job.refresh_from_db()
    assert job.status == AnalysisJob.Status.CANCELED
    assert not retrieved
    assert not job.tasks.exists()
    mock_delay.assert_not_called()


@pytest.mark.django_db
def test_cancel_of_a_crashed_preparation_keeps_its_canceled_tasks(monkeypatch, settings):
    """A re-run after a crash drops the leftover tasks to rebuild them. It must not do
    that to a job that was canceled meanwhile: nothing would rebuild them."""
    job = _prepared_job(monkeypatch, settings, doc_count=2, status=AnalysisJob.Status.PREPARING)
    leftover = ExtractionTaskFactory.create(job=job, status=AnalysisTask.Status.PENDING)
    _cancel_right_after_the_worker_loads_the_job(monkeypatch)

    with patch.object(ExtractionTask, "delay", autospec=True) as mock_delay:
        process_extraction_job(int(job.pk))

    job.refresh_from_db()
    leftover.refresh_from_db()
    assert job.status == AnalysisJob.Status.CANCELED
    assert leftover.status == AnalysisTask.Status.CANCELED
    mock_delay.assert_not_called()


@pytest.mark.django_db
def test_cancel_while_resuming_is_not_overwritten(monkeypatch, settings):
    job = _prepared_job(monkeypatch, settings, doc_count=0)
    task = ExtractionTaskFactory.create(job=job, status=AnalysisTask.Status.PENDING)
    _cancel_right_after_the_worker_loads_the_job(monkeypatch)

    with patch.object(ExtractionTask, "delay", autospec=True) as mock_delay:
        process_extraction_job(int(job.pk))

    job.refresh_from_db()
    task.refresh_from_db()
    assert job.status == AnalysisJob.Status.CANCELED
    assert job.queued_job_id is None
    assert task.status == AnalysisTask.Status.CANCELED
    mock_delay.assert_not_called()


@pytest.mark.django_db
def test_resuming_a_job_that_is_already_running_enqueues_its_unqueued_tasks(monkeypatch, settings):
    job = _prepared_job(monkeypatch, settings, doc_count=0)
    ExtractionTaskFactory.create(job=job, status=AnalysisTask.Status.PENDING)
    real_get = ExtractionJob.objects.get

    def get_then_a_task_starts(*args, **kwargs):
        loaded = real_get(*args, **kwargs)
        ExtractionJob.objects.filter(pk=loaded.pk).update(status=AnalysisJob.Status.IN_PROGRESS)
        return loaded

    monkeypatch.setattr(ExtractionJob.objects, "get", get_then_a_task_starts)

    with patch.object(ExtractionTask, "delay", autospec=True) as mock_delay:
        process_extraction_job(int(job.pk))

    job.refresh_from_db()
    assert job.status == AnalysisJob.Status.IN_PROGRESS
    mock_delay.assert_called_once()


@pytest.mark.django_db
def test_queueing_a_job_does_not_write_its_status(settings):
    """delay() runs after the queue row is committed, so a worker can already be
    preparing the job when delay() stores the row's id."""
    settings.PROCRASTINATE_READONLY_MODELS = False
    job = ExtractionJobFactory.create(owner=UserFactory.create(), status=AnalysisJob.Status.PENDING)
    queue_row = ProcrastinateJob.objects.create(
        queue_name="default",
        task_name="radis.extractions.tasks.process_extraction_job",
        priority=0,
        args={},
        status="todo",
        attempts=0,
        abort_requested=False,
    )

    def defer_then_the_worker_starts(**_kwargs):
        ExtractionJob.objects.filter(pk=job.pk).update(status=AnalysisJob.Status.PREPARING)
        return queue_row.pk

    with patch("radis.extractions.models.app.configure_task") as configure_task:
        configure_task.return_value.defer.side_effect = defer_then_the_worker_starts
        job.delay()

    job.refresh_from_db()
    assert job.status == AnalysisJob.Status.PREPARING
    assert job.queued_job_id == queue_row.pk
