import pytest
from django.db import IntegrityError, transaction

from radis.labels.factories import LabelingJobFactory
from radis.labels.models import LabelingJob


@pytest.mark.django_db
def test_only_one_active_labeling_job_allowed():
    LabelingJobFactory.create(status=LabelingJob.Status.PENDING)
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            LabelingJobFactory.create(status=LabelingJob.Status.IN_PROGRESS)


@pytest.mark.django_db
def test_finished_jobs_do_not_count_as_active():
    LabelingJobFactory.create(status=LabelingJob.Status.SUCCESS)
    LabelingJobFactory.create(status=LabelingJob.Status.FAILURE)
    LabelingJobFactory.create(status=LabelingJob.Status.PENDING)
    assert LabelingJob.objects.filter(status=LabelingJob.Status.PENDING).count() == 1


@pytest.mark.django_db
def test_scan_job_owner_may_be_null():
    job = LabelingJob.objects.create(
        trigger=LabelingJob.Trigger.SCAN, status=LabelingJob.Status.PENDING, owner=None
    )
    assert job.owner is None


@pytest.mark.django_db
def test_finished_mail_is_a_noop_for_labeling_jobs():
    # Labeling jobs never send completion mail; neither an owner-less scan job nor an owned
    # manual job with send_finished_mail=True may crash (the base implementation would raise
    # ValueError on the None finished_mail_template).
    from adit_radis_shared.accounts.factories import UserFactory

    scan_job = LabelingJob.objects.create(
        trigger=LabelingJob.Trigger.SCAN,
        status=LabelingJob.Status.SUCCESS,
        owner=None,
        send_finished_mail=True,
    )
    scan_job._send_job_finished_mail()  # no-op, no AttributeError

    owned_job = LabelingJob.objects.create(
        trigger=LabelingJob.Trigger.MANUAL,
        status=LabelingJob.Status.SUCCESS,
        owner=UserFactory.create(),
        send_finished_mail=True,
    )
    owned_job._send_job_finished_mail()  # no-op, no crash even with an owner present


@pytest.mark.django_db
def test_manual_job_creates_tasks_for_needs_work_reports(monkeypatch):
    from radis.labels import tasks
    from radis.labels.factories import LabelFactory, LabelGroupFactory
    from radis.labels.models import LabelingTask
    from radis.reports.factories import ReportFactory

    group = LabelGroupFactory.create()
    LabelFactory.create(group=group)
    ReportFactory.create()
    ReportFactory.create()
    job = LabelingJobFactory.create(
        trigger=LabelingJob.Trigger.MANUAL, status=LabelingJob.Status.PENDING
    )

    monkeypatch.setattr(LabelingTask, "delay", lambda self: None)
    tasks.process_labeling_job(job.pk)

    job.refresh_from_db()
    assert job.tasks.exists()
    report_ids = set()
    for task in job.tasks.all():
        report_ids.update(task.reports.values_list("pk", flat=True))
    assert len(report_ids) == 2


@pytest.mark.django_db
def test_scan_job_only_includes_reports_after_scan_from(monkeypatch):
    from datetime import timedelta

    from django.utils import timezone

    from radis.labels import tasks
    from radis.labels.factories import LabelFactory, LabelGroupFactory
    from radis.labels.models import LabelingTask
    from radis.reports.factories import ReportFactory
    from radis.reports.models import Report

    LabelFactory.create(group=LabelGroupFactory.create())
    old = ReportFactory.create()
    Report.objects.filter(pk=old.pk).update(
        created_at=timezone.now() - timedelta(days=10),
        updated_at=timezone.now() - timedelta(days=10),
    )
    cutoff = timezone.now() - timedelta(days=1)
    new = ReportFactory.create()

    job = LabelingJobFactory.create(
        trigger=LabelingJob.Trigger.SCAN, scan_from=cutoff, status=LabelingJob.Status.PENDING
    )
    monkeypatch.setattr(LabelingTask, "delay", lambda self: None)
    tasks.process_labeling_job(job.pk)

    job.refresh_from_db()
    included = set()
    for task in job.tasks.all():
        included.update(task.reports.values_list("pk", flat=True))
    assert new.pk in included
    assert old.pk not in included


