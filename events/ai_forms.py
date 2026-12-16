from django import forms


class AIEventSuggestionForm(forms.Form):
    """Accept a natural-language description of an event."""

    description = forms.CharField(
        label="Describe your event in your own words",
        max_length=2000,
        widget=forms.Textarea(
            attrs={
                "rows": 3,
                "placeholder": (
                    "e.g. Study group next Friday from 3 to 5 PM "
                    "at Brooklyn Central Library, or on Zoom"
                ),
                "autocomplete": "off",
            }
        ),
        help_text=(
            "Include the event, date, time, and where it is "
            "if you know them: a place, or a meeting link. "
            "You can edit everything "
            "before adding it to your calendar."
        ),
    )

    def clean_description(self):
        description = self.cleaned_data["description"].strip()

        if len(description) < 10:
            raise forms.ValidationError(
                "Please describe your event in a little more detail."
            )

        return description
