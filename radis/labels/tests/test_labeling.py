import pytest
from django.test import override_settings

from radis.core.utils.decision_client import DecisionModelError
from radis.labels.factories import (
    GateAnswerFactory,
    LabelFactory,
    LabelGroupFactory,
    LabelResultFactory,
)
from radis.labels.labeling import label_report
from radis.labels.models import GateAnswer, LabelResult
from radis.labels.tests.helpers import FakeDecisionClient
from radis.labels.utils.questions import DecisionAnswerError, gate_key, label_key
from radis.reports.factories import ReportFactory


@pytest.mark.django_db
def test_skips_when_report_body_empty():
    report = ReportFactory.create(body="   ")
    LabelFactory.create()
    client = FakeDecisionClient()
    label_report(report.pk, client)

    assert client.gate_calls == []
    assert client.label_calls == []
    assert LabelResult.objects.count() == 0


@pytest.mark.django_db
def test_skips_when_no_active_labels():
    report = ReportFactory.create(body="lungs clear")
    LabelFactory.create(active=False)
    client = FakeDecisionClient()
    label_report(report.pk, client)

    assert client.gate_calls == []
    assert GateAnswer.objects.count() == 0


@pytest.mark.django_db
def test_gate_no_skips_group_entirely():
    report = ReportFactory.create(body="abdomen study")
    group = LabelGroupFactory.create()
    label = LabelFactory.create(group=group)
    client = FakeDecisionClient(gates={group.pk: 0.1})
    label_report(report.pk, client)

    assert len(client.gate_calls) == 1
    assert client.label_calls == []  # no label call for a NO-gated group
    assert GateAnswer.objects.get(report=report, label_group=group).value == "NO"
    assert not LabelResult.objects.filter(report=report, label=label).exists()


@pytest.mark.django_db
def test_gate_yes_runs_labels_and_stores_all_buckets():
    report = ReportFactory.create(body="lungs clear, no effusion")
    group = LabelGroupFactory.create()
    l_present = LabelFactory.create(group=group)
    l_absent = LabelFactory.create(group=group)
    l_unmentioned = LabelFactory.create(group=group)
    client = FakeDecisionClient(
        gates={group.pk: 0.9},
        buckets={
            l_present.pk: "PRESENT",
            l_absent.pk: "ABSENT",
            l_unmentioned.pk: "UNMENTIONED",
        },
    )
    label_report(report.pk, client)

    assert LabelResult.objects.get(report=report, label=l_present).value == "PRESENT"
    assert LabelResult.objects.get(report=report, label=l_absent).value == "ABSENT"
    assert LabelResult.objects.get(report=report, label=l_unmentioned).value == "UNMENTIONED"


@pytest.mark.django_db
@override_settings(LABELING_GATE_BATCH_SIZE=10)
def test_gate_batching_two_calls_for_twenty_groups():
    report = ReportFactory.create(body="study text")
    groups = [LabelGroupFactory.create() for _ in range(20)]
    for g in groups:
        LabelFactory.create(group=g)
    client = FakeDecisionClient(gates={g.pk: 0.1 for g in groups})
    label_report(report.pk, client)

    assert len(client.gate_calls) == 2
    assert [len(c) for c in client.gate_calls] == [10, 10]


@pytest.mark.django_db
def test_groups_sharing_a_gate_question_each_store_their_own_answer():
    report = ReportFactory.create(body="abdomen study")
    question = "Does this report describe imaging of the abdomen or pelvis?"
    first, second = (LabelGroupFactory.create(gate_question=question) for _ in range(2))
    for group in (first, second):
        LabelFactory.create(group=group)
    client = FakeDecisionClient(gates={first.pk: 0.1, second.pk: 0.2})
    label_report(report.pk, client)

    [asked] = client.gate_calls
    assert set(asked) == {gate_key(first), gate_key(second)}
    assert GateAnswer.objects.get(label_group=first).p_yes == pytest.approx(0.1)
    assert GateAnswer.objects.get(label_group=second).p_yes == pytest.approx(0.2)


