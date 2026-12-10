"""Tests for the ReportSearchIndex search projection.

The projection mirrors the Report fields that search filters on, so the FTS
candidate query can stay single-table. group_ids is access-control data, so
its correctness has its own tests here.
"""

import importlib
import threading

import pytest
from adit_radis_shared.accounts.factories import GroupFactory
from django.db import OperationalError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from radis.pgsearch.models import ReportSearchIndex
from radis.pgsearch.providers import _build_filter_query
from radis.pgsearch.utils.indexing import bulk_upsert_report_search_indexes
from radis.pgsearch.utils.projection import sync_projection
from radis.reports.factories import LanguageFactory, ModalityFactory, ReportFactory
from radis.reports.models import Language, Modality, Report
from radis.search.site import SearchFilters

pytestmark = pytest.mark.django_db

BACKFILL_MIGRATION = "radis.pgsearch.migrations.0004_search_projection_backfill"
WITHDRAWN_TRIGGER_MIGRATION = "radis.pgsearch.migrations.0007_search_projection_withdrawn_trigger"


class _MinimalSchemaEditor:
    """What the migration's backfill() uses of a real schema editor."""

    def __init__(self, connection):
        self.connection = connection


def test_new_index_row_defaults_to_empty_arrays():
    # modalities=[] is explicit: ReportFactory attaches a random non-empty set
    # by default, and the modality_codes trigger added in this module would
    # otherwise correctly mirror it, defeating the point of this test.
    report = ReportFactory.create(language=LanguageFactory.create(code="en"), modalities=[])
    index = ReportSearchIndex.objects.get(report=report)

    assert index.group_ids == []
    assert index.modality_codes == []


def test_new_index_row_defaults_to_not_withdrawn():
    report = ReportFactory.create(language=LanguageFactory.create(code="en"))
    index = ReportSearchIndex.objects.get(report=report)

    assert index.withdrawn is False


def test_adding_a_group_updates_the_projection():
    report = ReportFactory.create(language=LanguageFactory.create(code="en"))
    group = GroupFactory.create()

    report.groups.add(group)

    index = ReportSearchIndex.objects.get(report=report)
    assert index.group_ids == [group.pk]


def test_removing_a_group_updates_the_projection():
    """The leak direction: a report removed from a group must stop being visible."""
    report = ReportFactory.create(language=LanguageFactory.create(code="en"))
    group = GroupFactory.create()
    report.groups.add(group)

    report.groups.remove(group)

    index = ReportSearchIndex.objects.get(report=report)
    assert index.group_ids == []


def test_adding_a_modality_updates_the_projection():
    report = ReportFactory.create(language=LanguageFactory.create(code="en"), modalities=[])
    modality = ModalityFactory.create(code="CT")

    report.modalities.add(modality)

    index = ReportSearchIndex.objects.get(report=report)
    assert index.modality_codes == ["CT"]


def test_removing_a_modality_updates_the_projection():
    report = ReportFactory.create(language=LanguageFactory.create(code="en"), modalities=[])
    modality = ModalityFactory.create(code="CT")
    report.modalities.add(modality)

    report.modalities.remove(modality)

    index = ReportSearchIndex.objects.get(report=report)
    assert index.modality_codes == []


def test_raw_sql_membership_write_updates_the_projection():
    """The whole reason for triggers over m2m_changed: writers that bypass the ORM."""
    report = ReportFactory.create(language=LanguageFactory.create(code="en"))
    group = GroupFactory.create()

    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO reports_report_groups (report_id, group_id) VALUES (%s, %s)",
            [report.pk, group.pk],
        )

    index = ReportSearchIndex.objects.get(report=report)
    assert index.group_ids == [group.pk]


def test_bulk_membership_insert_updates_every_affected_row():
    """Statement-level triggers fail classically by processing only one transition row.

    This is the shape reports/api/viewsets.py:229 uses for bulk upsert.
    """
    language = LanguageFactory.create(code="en")
    reports = [ReportFactory.create(language=language) for _ in range(5)]
    group = GroupFactory.create()

    through = Report.groups.through
    through.objects.bulk_create(
        [through(report_id=report.pk, group_id=group.pk) for report in reports]
    )

    for report in reports:
        index = ReportSearchIndex.objects.get(report=report)
        assert index.group_ids == [group.pk], f"report {report.pk} was not updated"