@pytest.mark.django_db
def test_scan_job_includes_old_report_updated_after_scan_from(monkeypatch):
    from datetime import timedelta

    from django.utils import timezone

    from radis.labels import tasks
    from radis.labels.factories import LabelFactory, LabelGroupFactory
    from radis.labels.models import LabelingTask
    from radis.reports.factories import ReportFactory
    from radis.reports.models import Report

    LabelFactory.create(group=LabelGroupFactory.create())
    report = ReportFactory.create()
    # Created long before the cutoff, but updated after it (update() bypasses auto_now).
    Report.objects.filter(pk=report.pk).update(created_at=timezone.now() - timedelta(days=10))
    cutoff = timezone.now() - timedelta(days=1)

    job = LabelingJobFactory.create(
        trigger=LabelingJob.Trigger.SCAN, scan_from=cutoff, status=LabelingJob.Status.PENDING
    )
    monkeypatch.setattr(LabelingTask, "delay", lambda self: None)
    tasks.process_labeling_job(job.pk)

    included = set()
    for task in job.tasks.all():
        included.update(task.reports.values_list("pk", flat=True))
    assert report.pk in included


@pytest.mark.django_db
def test_process_job_is_idempotent_on_retry(monkeypatch):
    from radis.labels import tasks
    from radis.labels.factories import LabelFactory, LabelGroupFactory
    from radis.labels.models import LabelingTask
    from radis.reports.factories import ReportFactory

    LabelFactory.create(group=LabelGroupFactory.create())
    ReportFactory.create()
    job = LabelingJobFactory.create(
        trigger=LabelingJob.Trigger.MANUAL, status=LabelingJob.Status.PENDING
    )
    monkeypatch.setattr(LabelingTask, "delay", lambda self: None)

    tasks.process_labeling_job(job.pk)
    first_count = job.tasks.count()
    tasks.process_labeling_job(job.pk)  # simulate Procrastinate retry
    assert job.tasks.count() == first_count


@pytest.mark.django_db
def test_process_job_bails_on_in_progress_job_without_wiping_tasks(monkeypatch):
    # A spurious re-fire on an already-running job must NOT delete its in-flight tasks.
    from radis.core.models import AnalysisTask
    from radis.labels import tasks
    from radis.labels.factories import LabelingTaskFactory

    job = LabelingJobFactory.create(status=LabelingJob.Status.IN_PROGRESS)
    LabelingTaskFactory.create(job=job, status=AnalysisTask.Status.IN_PROGRESS)

    tasks.process_labeling_job(job.pk)

    assert job.tasks.count() == 1  # the in-flight task survived


@pytest.mark.django_db
def test_empty_scope_manual_job_finishes_instead_of_blocking_singleton(monkeypatch):
    # A MANUAL backfill with nothing to do (no reports at all) must reach a terminal status,
    # not get stuck in PENDING (which would block the singleton index forever).
    from radis.labels import tasks
    from radis.labels.factories import LabelFactory, LabelGroupFactory
    from radis.labels.models import LabelingTask

    LabelFactory.create(group=LabelGroupFactory.create())  # active label, but no reports
    job = LabelingJobFactory.create(
        trigger=LabelingJob.Trigger.MANUAL, status=LabelingJob.Status.PENDING
    )
    monkeypatch.setattr(LabelingTask, "delay", lambda self: None)

    tasks.process_labeling_job(job.pk)

    job.refresh_from_db()
    assert job.tasks.count() == 0
    assert job.status == LabelingJob.Status.SUCCESS
    assert job.status not in LabelingJob.ACTIVE_STATUSES  # singleton is freed
    # A fresh job can now be created (the index does not block it).
    LabelingJobFactory.create(status=LabelingJob.Status.PENDING)


