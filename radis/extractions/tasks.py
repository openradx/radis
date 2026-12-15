import logging
from dataclasses import replace
from itertools import batched

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from procrastinate.contrib.django import app

from radis.reports.models import Report
from radis.search.site import FullTextSearch, SearchFilters
from radis.search.utils.query_parser import QueryParser

from . import site
from .models import ExtractionInstance, ExtractionJob, ExtractionTask
from .processors import ExtractionTaskProcessor

logger = logging.getLogger(__name__)


@app.task(queue="llm")
def process_extraction_task(task_id: int) -> None:
    task = ExtractionTask.objects.get(id=task_id)
    processor = ExtractionTaskProcessor(task)
    processor.start()

    # The Procrastinate job is finished (success or failure). Clearing queued_job_id makes it
    # possible to re-queue the task later if the user resets/retries it.
    task = ExtractionTask.objects.get(id=task_id)
    task.queued_job_id = None
    task.save()


def _fail_preparation(job: ExtractionJob, message: str) -> None:
    # The preparation run itself is over; its own queue row must not count as queued.
    job.queued_job_id = None
    job.save(update_fields=["queued_job_id"])
    job.fail_before_tasks(message)


def _stand_down_if_canceled(job: ExtractionJob) -> None:
    """End a preparation run whose job left the status the run expected.

    The run only holds the job as it was when the run started, so it must not write
    that status back. If the user canceled the job, the tasks created after
    cancel_job() made its sweep are canceled like the ones it saw: a PENDING task
    of a CANCELED job would wait forever, and resuming the job picks them up again.
    """
    canceled = ExtractionJob.objects.filter(
        pk=job.pk,
        status__in=[ExtractionJob.Status.CANCELING, ExtractionJob.Status.CANCELED],
    ).update(queued_job_id=None)
    if canceled:
        job.tasks.filter(status=ExtractionTask.Status.PENDING).update(
            status=ExtractionTask.Status.CANCELED
        )
        logger.info("Job %s was canceled while it was prepared; no task is enqueued.", job)
    else:
        logger.warning("Job %s changed while it was prepared; no task is enqueued.", job)


@app.task
def process_extraction_job(job_id: int) -> None:
    job = ExtractionJob.objects.get(id=job_id)

    logger.info("Start preparing job %s", job)

    # PENDING: a new job, or one re-run while its tasks already exist (resumed below).
    # PREPARING: run again after a worker crashed while preparing it. Anything else
    # has nothing to prepare.
    if job.status not in (ExtractionJob.Status.PENDING, ExtractionJob.Status.PREPARING):
        logger.warning(
            "process_extraction_job called for job %s in status %s, ignoring.",
            job.pk,
            job.get_status_display(),
        )
        return

    # Tasks may be created while the job is PREPARING, but they must not run yet — a worker
    # picking one up early would fail, because the job is not PENDING/IN_PROGRESS. The
    # transaction at the end guarantees this: queue rows appear only once the job is PENDING.

    # If a PENDING job already has tasks, this is a resume/retry path. We keep the job's
    # status and just (re-)enqueue any pending tasks that are currently not queued.
    resuming = job.status == ExtractionJob.Status.PENDING and job.tasks.exists()

    if not resuming:
        # The user can cancel at any moment, so every status write is conditional on the
        # status this run read: a save() of this instance would undo the cancel.
        claimed = ExtractionJob.objects.filter(pk=job.pk, status=job.status).update(
            status=ExtractionJob.Status.PREPARING
        )
        if not claimed:
            _stand_down_if_canceled(job)
            return
        job.status = ExtractionJob.Status.PREPARING

        # A crash during preparation can leave a partial set of tasks behind. They were
        # never enqueued (that only happens once the job is PENDING), so drop them and
        # prepare again.
        job.tasks.all().delete()

        # This is a newly created job or a job that has been restarted.
        if site.extraction_retrieval_provider is None:
            logger.error("Extraction retrieval provider is not configured for job %s", job)
            raise ImproperlyConfigured("Extraction retrieval provider is not configured.")
        retrieval_provider = site.extraction_retrieval_provider

        logger.debug("Collecting tasks for job %s", job)

        query_node, fixes = QueryParser().parse(job.query)

        if query_node is None:
            raise ValueError(f"Not a valid query (evaluated as empty): {job.query}")

        if len(fixes) > 0:
            logger.info(f"The following fixes were applied to the query:\n{'\n - '.join(fixes)}")

        # The form refused a cohort above the maximum when the job was created, but
        # the archive and the maximum can change while a job waits for verification.
        # Counting stops one past the maximum, which is all the check needs.
        max_reports = settings.EXTRACTION_MAXIMUM_REPORTS_COUNT
        search = FullTextSearch(
            query=query_node,
            offset=0,
            limit=max_reports + 1,
            filters=SearchFilters(
                group=job.group.pk,
                language=job.language.code if job.language else "",
                modalities=list(job.modalities.values_list("code", flat=True)),
                study_date_from=job.study_date_from,
                study_date_till=job.study_date_till,
                study_description=job.study_description,
                patient_sex=job.patient_sex,
                patient_age_from=job.age_from,
                patient_age_till=job.age_till,
            ),
        )

        if retrieval_provider.count(search) > max_reports:
            _fail_preparation(
                job,
                f"The search now matches more than {max_reports} reports, which is more than "
                "an extraction job may cover. Please refine the search query and create a "
                "new job.",
            )
            logger.info("Job %s failed: its search exceeds the maximum report count", job)
            return

        search = replace(search, limit=None)
        logger.debug("Searching reports for task with search: %s", search)

        for document_ids in batched(
            retrieval_provider.retrieve(search), settings.EXTRACTION_TASK_BATCH_SIZE
        ):
            logger.debug("Creating an extraction task for document IDs: %s", document_ids)
            task = ExtractionTask.objects.create(job=job, status=ExtractionTask.Status.PENDING)

            for document_id in document_ids:
                report = Report.objects.get(document_id=document_id)
                ExtractionInstance.objects.create(task=task, report_id=report.pk)

        # The form refused an empty search, but the matches can have been deleted
        # meanwhile. A PENDING job without tasks would never finish: only a task
        # ending moves a job on.
        if not job.tasks.exists():
            _fail_preparation(
                job,
                "The search no longer matches any reports, so there is nothing to extract. "
                "Please broaden the search query and create a new job.",
            )
            logger.info("Job %s failed: its search matches no reports", job)
            return

    # Flip to PENDING and enqueue in one transaction: if the worker dies mid-loop, nothing is
    # committed — the job is still PREPARING (or PENDING with no new rows) and the re-run
    # rebuilds or resumes. A half-enqueued PENDING job would strand its remaining tasks.
    with transaction.atomic():
        # Clearing queued_job_id: the preparation run itself is over; its own queue row
        # must not count as queued.
        if resuming:
            # A task enqueued by an earlier run may have started the job meanwhile.
            ready = ExtractionJob.objects.filter(
                pk=job.pk,
                status__in=[ExtractionJob.Status.PENDING, ExtractionJob.Status.IN_PROGRESS],
            ).update(queued_job_id=None)
        else:
            ready = ExtractionJob.objects.filter(
                pk=job.pk, status=ExtractionJob.Status.PREPARING
            ).update(status=ExtractionJob.Status.PENDING, queued_job_id=None)
        if not ready:
            _stand_down_if_canceled(job)
            return
        if not resuming:
            # The tasks below reach this instance through task.job.
            job.status = ExtractionJob.Status.PENDING

        for task in job.tasks.filter(status=ExtractionTask.Status.PENDING):
            if not task.is_queued:
                task.delay()