def test_bulk_membership_delete_updates_every_affected_row():
    """The removal direction, in the shape reports/api/viewsets.py:217 uses.

    That endpoint clears a whole batch's memberships with a single
    ``filter(report_id__in=...).delete()``, so the DELETE trigger's OLD
    transition table carries many rows at once -- and a statement-level trigger
    that only processes one of them leaves every other report readable by a
    group it was just removed from. Each report keeps a second group so the
    assertion pins a recomputed aggregate rather than a blanket reset.
    """
    language = LanguageFactory.create(code="en")
    reports = [ReportFactory.create(language=language) for _ in range(5)]
    removed_group = GroupFactory.create(name="removed")
    kept_group = GroupFactory.create(name="kept")

    through = Report.groups.through
    through.objects.bulk_create(
        [
            through(report_id=report.pk, group_id=group.pk)
            for report in reports
            for group in (removed_group, kept_group)
        ]
    )
    for report in reports:
        assert ReportSearchIndex.objects.get(report=report).group_ids == sorted(
            [removed_group.pk, kept_group.pk]
        ), "setup: both groups should be mirrored"

    through.objects.filter(
        report_id__in=[report.pk for report in reports], group_id=removed_group.pk
    ).delete()

    for report in reports:
        index = ReportSearchIndex.objects.get(report=report)
        assert index.group_ids == [kept_group.pk], f"report {report.pk} was not updated"


def test_deleting_a_report_does_not_error():
    """Deleting a Report cascades to both the membership rows and the index row,
    firing the membership trigger against a row that may already be gone. The
    spec calls that harmless in either cascade order; this pins it."""
    report = ReportFactory.create(language=LanguageFactory.create(code="en"))
    report.groups.add(GroupFactory.create())
    report_pk = report.pk

    report.delete()

    assert not ReportSearchIndex.objects.filter(report_id=report_pk).exists()


def test_updating_a_report_updates_the_mirrored_scalars():
    report = ReportFactory.create(language=LanguageFactory.create(code="en"))

    report.patient_id = "CHANGED-123"
    report.save()

    index = ReportSearchIndex.objects.get(report=report)
    assert index.patient_id == "CHANGED-123"


def test_patient_age_is_mirrored():
    """patient_age is a stored generated column. A BEFORE trigger would read NULL
    here; this test is what pins the triggers to AFTER."""
    report = ReportFactory.create(language=LanguageFactory.create(code="en"))

    report.patient_id = "TOUCH"
    report.save()

    index = ReportSearchIndex.objects.get(report=report)
    report.refresh_from_db()
    assert index.patient_age == report.patient_age
    assert index.patient_age is not None


def test_withdrawing_a_report_updates_the_projection():
    report = ReportFactory.create(language=LanguageFactory.create(code="en"))

    Report.objects.filter(pk=report.pk).update(withdrawn_at=timezone.now())

    index = ReportSearchIndex.objects.get(report=report)
    assert index.withdrawn is True


def test_restoring_a_report_updates_the_projection():
    report = ReportFactory.create(language=LanguageFactory.create(code="en"))
    Report.objects.filter(pk=report.pk).update(withdrawn_at=timezone.now())

    Report.objects.filter(pk=report.pk).update(withdrawn_at=None)

    index = ReportSearchIndex.objects.get(report=report)
    assert index.withdrawn is False


def test_withdrawing_several_reports_in_one_statement_updates_every_row():
    """The admin action withdraws a whole selection with one UPDATE, which the
    statement-level trigger sees as one transition table."""
    language = LanguageFactory.create(code="en")
    selected = [ReportFactory.create(language=language) for _ in range(4)]
    untouched = ReportFactory.create(language=language)
    selected_ids = [report.pk for report in selected]

    Report.objects.filter(pk__in=selected_ids).update(withdrawn_at=timezone.now())
    withdrawn = ReportSearchIndex.objects.filter(report_id__in=selected_ids, withdrawn=True)
    assert withdrawn.count() == 4
    assert ReportSearchIndex.objects.get(report=untouched).withdrawn is False

    Report.objects.filter(pk__in=selected_ids).update(withdrawn_at=None)
    assert not ReportSearchIndex.objects.filter(withdrawn=True).exists()


