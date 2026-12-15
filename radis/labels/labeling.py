import logging
from collections.abc import Mapping, Sequence
from itertools import batched

from django.conf import settings
from django.db import transaction
from django.db.models import F

from radis.core.utils.decision_client import DecisionClient, DecisionModelError
from radis.reports.models import Report

from .models import GateAnswer, Label, LabelGroup, LabelResult
from .utils.questions import (
    build_gate_questions,
    build_label_questions,
    read_bucket,
    read_gate,
    split_evenly,
)
from .utils.schemas import BucketValue

logger = logging.getLogger(__name__)


def label_report(report_id: int, client: DecisionClient) -> None:
    """Classify one report against all active label groups using the gate-then-label flow.

    The single function used by both execution paths. Nothing in its control flow branches on
    a label's bucket value. A request whose answers are unusable raises before any of them is
    stored; what earlier requests stored stays.
    """
    report = Report.objects.get(id=report_id)
    if not report.body or not report.body.strip():
        logger.warning("Report %s has empty body, skipping labeling.", report_id)
        return

    active_groups = list(
        LabelGroup.objects.filter(labels__active=True).prefetch_related("labels").distinct()
    )
    if not active_groups:
        logger.warning("No active label groups, skipping labeling of report %s.", report_id)
        return

    existing_gates = {
        ga.label_group_id: ga
        for ga in GateAnswer.objects.filter(report=report, label_group__in=active_groups)
    }

    # Phase 1 — Gate: only for groups with stale or missing gate answers.
    groups_needing_gate = [
        g
        for g in active_groups
        if g.id not in existing_gates
        or existing_gates[g.id].generated_at < g.definition_updated_at
        or existing_gates[g.id].generated_at < report.updated_at
    ]
    new_gates: dict[int, float] = {}
    for gate_batch in batched(groups_needing_gate, settings.LABELING_GATE_BATCH_SIZE):
        answers = _ask(client, report, build_gate_questions(gate_batch))
        for group in gate_batch:
            new_gates[group.id] = read_gate(answers, group)

    # Phase 2 — process each group.
    for group in active_groups:
        old_gate = existing_gates.get(group.id)
        if group.id in new_gates:
            gate_value = _store_gate(report, group, old_gate, new_gates[group.id], client)
        else:
            gate_value = existing_gates[group.id].value

        if gate_value == GateAnswer.Value.YES:
            active_labels = sorted(
                (lbl for lbl in group.labels.all() if lbl.active), key=lambda lbl: lbl.id
            )
            labels_to_run = _get_stale_or_missing_labels(report, active_labels)
            for labels in split_evenly(labels_to_run, settings.LABELING_LABEL_BATCH_SIZE):
                _run_label_set(client, report, labels)


def _ask(
    client: DecisionClient, report: Report, questions: dict[str, dict]
) -> Mapping[str, object]:
    """The answers to `questions`, refusing those given on a report the server cut."""
    decision = client.decide(report.body, questions)
    if decision.state_truncated:
        raise DecisionModelError("The report is too long: the decision endpoint truncated it.")
    limit = settings.DECISION_MODEL_MAX_INPUT_TOKENS
    if limit is not None:
        if decision.input_tokens is None:
            raise DecisionModelError(
                "DECISION_MODEL_MAX_INPUT_TOKENS is set, but the decision endpoint reports no "
                "input token count."
            )
        if decision.input_tokens >= limit:
            raise DecisionModelError(
                f"The report is too long: the request reached the limit of {limit} input tokens."
            )
    return decision.answers


def _store_gate(
    report: Report,
    group: LabelGroup,
    old_gate: GateAnswer | None,
    p_yes: float,
    client: DecisionClient,
) -> str:
    """Store a group's gate answer, dropping the group's results when it flips to NO."""
    is_yes = p_yes >= settings.LABELING_GATE_YES_THRESHOLD
    value = GateAnswer.Value.YES if is_yes else GateAnswer.Value.NO
    with transaction.atomic():
        GateAnswer.objects.update_or_create(
            report=report,
            label_group=group,
            defaults={"value": value, "p_yes": p_yes, "decision_model": client.model_name},
        )
        if not is_yes and old_gate is not None and old_gate.value == GateAnswer.Value.YES:
            LabelResult.objects.filter(report=report, label__group=group).delete()
    return value


def _run_label_set(client: DecisionClient, report: Report, labels: Sequence[Label]) -> None:
    answers = _ask(client, report, build_label_questions(labels))
    # All answers are read before the first is stored, so a bad one stores nothing.
    results = [(label, read_bucket(answers, label)) for label in labels]
    with transaction.atomic():
        for label, answer in results:
            LabelResult.objects.update_or_create(
                report=report,
                label_id=label.id,
                defaults={
                    "value": answer.value.value,
                    "p_present": answer.probabilities[BucketValue.PRESENT],
                    "p_likely": answer.probabilities[BucketValue.LIKELY],
                    "p_possible": answer.probabilities[BucketValue.POSSIBLE],
                    "p_absent": answer.probabilities[BucketValue.ABSENT],
                    "p_unmentioned": answer.probabilities[BucketValue.UNMENTIONED],
                    "decision_model": client.model_name,
                },
            )


def _get_stale_or_missing_labels(report: Report, labels: list[Label]) -> list[Label]:
    """Return labels whose LabelResult is missing or stale (generated before the label's
    definition or the report last changed).

    One query answers both "should we run?" (non-empty) and "what to run?" (the list).
    A label that previously came back ABSENT/UNMENTIONED still has a fresh row → excluded.
    """
    fresh_ids = set(
        LabelResult.objects.filter(
            report=report,
            label_id__in=[lbl.id for lbl in labels],
            generated_at__gte=F("label__definition_updated_at"),
        )
        .filter(generated_at__gte=report.updated_at)
        .values_list("label_id", flat=True)
    )
    return [lbl for lbl in labels if lbl.id not in fresh_ids]
