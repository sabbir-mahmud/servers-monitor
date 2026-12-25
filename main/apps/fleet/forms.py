from django import forms

from apps.tenants.scoping import AccountFormMixin

from .models import Server, ServerGroup


class ServerForm(AccountFormMixin, forms.ModelForm):
    groups = forms.ModelMultipleChoiceField(
        queryset=ServerGroup.objects.all(), required=False, widget=forms.CheckboxSelectMultiple
    )
    new_groups = forms.CharField(
        required=False,
        label="New groups",
        help_text="Comma-separated, e.g. api, workers. Created if they don't exist.",
    )

    class Meta:
        model = Server
        fields = [
            "name",
            "environment",
            "groups",
            "description",
            "report_interval",
            "is_enabled",
        ]
        labels = {"report_interval": "Report every (seconds)", "is_enabled": "Monitoring on"}
        help_texts = {
            "description": "Optional.",
            "report_interval": "From 5 to 3600. Shorter spots trouble sooner; longer uses "
            "fewer relay requests.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["groups"].queryset = self.fields["groups"].queryset.order_by("name")
        if self.instance._state.adding:
            # A new server is always on; an unticked box would quietly create it disabled.
            del self.fields["is_enabled"]
        for field in self.fields.values():
            if isinstance(field.widget, (forms.CheckboxInput, forms.CheckboxSelectMultiple)):
                field.widget.attrs.setdefault("class", "form-check-input")
            elif isinstance(field.widget, forms.Select):
                field.widget.attrs.setdefault("class", "form-select")
            else:
                field.widget.attrs.setdefault("class", "form-control")

    def clean_new_groups(self):
        from django.utils.text import slugify

        raw = self.cleaned_data.get("new_groups", "")
        return [s for s in (slugify(p) for p in raw.split(",")) if s]

    def _save_m2m(self):
        super()._save_m2m()
        for slug in self.cleaned_data.get("new_groups", []):
            group, _ = ServerGroup.objects.get_or_create(account=self.instance.account, name=slug)
            self.instance.groups.add(group)