def test_withdrawn_trigger_migration_reverses_to_the_previous_function():
    """Runs the migration's reverse SQL, then its forward SQL, inside the test
    transaction: without the withdrawn column in the function the flag stops
    following the report, with it the flag follows again."""
    operation = importlib.import_module(WITHDRAWN_TRIGGER_MIGRATION).Migration.operations[0]
    report = ReportFactory.create(language=LanguageFactory.create(code="en"))

    with connection.cursor() as cursor:
        cursor.execute(operation.reverse_sql)
    Report.objects.filter(pk=report.pk).update(withdrawn_at=timezone.now())
    assert ReportSearchIndex.objects.get(report=report).withdrawn is False

    with connection.cursor() as cursor:
        cursor.execute(operation.sql)
    Report.objects.filter(pk=report.pk).update(withdrawal_reason="touched")
    assert ReportSearchIndex.objects.get(report=report).withdrawn is True


def test_withdrawn_trigger_migration_runs_after_the_withdrawal_fields():
    """The function body reads reports_report.withdrawn_at, which reports 0014 adds."""
    from django.db.migrations.loader import MigrationLoader

    plan = MigrationLoader(connection).graph.forwards_plan(
        ("pgsearch", "0007_search_projection_withdrawn_trigger")
    )

    assert ("reports", "0014_report_withdrawal_fields") in plan
    assert ("pgsearch", "0006_reportsearchindex_withdrawn") in plan


def test_creation_populates_the_mirrored_scalars():
    """Build + explicit save() is a single INSERT with no follow-up UPDATE.

    ReportFactory.create() would not pin this: its post_generation hooks
    (modalities, the metadata RelatedFactoryList) make factory_boy issue an
    implicit extra save() afterwards, which fires the AFTER UPDATE trigger
    from migration 0003 and would populate these scalars regardless of
    whether the signal's own sync_projection() call exists. build() skips
    those hooks, so the only thing that can fill the scalars here is the
    signal's sync_projection() call on creation.
    """
    report = ReportFactory.build(language=LanguageFactory.create(code="de"))
    report.save()

    index = ReportSearchIndex.objects.get(report=report)
    assert index.language_code == "de"
    assert index.patient_id == report.patient_id


def test_bulk_upsert_populates_the_projection():
    language = LanguageFactory.create(code="en")
    report = ReportFactory.create(language=language, modalities=["CT"])
    group = GroupFactory.create()
    report.groups.add(group)
    ReportSearchIndex.objects.filter(report=report).delete()

    bulk_upsert_report_search_indexes([report.pk])

    index = ReportSearchIndex.objects.get(report=report)
    assert index.language_code == "en"
    assert index.group_ids == [group.pk]
    assert index.modality_codes == ["CT"]
    assert index.withdrawn is False


def test_bulk_upsert_hides_a_new_row_until_its_projection_is_filled(monkeypatch):
    """A report can be withdrawn before its first indexing. Its new row must not
    become searchable when the group trigger fills group_ids before
    sync_projection has set the withdrawn flag."""
    report = ReportFactory.create(language=LanguageFactory.create(code="en"))
    group = GroupFactory.create()
    report.groups.add(group)
    ReportSearchIndex.objects.filter(report=report).delete()
    Report.objects.filter(pk=report.pk).update(withdrawn_at=timezone.now())
    searchable = ReportSearchIndex.objects.filter(
        _build_filter_query(SearchFilters(group=group.pk)), report=report
    )
    searchable_before_sync: list[bool] = []

    def change_groups_then_sync(report_ids):
        report.groups.add(GroupFactory.create())
        searchable_before_sync.append(searchable.exists())
        sync_projection(report_ids)

    monkeypatch.setattr("radis.pgsearch.utils.indexing.sync_projection", change_groups_then_sync)
    bulk_upsert_report_search_indexes([report.pk])

    assert searchable_before_sync == [False]
    assert not searchable.exists()


def test_backfill_fills_rows_that_predate_the_projection():
    """Simulates a row written before the projection existed."""
    language = LanguageFactory.create(code="en")
    report = ReportFactory.create(language=language, modalities=["MR"])
    group = GroupFactory.create()
    report.groups.add(group)

    ReportSearchIndex.objects.filter(report=report).update(
        group_ids=[], modality_codes=[], language_code=None, patient_id=None
    )

    sync_projection([report.pk])

    index = ReportSearchIndex.objects.get(report=report)
    assert index.group_ids == [group.pk]
    assert index.modality_codes == ["MR"]
    assert index.language_code == "en"
    assert index.patient_id == report.patient_id


