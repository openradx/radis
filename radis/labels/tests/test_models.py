import pytest
from django.db import IntegrityError, connection, transaction

from radis.labels.factories import (
    GateAnswerFactory,
    LabelFactory,
    LabelGroupFactory,
    LabelResultFactory,
)
from radis.labels.models import (
    GateAnswer,
    Label,
    LabelingScanCheckpoint,
    LabelResult,
)
from radis.reports.factories import ReportFactory


@pytest.mark.django_db
def test_group_str_is_plain_name():
    group = LabelGroupFactory.create(name="Chest")
    assert str(group) == "Chest"


@pytest.mark.django_db
def test_label_str_is_plain_name():
    label = LabelFactory.create(name="Metastasis")
    assert str(label) == "Metastasis"


@pytest.mark.django_db
def test_group_delete_cascades_to_labels_and_gate_answers():
    group = LabelGroupFactory.create()
    label = LabelFactory.create(group=group)
    GateAnswerFactory.create(label_group=group)

    group.delete()

    assert not Label.objects.filter(pk=label.pk).exists()
    assert GateAnswer.objects.count() == 0


@pytest.mark.django_db
def test_label_delete_cascades_to_results():
    label = LabelFactory.create()
    result = LabelResultFactory.create(label=label)

    label.delete()

    assert not LabelResult.objects.filter(pk=result.pk).exists()


@pytest.mark.django_db
def test_label_name_is_unique():
    LabelFactory.create(name="pneumonia")
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            LabelFactory.create(name="pneumonia")


@pytest.mark.django_db
def test_group_name_is_unique():
    LabelGroupFactory.create(name="Chest")
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            LabelGroupFactory.create(name="Chest")


@pytest.mark.django_db
def test_result_unique_per_report_label_and_upsert():
    report = ReportFactory.create()
    label = LabelFactory.create()
    LabelResult.objects.create(report=report, label=label, value=LabelResult.Value.PRESENT)

    obj, created = LabelResult.objects.update_or_create(
        report=report, label=label, defaults={"value": LabelResult.Value.ABSENT}
    )
    assert created is False
    assert obj.value == LabelResult.Value.ABSENT
    assert LabelResult.objects.filter(report=report, label=label).count() == 1


@pytest.mark.django_db
def test_gate_answer_unique_per_report_group_and_upsert():
    report = ReportFactory.create()
    group = LabelGroupFactory.create()
    GateAnswer.objects.create(report=report, label_group=group, value=GateAnswer.Value.YES)

    obj, created = GateAnswer.objects.update_or_create(
        report=report, label_group=group, defaults={"value": GateAnswer.Value.NO}
    )
    assert created is False
    assert obj.value == GateAnswer.Value.NO
    assert GateAnswer.objects.filter(report=report, label_group=group).count() == 1


@pytest.mark.django_db
def test_scan_checkpoint_is_singleton():
    first = LabelingScanCheckpoint()
    first.save()
    second = LabelingScanCheckpoint()
    second.save()  # save() forces pk=1, so this updates row 1 rather than inserting a second

    assert LabelingScanCheckpoint.objects.count() == 1


@pytest.mark.django_db
def test_label_result_is_stale_after_report_update():
    result = LabelResultFactory.create()
    assert not result.is_stale

    result.report.body = "changed"
    result.report.save()
    result.refresh_from_db()

    assert result.is_stale


@pytest.mark.django_db
def test_raw_queue_row_delete_nulls_labeling_task_fk(settings):
    settings.PROCRASTINATE_READONLY_MODELS = False
    from django.db import connection
    from procrastinate.contrib.django.models import ProcrastinateJob

    from radis.labels.factories import LabelingJobFactory, LabelingTaskFactory

    row = ProcrastinateJob.objects.create(
        queue_name="llm",
        task_name="radis.labels.tasks.process_labeling_task",
        priority=0,
        args={},
        status="todo",
        attempts=0,
        abort_requested=False,
    )
    job_row = ProcrastinateJob.objects.create(
        queue_name="default",
        task_name="radis.labels.tasks.process_labeling_job",
        priority=0,
        args={},
        status="todo",
        attempts=0,
        abort_requested=False,
    )
    job = LabelingJobFactory.create(queued_job=job_row)
    task = LabelingTaskFactory.create(job=job, queued_job=row)

    # Procrastinate deletes rows via raw SQL, bypassing Django's SET_NULL.
    with connection.cursor() as cursor:
        cursor.execute("DELETE FROM procrastinate_jobs WHERE id IN (%s, %s)", [row.pk, job_row.pk])

    task.refresh_from_db()
    job.refresh_from_db()
    assert task.queued_job_id is None
    assert job.queued_job_id is None  # the job-level FK is covered by the same migration


@pytest.mark.django_db
def test_gate_answer_is_stale_after_report_update():
    answer = GateAnswerFactory.create()
    assert not answer.is_stale

    answer.report.body = "changed"
    answer.report.save()
    answer.refresh_from_db()

    assert answer.is_stale


@pytest.mark.django_db
def test_gate_answer_is_stale_after_gate_question_change_but_not_after_noop_save():
    answer = GateAnswerFactory.create()

    answer.label_group.save()
    answer.refresh_from_db()
    assert not answer.is_stale

    answer.label_group.gate_question = "changed?"
    answer.label_group.save()
    answer.refresh_from_db()
    assert answer.is_stale


@pytest.mark.django_db
def test_results_without_a_decision_model_keep_the_new_columns_empty():
    result = LabelResultFactory.create()
    gate = GateAnswerFactory.create()
    result.refresh_from_db()
    gate.refresh_from_db()
    assert (result.p_present, result.p_unmentioned, result.decision_model) == (None, None, "")
    assert (gate.p_yes, gate.decision_model) == (None, "")


@pytest.mark.django_db
def test_probabilities_are_stored_in_four_bytes():
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_name = 'labels_labelresult' AND starts_with(column_name, 'p_')"
        )
        assert cursor.fetchall() == [("real",)] * 5


@pytest.mark.django_db
@pytest.mark.parametrize("tiny", [1e-50, 1e-300])
def test_a_probability_too_small_for_the_column_is_stored_as_zero(tiny):
    result = LabelResultFactory.create(p_present=tiny, p_likely=1e-30)
    gate = GateAnswerFactory.create(p_yes=tiny)
    result.refresh_from_db()
    gate.refresh_from_db()
    assert (result.p_present, gate.p_yes) == (0.0, 0.0)
    assert result.p_likely == pytest.approx(1e-30, abs=0)
