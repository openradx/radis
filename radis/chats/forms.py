from django import forms


class PromptForm(forms.Form):
    prompt = forms.CharField(widget=forms.Textarea, max_length=1000)


class CreateChatForm(PromptForm):
    report_id = forms.IntegerField(required=False, widget=forms.HiddenInput)