def test_sync_projection_fills_withdrawn():
    """sync_projection must repair a corrupted withdrawn mirror, like it
    repairs every other projection column."""
    report = ReportFactory.create(language=LanguageFactory.create(code="en"))
    Report.objects.filter(pk=report.pk).update(withdrawn_at=timezone.now())
    ReportSearchIndex.objects.filter(report=report).update(withdrawn=False)

    sync_projection([report.pk])

    assert ReportSearchIndex.objects.get(report=report).withdrawn is True


def test_migration_backfill_executes_the_chunked_update(monkeypatch):
    """Verify the migration's own SQL fills the projection, across several chunks.

    This exercises the literal SQL and the loop in
    0004_search_projection_backfill.py, not sync_projection(). CHUNK_SIZE is
    50,000 in production, so a handful of reports would run the loop body
    exactly once and an off-by-one in the ``low``/``high`` arithmetic -- the
    kind that silently skips whole id ranges -- would not show. Patching it to
    1 puts each report in its own chunk.

    The reports are given explicit ids 1..3 because the loop always starts at
    id 0: with the sequence wherever the rest of the suite left it, a chunk
    size of 1 would otherwise run one empty iteration per id below the first
    report.
    """
    assert not Report.objects.exists(), "this test needs the reports table to itself"

    language = LanguageFactory.create(code="en")
    group = GroupFactory.create()
    reports = [
        ReportFactory.create(id=report_id, language=language, modalities=["CT"])
        for report_id in (1, 2, 3)
    ]
    for report in reports:
        report.groups.add(group)

    ReportSearchIndex.objects.update(
        group_ids=[],
        modality_codes=[],
        language_code=None,
        patient_sex=None,
        patient_age=None,
        patient_id=None,
        study_datetime=None,
        study_description=None,
        report_created_at=None,
        report_updated_at=None,
    )

    migration_module = importlib.import_module(BACKFILL_MIGRATION)
    monkeypatch.setattr(migration_module, "CHUNK_SIZE", 1)

    with CaptureQueriesContext(connection) as captured:
        migration_module.backfill(None, _MinimalSchemaEditor(connection))

    statements = [query["sql"] for query in captured.captured_queries]
    chunk_updates = [sql for sql in statements if sql.lstrip().startswith("UPDATE")]
    assert len(chunk_updates) == 3, statements

    for report in reports:
        index = ReportSearchIndex.objects.get(report=report)
        assert index.group_ids == [group.pk], f"report {report.pk} was not backfilled"
        assert index.modality_codes == ["CT"]
        assert index.language_code == "en"
        assert index.patient_id == report.patient_id


def test_migration_backfill_locks_each_chunk_inside_its_own_transaction(monkeypatch):
    """Each chunk locks its rows in a separate statement before updating them.

    Same lost-update hazard as sync_projection() below: an ``UPDATE ... FROM``
    fed by a LATERAL aggregate can re-apply a stale aggregate to a row a
    concurrent trigger committed mid-statement. Belt-and-braces here (the
    documented deploy runs with the web tier stopped), but the structure is
    cheap to pin, and the migration must keep one transaction *per chunk*
    rather than one for the whole run.
    """
    assert not Report.objects.exists(), "this test needs the reports table to itself"

    language = LanguageFactory.create(code="en")
    for report_id in (1, 2):
        ReportFactory.create(id=report_id, language=language, modalities=[])

    migration_module = importlib.import_module(BACKFILL_MIGRATION)
    monkeypatch.setattr(migration_module, "CHUNK_SIZE", 1)

    with CaptureQueriesContext(connection) as captured:
        migration_module.backfill(None, _MinimalSchemaEditor(connection))

    statements = [query["sql"].strip() for query in captured.captured_queries]
    # The test itself runs inside a transaction, so each chunk's atomic block
    # shows up as a savepoint pair rather than as BEGIN/COMMIT.
    chunks = [
        statements[index : index + 4]
        for index, sql in enumerate(statements)
        if sql.startswith("SAVEPOINT")
    ]
    assert len(chunks) == 2, statements
    for chunk in chunks:
        assert "FOR UPDATE" in chunk[1], chunk
        assert "pgsearch_reportsearchindex" in chunk[1], chunk
        assert chunk[2].startswith("UPDATE pgsearch_reportsearchindex"), chunk
        assert chunk[3].startswith("RELEASE SAVEPOINT"), chunk