@pytest.mark.django_db
def test_fresh_gate_and_fresh_results_make_zero_requests():
    report = ReportFactory.create(body="lungs clear")
    group = LabelGroupFactory.create()
    label = LabelFactory.create(group=group)
    GateAnswerFactory.create(report=report, label_group=group, value="YES")
    LabelResult.objects.create(report=report, label=label, value=LabelResult.Value.PRESENT)

    client = FakeDecisionClient()
    label_report(report.pk, client)

    assert client.gate_calls == []
    assert client.label_calls == []


@pytest.mark.django_db
def test_fresh_gate_yes_with_one_stale_label_runs_only_that_label():
    report = ReportFactory.create(body="lungs clear")
    group = LabelGroupFactory.create()
    fresh_label = LabelFactory.create(group=group, description="definition of the fresh one")
    stale_label = LabelFactory.create(group=group)
    GateAnswerFactory.create(report=report, label_group=group, value="YES")
    LabelResult.objects.create(report=report, label=fresh_label, value=LabelResult.Value.PRESENT)
    LabelResult.objects.create(report=report, label=stale_label, value=LabelResult.Value.PRESENT)
    stale_label.description = "definition of the edited one"
    stale_label.save()

    client = FakeDecisionClient(buckets={stale_label.pk: "ABSENT"})
    label_report(report.pk, client)

    assert client.gate_calls == []
    assert client.label_calls == [[label_key(stale_label)]]
    assert LabelResult.objects.get(report=report, label=stale_label).value == "ABSENT"


@pytest.mark.django_db
def test_gate_flip_yes_to_no_deletes_results_atomically():
    report = ReportFactory.create(body="lungs clear")
    group = LabelGroupFactory.create()
    label = LabelFactory.create(group=group)
    GateAnswerFactory.create(report=report, label_group=group, value="YES")
    LabelResult.objects.create(report=report, label=label, value=LabelResult.Value.PRESENT)
    group.gate_question = "changed?"
    group.save()

    client = FakeDecisionClient(gates={group.pk: 0.1})
    label_report(report.pk, client)

    assert GateAnswer.objects.get(report=report, label_group=group).value == "NO"
    assert not LabelResult.objects.filter(report=report, label__group=group).exists()


@pytest.mark.django_db
def test_gate_flip_deletion_is_scoped_to_flipping_group_and_report():
    """A YES->NO flip deletes only (this report, this group)'s results — other groups on the
    same report and the same group on other reports keep theirs."""
    report = ReportFactory.create(body="lungs clear")
    other_report = ReportFactory.create(body="abdomen study")
    group = LabelGroupFactory.create()
    label = LabelFactory.create(group=group)
    other_group = LabelGroupFactory.create()
    other_label = LabelFactory.create(group=other_group)

    GateAnswerFactory.create(report=report, label_group=group, value="YES")
    LabelResult.objects.create(report=report, label=label, value=LabelResult.Value.PRESENT)
    GateAnswerFactory.create(report=report, label_group=other_group, value="YES")
    LabelResult.objects.create(report=report, label=other_label, value=LabelResult.Value.PRESENT)
    GateAnswerFactory.create(report=other_report, label_group=group, value="YES")
    LabelResult.objects.create(report=other_report, label=label, value=LabelResult.Value.PRESENT)

    group.gate_question = "changed?"  # only this group's gate goes stale
    group.save()

    client = FakeDecisionClient(gates={group.pk: 0.1})
    label_report(report.pk, client)

    assert client.gate_calls == [[gate_key(group)]]
    assert client.label_calls == []
    assert not LabelResult.objects.filter(report=report, label=label).exists()
    assert LabelResult.objects.filter(report=report, label=other_label).exists()
    assert LabelResult.objects.filter(report=other_report, label=label).exists()