@pytest.mark.django_db
def test_cancel_during_preparation_is_not_overwritten_by_pending_write(monkeypatch):
    # An admin cancel landing mid-PREPARING must win: the late PENDING write must not
    # resurrect the job (all-canceled tasks would wedge the singleton index forever).
    from radis.core.models import AnalysisTask
    from radis.core.utils.model_utils import cancel_job
    from radis.labels import tasks
    from radis.labels.factories import LabelFactory, LabelGroupFactory
    from radis.labels.models import LabelingTask
    from radis.reports.factories import ReportFactory

    LabelFactory.create(group=LabelGroupFactory.create())
    ReportFactory.create()
    job = LabelingJobFactory.create(
        trigger=LabelingJob.Trigger.MANUAL, status=LabelingJob.Status.PENDING
    )
    monkeypatch.setattr(LabelingTask, "delay", lambda self: None)

    stream = tasks._create_labeling_tasks_streaming

    def stream_then_cancel(j):
        stream(j)
        cancel_job(LabelingJob.objects.get(pk=j.pk))  # concurrent admin cancel mid-prep

    monkeypatch.setattr(tasks, "_create_labeling_tasks_streaming", stream_then_cancel)
    tasks.process_labeling_job(job.pk)

    job.refresh_from_db()
    assert job.status == LabelingJob.Status.CANCELED
    assert not job.tasks.filter(status=AnalysisTask.Status.PENDING).exists()


@pytest.mark.django_db
def test_cancel_during_preparation_is_not_overwritten_by_empty_scope_success(monkeypatch):
    # Same race on the empty-scope shortcut: cancel must not be overwritten by SUCCESS.
    from radis.core.utils.model_utils import cancel_job
    from radis.labels import tasks
    from radis.labels.factories import LabelFactory, LabelGroupFactory

    LabelFactory.create(group=LabelGroupFactory.create())  # active label, but no reports
    job = LabelingJobFactory.create(
        trigger=LabelingJob.Trigger.MANUAL, status=LabelingJob.Status.PENDING
    )

    stream = tasks._create_labeling_tasks_streaming

    def stream_then_cancel(j):
        stream(j)
        cancel_job(LabelingJob.objects.get(pk=j.pk))  # concurrent admin cancel mid-prep

    monkeypatch.setattr(tasks, "_create_labeling_tasks_streaming", stream_then_cancel)
    tasks.process_labeling_job(job.pk)

    job.refresh_from_db()
    assert job.status == LabelingJob.Status.CANCELED


@pytest.mark.django_db
def test_sweep_unblocks_canceling_labeling_job():
    # End-to-end: worker killed mid-task, then the job is canceled and gets stuck in
    # CANCELING. The sweep alone must bring it to CANCELED.
    from radis.core.models import AnalysisTask
    from radis.core.utils.recovery import sweep_stale_analysis_state
    from radis.labels.factories import LabelingTaskFactory

    job = LabelingJobFactory.create(status=LabelingJob.Status.CANCELING)
    LabelingTaskFactory.create(job=job, status=AnalysisTask.Status.IN_PROGRESS, queued_job=None)

    sweep_stale_analysis_state()

    job.refresh_from_db()
    assert job.status == LabelingJob.Status.CANCELED
    # The singleton index is free again: a new labeling job can be created.
    LabelingJobFactory.create(status=LabelingJob.Status.PENDING)