def test_sync_projection_locks_the_rows_it_updates_in_one_transaction():
    """The structural half of the lost-update fix.

    Under READ COMMITTED a lone ``UPDATE ... FROM`` whose SET values come from
    a LATERAL aggregate can write a stale aggregate onto a row a concurrent
    trigger updated after the statement's snapshot was taken (EvalPlanQual
    re-check). On group_ids that reverts a group removal, so the fix takes the
    row locks in their own statement first and runs both statements in one
    transaction.

    What this pins is exactly that structure: two statements, the lock first,
    inside a single atomic block. It does not reproduce the race -- see
    test_sync_projection_blocks_a_concurrent_trigger_write for the behavioural
    half. The test runs inside pytest-django's transaction, so the atomic block
    shows up as SAVEPOINT/RELEASE SAVEPOINT; in production (autocommit) the
    same block is a real BEGIN/COMMIT.
    """
    report = ReportFactory.create(language=LanguageFactory.create(code="en"))

    with CaptureQueriesContext(connection) as captured:
        sync_projection([report.pk])

    statements = [query["sql"].strip() for query in captured.captured_queries]
    assert statements[0].startswith("SAVEPOINT"), statements
    assert statements[-1].startswith("RELEASE SAVEPOINT"), statements

    body = statements[1:-1]
    assert len(body) == 2, body
    assert "FOR UPDATE" in body[0] and "pgsearch_reportsearchindex" in body[0], body
    assert body[1].startswith("UPDATE pgsearch_reportsearchindex"), body


@pytest.mark.django_db(transaction=True)
def test_sync_projection_blocks_a_concurrent_trigger_write():
    """The behavioural half: the locks really do hold off the racing writer.

    A second connection removes the report's group -- the exact write whose
    trigger the stale-aggregate race would overwrite -- while sync_projection's
    transaction is still open. With a lock_timeout set it must fail rather than
    slip through, and it must succeed once the lock is released.

    This proves the locks are taken and held for the whole transaction. It
    still does not prove the absence of the race itself: that would need the
    trigger to commit at a specific instant inside the UPDATE's execution,
    which PostgreSQL gives no hook to arrange.
    """
    report = ReportFactory.create(language=LanguageFactory.create(code="en"), modalities=[])
    group = GroupFactory.create()
    report.groups.add(group)

    outcome: dict[str, str] = {}

    def remove_the_group():
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '1s'")
                report.groups.remove(group)
            outcome["result"] = "committed"
        except OperationalError:
            outcome["result"] = "blocked"
        except Exception as exc:  # pragma: no cover - surfaces an unexpected failure
            outcome["result"] = f"error: {exc!r}"
        finally:
            connection.close()

    with transaction.atomic():
        sync_projection([report.pk])
        worker = threading.Thread(target=remove_the_group)
        worker.start()
        worker.join(timeout=30)

    assert not worker.is_alive(), "the concurrent writer never finished"
    assert outcome["result"] == "blocked", outcome

    report.groups.remove(group)
    assert ReportSearchIndex.objects.get(report=report).group_ids == []


def test_projection_indexes_exist():
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT indexname FROM pg_indexes WHERE tablename = 'pgsearch_reportsearchindex'"
        )
        names = {row[0] for row in cursor.fetchall()}

    assert "pgsearch_group_ids_gin" in names
    assert "pgsearch_report_updated_at_idx" in names


def test_language_code_rename_updates_the_projection():
    language = LanguageFactory.create(code="en")
    report = ReportFactory.create(language=language)

    Language.objects.filter(pk=language.pk).update(code="en-gb")

    index = ReportSearchIndex.objects.get(report=report)
    assert index.language_code == "en-gb"


def test_modality_code_rename_updates_the_projection():
    report = ReportFactory.create(language=LanguageFactory.create(code="en"), modalities=[])
    modality = ModalityFactory.create(code="CT")
    report.modalities.add(modality)

    Modality.objects.filter(pk=modality.pk).update(code="CTA")

    index = ReportSearchIndex.objects.get(report=report)
    assert index.modality_codes == ["CTA"]


def test_hnsw_index_survives_the_backfill_migrations():
    """0004 drops the embedding index and 0005 rebuilds it; the test database
    runs both, so the index existing here proves the whole round trip."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_indexes WHERE indexname = 'pgsearch_embedding_hnsw'")
        assert cursor.fetchone() is not None
