import logging
from datetime import UTC, datetime

from django.conf import settings
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone
from procrastinate.contrib.django import app

from radis.core.models import AnalysisJob, AnalysisTask
from radis.reports.models import Report

from .models import Label, LabelingJob, LabelingScanCheckpoint, LabelingTask
from .scope import _needs_work_queryset

logger = logging.getLogger(__name__)


def _scope_queryset(job: LabelingJob) -> QuerySet:
    if job.scan_from is not None:  # SCAN job: recent window
        return Report.objects.filter(updated_at__gte=job.scan_from).order_by("pk")
    return _needs_work_queryset().order_by("pk")


def _flush_task(job: LabelingJob, report_ids: list[int]) -> None:
    task = LabelingTask.objects.create(job=job, status=AnalysisTask.Status.PENDING)
    task.reports.add(*report_ids)


def _create_labeling_tasks_streaming(job: LabelingJob) -> None:
    batch: list[int] = []
    for report_id in (
        _scope_queryset(job)
        .values_list("pk", flat=True)
        .iterator(chunk_size=settings.LABELING_TASK_BATCH_SIZE)
    ):
        batch.append(report_id)
        if len(batch) >= settings.LABELING_TASK_BATCH_SIZE:
            _flush_task(job, batch)
            batch = []
    if batch:
        _flush_task(job, batch)


@app.task
def process_labeling_job(job_id: int) -> None:
    job = LabelingJob.objects.get(id=job_id)

    # Valid entry states are PENDING (fresh defer) and PREPARING (retry after a crash mid-prep).
    # Bail on any other state so a spurious re-fire on an already-running or finished job cannot
    # wipe its in-flight tasks via the delete-at-top below.
    if job.status not in (AnalysisJob.Status.PENDING, AnalysisJob.Status.PREPARING):
        logger.warning(
            "process_labeling_job called for job %s in status %s; ignoring.", job.pk, job.status
        )
        return

    logger.info("Preparing labeling job %s (trigger=%s).", job.pk, job.trigger)
    # Conditional like the writes below: an admin cancel can land right after the read
    # above, and a save() of this instance would put the job back to PREPARING.
    started_at = job.started_at or timezone.now()  # preserve the start time across retries
    claimed = LabelingJob.objects.filter(pk=job.pk, status=job.status).update(
        status=AnalysisJob.Status.PREPARING, started_at=started_at
    )
    if not claimed:
        logger.warning(
            "Labeling job %s left %s before preparation started; ignoring.", job.pk, job.status
        )
        return
    job.status = AnalysisJob.Status.PREPARING
    job.started_at = started_at
    job.tasks.all().delete()  # wipe partial rows from any prior crashed attempt (idempotent)

    _create_labeling_tasks_streaming(job)

    # Empty scope (e.g. a MANUAL backfill when every result is already fresh) produces zero tasks.
    # Finish the job immediately instead of leaving it stuck in PENDING — PENDING is an ACTIVE
    # status, so a stuck job would block the singleton index and prevent all future jobs.
    if not job.tasks.exists():
        # Conditional like the PENDING write below — don't overwrite a concurrent cancel.
        LabelingJob.objects.filter(pk=job.pk, status=AnalysisJob.Status.PREPARING).update(
            status=AnalysisJob.Status.SUCCESS,
            message="No reports needed labeling.",
            queued_job_id=None,
            ended_at=timezone.now(),
        )
        logger.info("Labeling job %s had nothing to do; marked SUCCESS.", job.pk)
        return

    # Flip to PENDING and enqueue in one transaction: if the worker dies mid-loop, nothing is
    # committed — the job is still PREPARING and the re-run rebuilds. A half-enqueued PENDING
    # job would strand its remaining tasks.
    with transaction.atomic():
        # Conditional write: a concurrent admin cancel may have moved the job out of PREPARING —
        # an unconditional save() here would resurrect a CANCELED job to PENDING and wedge the
        # singleton index (its tasks are all CANCELED, so nothing would ever finish it).
        updated = LabelingJob.objects.filter(pk=job.pk, status=AnalysisJob.Status.PREPARING).update(
            status=AnalysisJob.Status.PENDING, queued_job_id=None
        )
        if not updated:
            # Cancel won the race; sweep any tasks created after cancel_job's own sweep.
            job.tasks.filter(status=AnalysisTask.Status.PENDING).update(
                status=AnalysisTask.Status.CANCELED
            )
            logger.warning(
                "Labeling job %s left PREPARING during preparation; not enqueuing tasks.", job.pk
            )
            return

        # Only now (PENDING) may tasks be enqueued.
        for task in job.tasks.filter(status=AnalysisTask.Status.PENDING):
            if not task.is_queued:
                task.delay()


@app.task(queue="llm")
def process_labeling_task(task_id: int) -> None:
    from .processors import LabelingTaskProcessor

    task = LabelingTask.objects.get(id=task_id)
    LabelingTaskProcessor(task).start()

    task = LabelingTask.objects.get(id=task_id)
    task.queued_job_id = None
    task.save()


@app.periodic(cron=settings.LABELING_SCAN_CRON)
@app.task()
def incremental_label_scan(timestamp: int) -> None:
    # Procrastinate passes the scheduled tick time; use it so the scan window tracks the cron.
    now = datetime.fromtimestamp(timestamp, tz=UTC)
    checkpoint, _ = LabelingScanCheckpoint.objects.get_or_create(pk=1)

    active_job = LabelingJob.objects.filter(status__in=LabelingJob.ACTIVE_STATUSES).first()
    if active_job is not None:
        # WARNING on purpose: a wedged active job blocks every future scan tick, so consecutive
        # occurrences of this line are the only signal that labeling has silently stopped.
        logger.warning(
            "Active LabelingJob %s (status=%s, age=%s) found, skipping scan tick "
            "(checkpoint unchanged).",
            active_job.pk,
            active_job.get_status_display(),
            now - active_job.created_at,
        )
        return

    if checkpoint.last_scanned_at is None:
        checkpoint.last_scanned_at = now  # first run: existing reports belong to a manual backfill
        checkpoint.save()
        return

    if not Label.objects.filter(active=True).exists():
        # No active labels: leave the checkpoint frozen so a later (re)activation still covers
        # everything ingested meanwhile.
        return

    if Report.objects.filter(updated_at__gte=checkpoint.last_scanned_at).exists():
        # Atomic so the job row and its Procrastinate queue row commit together — a crash in
        # between would otherwise strand an active-but-never-queued job that wedges the singleton.
        with transaction.atomic():
            job = LabelingJob.objects.create(
                trigger=LabelingJob.Trigger.SCAN,
                scan_from=checkpoint.last_scanned_at,
                status=AnalysisJob.Status.PENDING,
            )
            job.delay()
        logger.info("Created scan LabelingJob %s (scan_from=%s).", job.pk, job.scan_from)

    checkpoint.last_scanned_at = now
    checkpoint.save()