@pytest.mark.django_db(transaction=True)
def test_crash_while_enqueueing_rolls_back_the_pending_flip(monkeypatch, settings):
    """The PENDING flip and the task enqueues commit together. If the worker dies mid-loop
    the job is still PREPARING and the re-run rebuilds, instead of a half-enqueued job
    whose remaining tasks nothing would ever enqueue."""
    from procrastinate.contrib.django.models import ProcrastinateJob

    from radis.labels import tasks
    from radis.labels.factories import LabelFactory, LabelGroupFactory
    from radis.labels.models import LabelingTask
    from radis.reports.factories import ReportFactory

    settings.PROCRASTINATE_READONLY_MODELS = False
    settings.LABELING_TASK_BATCH_SIZE = 1
    group = LabelGroupFactory.create()
    LabelFactory.create(group=group)
    ReportFactory.create()
    ReportFactory.create()  # 2 reports with batch size 1 -> 2 tasks
    job = LabelingJobFactory.create(
        trigger=LabelingJob.Trigger.MANUAL, status=LabelingJob.Status.PENDING
    )

    real_delay = LabelingTask.delay
    calls = {"n": 0}

    def dies_on_second_enqueue(self):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("worker killed mid-enqueue")
        real_delay(self)

    monkeypatch.setattr(LabelingTask, "delay", dies_on_second_enqueue, raising=True)

    with pytest.raises(RuntimeError):
        tasks.process_labeling_job(job.pk)

    job.refresh_from_db()
    assert job.status == LabelingJob.Status.PREPARING  # the flip rolled back
    assert not job.tasks.filter(queued_job__isnull=False).exists()  # so did the first enqueue
    task_pks = list(job.tasks.values_list("pk", flat=True))
    assert not ProcrastinateJob.objects.filter(
        task_name="radis.labels.tasks.process_labeling_task", args__task_id__in=task_pks
    ).exists()


@pytest.mark.django_db
def test_cancel_before_preparation_starts_is_not_overwritten(monkeypatch):
    # An admin cancel landing between the worker reading the job and its first write must
    # win: the PREPARING write must not resurrect the job, nor its canceled tasks be dropped.
    from radis.core.models import AnalysisTask
    from radis.core.utils.model_utils import cancel_job
    from radis.labels import tasks
    from radis.labels.factories import LabelFactory, LabelGroupFactory, LabelingTaskFactory
    from radis.labels.models import LabelingTask
    from radis.reports.factories import ReportFactory

    LabelFactory.create(group=LabelGroupFactory.create())
    ReportFactory.create()
    job = LabelingJobFactory.create(
        trigger=LabelingJob.Trigger.MANUAL, status=LabelingJob.Status.PREPARING
    )
    leftover = LabelingTaskFactory.create(job=job, status=AnalysisTask.Status.PENDING)
    real_get = LabelingJob.objects.get

    def get_then_cancel(*args, **kwargs):
        loaded = real_get(*args, **kwargs)
        cancel_job(real_get(pk=loaded.pk))
        return loaded

    monkeypatch.setattr(LabelingJob.objects, "get", get_then_cancel)
    enqueued = []
    monkeypatch.setattr(LabelingTask, "delay", lambda self: enqueued.append(self.pk))

    tasks.process_labeling_job(job.pk)

    job.refresh_from_db()
    leftover.refresh_from_db()
    assert job.status == LabelingJob.Status.CANCELED
    assert leftover.status == AnalysisTask.Status.CANCELED
    assert job.tasks.count() == 1
    assert not enqueued


@pytest.mark.django_db
def test_queueing_a_job_does_not_write_its_status(settings):
    # delay() runs after the queue row is committed, so a worker can already be preparing
    # the job when delay() stores the row's id. Writing PENDING back would make the end of
    # the preparation take the job for canceled and wedge the singleton index.
    from unittest.mock import patch

    from procrastinate.contrib.django.models import ProcrastinateJob

    settings.PROCRASTINATE_READONLY_MODELS = False
    job = LabelingJobFactory.create(status=LabelingJob.Status.PENDING)
    queue_row = ProcrastinateJob.objects.create(
        queue_name="default",
        task_name="radis.labels.tasks.process_labeling_job",
        priority=0,
        args={},
        status="todo",
        attempts=0,
        abort_requested=False,
    )

    def defer_then_the_worker_starts(**_kwargs):
        LabelingJob.objects.filter(pk=job.pk).update(status=LabelingJob.Status.PREPARING)
        return queue_row.pk

    with patch("radis.labels.models.app.configure_task") as configure_task:
        configure_task.return_value.defer.side_effect = defer_then_the_worker_starts
        job.delay()

    job.refresh_from_db()
    assert job.status == LabelingJob.Status.PREPARING
    assert job.queued_job_id == queue_row.pk