@pytest.mark.django_db
def test_stale_gate_new_yes_old_no_runs_all_labels():
    report = ReportFactory.create(body="lungs clear")
    group = LabelGroupFactory.create()
    label = LabelFactory.create(group=group)
    GateAnswerFactory.create(report=report, label_group=group, value="NO")
    group.gate_question = "changed?"
    group.save()

    client = FakeDecisionClient(
        gates={group.pk: 0.9},
        buckets={label.pk: "PRESENT"},
    )
    label_report(report.pk, client)

    assert len(client.gate_calls) == 1
    assert client.label_calls == [[label_key(label)]]
    assert LabelResult.objects.get(report=report, label=label).value == "PRESENT"


@pytest.mark.django_db
def test_stale_gate_yes_yes_with_fresh_results_makes_no_label_calls():
    """Gate re-evaluated (text changed, still YES) but results fresh: 1 gate call, 0 label."""
    report = ReportFactory.create(body="lungs clear")
    group = LabelGroupFactory.create()
    label = LabelFactory.create(group=group)
    GateAnswerFactory.create(report=report, label_group=group, value="YES")
    LabelResult.objects.create(report=report, label=label, value=LabelResult.Value.PRESENT)
    group.gate_question = "changed?"  # makes the gate stale -> re-evaluated
    group.save()

    client = FakeDecisionClient(gates={group.pk: 0.9})
    label_report(report.pk, client)

    assert len(client.gate_calls) == 1
    assert client.label_calls == []  # results already fresh -> no label request
    assert LabelResult.objects.get(report=report, label=label).value == "PRESENT"


@pytest.mark.django_db
def test_report_update_reruns_gate_and_labels():
    report = ReportFactory.create(body="original body")
    group = LabelGroupFactory.create()
    label = LabelFactory.create(group=group)
    GateAnswerFactory.create(report=report, label_group=group, value=GateAnswer.Value.YES)
    LabelResultFactory.create(report=report, label=label, value=LabelResult.Value.ABSENT)

    # Editing the report bumps report.updated_at past both generated_at values.
    report.body = "changed body"
    report.save()

    client = FakeDecisionClient(
        gates={group.pk: 0.9},
        buckets={label.pk: "PRESENT"},
    )
    label_report(report.pk, client)

    assert len(client.gate_calls) == 1
    assert len(client.label_calls) == 1
    assert LabelResult.objects.get(report=report, label=label).value == "PRESENT"


@pytest.mark.django_db
def test_report_update_reruns_gate_even_when_previous_answer_was_no():
    report = ReportFactory.create(body="original body")
    group = LabelGroupFactory.create()
    LabelFactory.create(group=group)
    GateAnswerFactory.create(report=report, label_group=group, value=GateAnswer.Value.NO)

    report.body = "changed body"
    report.save()

    client = FakeDecisionClient(gates={group.pk: 0.1})
    label_report(report.pk, client)

    assert len(client.gate_calls) == 1  # gate re-asked despite an existing NO answer
    assert client.label_calls == []


@pytest.mark.django_db
def test_noop_saves_of_group_and_label_trigger_no_requests():
    report = ReportFactory.create(body="lungs clear")
    group = LabelGroupFactory.create()
    label = LabelFactory.create(group=group)
    GateAnswerFactory.create(report=report, label_group=group, value="YES")
    LabelResultFactory.create(report=report, label=label, value=LabelResult.Value.PRESENT)
    group.save()
    label.active = False
    label.save()
    label.active = True
    label.save()

    client = FakeDecisionClient()
    label_report(report.pk, client)

    assert client.gate_calls == []
    assert client.label_calls == []


@pytest.mark.django_db
@pytest.mark.parametrize(("p_yes", "value"), [(0.5, "YES"), (0.49, "NO")])
def test_gate_threshold_and_stored_probability(p_yes, value):
    report = ReportFactory.create(body="lungs clear")
    label = LabelFactory.create()
    client = FakeDecisionClient({label.group_id: p_yes}, {label.pk: "ABSENT"})
    label_report(report.pk, client)

    gate = GateAnswer.objects.get(report=report)
    assert (gate.value, gate.decision_model) == (value, "test-model")
    assert gate.p_yes == pytest.approx(p_yes)


