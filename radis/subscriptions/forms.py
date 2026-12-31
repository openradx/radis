from typing import Any

from django import forms

from radis.core.form_fields import (
    create_age_range_fields,
    create_language_field,
    create_modality_field,
)
from radis.extractions.forms import OutputFieldForm
from radis.extractions.models import OutputField

from .models import FilterQuestion, Subscription


class SubscriptionForm(forms.ModelForm):
    class Meta:
        model = Subscription
        fields = [
            "name",
            "language",
            "modalities",
            "study_description",
            "patient_sex",
            "age_from",
            "age_till",
            "patient_id",
            "send_finished_mail",
        ]
        labels = {"patient_id": "Patient ID"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.fields["language"] = create_language_field(empty_label="All")
        self.fields["modalities"] = create_modality_field()
        age_from, age_till = create_age_range_fields()
        self.fields["age_from"] = age_from
        self.fields["age_till"] = age_till
        self.fields["send_finished_mail"].label = "Notify me via mail of new reports"

    def clean(self) -> dict[str, Any] | None:
        age_from = self.cleaned_data.get("age_from")
        age_till = self.cleaned_data.get("age_till")

        if age_from is not None and age_till is not None and age_from >= age_till:
            raise forms.ValidationError("Age from must be less than age till")

        return super().clean()


class FilterQuestionForm(forms.ModelForm):
    class Meta:
        model = FilterQuestion
        fields = ["question", "expected_answer"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.fields["question"].required = False
        self.fields["expected_answer"].required = False
        self.fields["expected_answer"].choices = [  # type: ignore[attr-defined]
            ("", "Select the expected answer"),
            *FilterQuestion.ExpectedAnswer.choices,
        ]
        self.fields["expected_answer"].label = "Accept when answer is"

    def has_changed(self) -> bool:
        if not self.is_bound:
            return super().has_changed()

        question = (self.data.get(self.add_prefix("question")) or "").strip()
        expected_answer = self.data.get(self.add_prefix("expected_answer")) or ""

        if not question and not expected_answer:
            return False

        return super().has_changed()

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean()
        assert cleaned_data

        question = cleaned_data.get("question")
        expected_answer = cleaned_data.get("expected_answer")

        if (question and not expected_answer) or (expected_answer and not question):
            raise forms.ValidationError("You must provide both a question and an expected answer.")

        return cleaned_data


FilterQuestionFormSet = forms.inlineformset_factory(
    Subscription,
    FilterQuestion,
    form=FilterQuestionForm,
    extra=1,
    min_num=0,
    max_num=3,
    validate_max=True,
    can_delete=False,
)

OutputFieldFormSet = forms.inlineformset_factory(
    Subscription,
    OutputField,
    form=OutputFieldForm,
    fk_name="subscription",
    extra=1,
    min_num=0,
    max_num=10,
    validate_max=True,
    can_delete=False,
)
