"""Enqueue `embed_reports_task` for every `ReportSearchIndex` whose embedding
is still NULL.

Operators run this for three scenarios:

1. **Backfill.** Reports loaded before the deferred-embedding wiring shipped.
2. **Dim or model change.** Clear the stored vectors with
   `ReportSearchIndex.objects.update(embedding=None)`, for a new dim also
   migrate the column (see the `pgsearch.E001` check), then run this command
   to re-embed against the new model.
3. **Outage recovery.** Tasks that exhausted Procrastinate retries during an
   extended embedding-service outage — re-run after the service recovers.

The command itself does no HTTP work; it defers Procrastinate tasks onto the
`embeddings` queue. The embeddings worker drains them at its configured
`--concurrency`, so operators cannot accidentally hammer the embedding service.

Chunking goes through the shared `enqueue_embed_reports` helper, so the
subjob size matches what the write-path handler and the admin action use
(default `settings.EMBEDDINGS_SUBJOB_SIZE`).

Properties:

- **Idempotent.** The filter is `embedding IS NULL`; re-runs are no-ops on
  rows the worker has already drained.
- **Resumable.** No checkpoint state. Killed mid-enqueue → re-run picks up
  the still-NULL rows.
- **Rate-limited.** Worker concurrency caps load on the embedding service
  regardless of how many tasks this command enqueues.
- **Single-active.** Only one backfill run can be active at a time; a
  wedged (abandoned) run with no live subjobs is auto-superseded.
"""

import logging

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from radis.pgsearch.models import ReportSearchIndex
from radis.pgsearch.tasks import ActiveBackfillError, create_backfill_run, enqueue_embed_reports

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = (
        "Enqueue embed_reports_task subjobs for every ReportSearchIndex "
        "with embedding=NULL. The embeddings worker drains the queue at "
        "its configured concurrency."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--subjob-size",
            type=int,
            default=settings.EMBEDDINGS_SUBJOB_SIZE,
            help=(
                f"Reports per Procrastinate subjob (default "
                f"{settings.EMBEDDINGS_SUBJOB_SIZE}). The worker further "
                f"chunks each subjob into HTTP calls of "
                f"EMBEDDINGS_BATCH_SIZE={settings.EMBEDDINGS_BATCH_SIZE}."
            ),
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help="Stop after enqueuing N reports (default: enqueue all).",
        )

    def handle(self, *args, **opts) -> None:
        if settings.EMBEDDINGS_MODEL is None:
            raise CommandError(
                "EMBEDDINGS_MODEL is not configured; cannot backfill embeddings. "
                "Configure the embedding model first, or leave it unset to run "
                "FTS-only (reports are still fully searchable via full-text search)."
            )
        subjob_size = opts["subjob_size"]
        logger.info(
            "embed_pending: command invoked; subjob_size=%d limit=%s",
            subjob_size,
            opts["limit"],
        )

        ids = list(
            ReportSearchIndex.objects.filter(embedding__isnull=True)
            .order_by("report_id")
            .values_list("report_id", flat=True)
        )
        if opts["limit"] is not None:
            ids = ids[: opts["limit"]]
        if not ids:
            self.stdout.write("Nothing to embed.")
            return

        try:
            run = create_backfill_run(len(ids), triggered_by="embed_pending")
        except ActiveBackfillError as exc:
            raise CommandError(str(exc)) from exc

        self.stdout.write(f"Enqueuing {len(ids)} report(s) in subjobs of {subjob_size}...")
        subjob_count = enqueue_embed_reports(
            ids,
            subjob_size=subjob_size,
            priority=settings.EMBEDDINGS_BACKFILL_PRIORITY,
            run_id=run.pk,
        )
        self.stdout.write(
            self.style.SUCCESS(f"Done. Deferred {subjob_count} subjob(s) for run {run.pk}.")
        )
        logger.info(
            "embed_pending: done; reports=%d subjobs=%d",
            len(ids),
            subjob_count,
        )