@pytest.mark.django_db
def test_result_stores_bucket_probabilities_and_model_together():
    report = ReportFactory.create(body="lungs clear")
    label = LabelFactory.create()
    label_report(report.pk, FakeDecisionClient({label.group_id: 0.9}, {label.pk: "LIKELY"}))

    result = LabelResult.objects.get(report=report, label=label)
    assert (result.value, result.decision_model) == ("LIKELY", "test-model")
    assert result.p_likely == pytest.approx(0.9)
    for p in (result.p_present, result.p_possible, result.p_absent, result.p_unmentioned):
        assert p == pytest.approx(0.025)


@pytest.mark.django_db
@override_settings(LABELING_LABEL_BATCH_SIZE=2)
def test_large_group_is_split():
    report = ReportFactory.create(body="lungs clear")
    group = LabelGroupFactory.create()
    labels = [LabelFactory.create(group=group) for _ in range(3)]
    client = FakeDecisionClient({group.pk: 0.9}, {label.pk: "ABSENT" for label in labels})
    label_report(report.pk, client)

    assert [len(call) for call in client.label_calls] == [2, 1]
    assert LabelResult.objects.filter(report=report).count() == 3


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("limit", "reply"),
    [
        (None, {"state_truncated": True}),
        (16384, {"input_tokens": 16384}),
        (16384, {"input_tokens": None}),
    ],
    ids=["flagged", "at-the-limit", "no-count"],
)
def test_an_answer_on_a_cut_report_stores_nothing(settings, limit, reply):
    settings.DECISION_MODEL_MAX_INPUT_TOKENS = limit
    report = ReportFactory.create(body="lungs clear")
    label = LabelFactory.create()
    client = FakeDecisionClient({label.group_id: 0.9}, {label.pk: "PRESENT"}, **reply)
    with pytest.raises(DecisionModelError):
        label_report(report.pk, client)

    assert not GateAnswer.objects.exists()
    assert not LabelResult.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize(("limit", "tokens"), [(None, 20700), (16384, 16383)])
def test_token_count_below_or_without_a_limit_is_accepted(settings, limit, tokens):
    settings.DECISION_MODEL_MAX_INPUT_TOKENS = limit
    report = ReportFactory.create(body="lungs clear")
    label = LabelFactory.create()
    client = FakeDecisionClient({label.group_id: 0.9}, {label.pk: "PRESENT"}, input_tokens=tokens)
    label_report(report.pk, client)

    assert LabelResult.objects.get(report=report).value == "PRESENT"


@pytest.mark.django_db
def test_one_bad_answer_stores_nothing_from_its_request():
    report = ReportFactory.create(body="lungs clear")
    group = LabelGroupFactory.create()
    answered, _ = LabelFactory.create(group=group), LabelFactory.create(group=group)
    client = FakeDecisionClient({group.pk: 0.9}, {answered.pk: "PRESENT"})
    with pytest.raises(DecisionAnswerError):
        label_report(report.pk, client)

    assert GateAnswer.objects.get(report=report).value == "YES"
    assert not LabelResult.objects.exists()


@pytest.mark.django_db
@override_settings(LABELING_LABEL_BATCH_SIZE=1)
def test_earlier_requests_are_kept():
    report = ReportFactory.create(body="lungs clear")
    group = LabelGroupFactory.create()
    answered, _ = LabelFactory.create(group=group), LabelFactory.create(group=group)
    client = FakeDecisionClient({group.pk: 0.9}, {answered.pk: "PRESENT"})
    with pytest.raises(DecisionAnswerError):
        label_report(report.pk, client)

    assert LabelResult.objects.get(report=report).label == answered
