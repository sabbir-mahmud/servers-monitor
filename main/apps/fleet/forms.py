from django import forms
from django.conf import settings

from apps.tenants.scoping import AccountFormMixin

from .models import LogRule, Server, ServerGroup

SECURITY_FIELDS = ("alert_new_ports", "alert_new_logins")
LIMIT_FIELDS = ("cpu_alert_percent", "memory_alert_percent", "disk_alert_percent")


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
            *LIMIT_FIELDS,
            *SECURITY_FIELDS,
        ]
        labels = {"report_interval": "Report every (seconds)", "is_enabled": "Monitoring on",
                  "cpu_alert_percent": "CPU alert at (%)",
                  "memory_alert_percent": "Memory alert at (%)",
                  "disk_alert_percent": "Disk alert at (%)",
                  "alert_new_ports": "When a port opens to the network for the first time",
                  "alert_new_logins": "When someone signs in over SSH from a new address"}  # fmt: skip
        help_texts = {
            "description": "Optional.",
            "cpu_alert_percent": "The average of the last three reports.",
            "memory_alert_percent": "The average of the last three reports.",
            "disk_alert_percent": "For each disk on the server.",
            "report_interval": "From 5 to 3600. Shorter spots trouble sooner; longer uses "
            "fewer relay requests.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["groups"].queryset = self.fields["groups"].queryset.order_by("name")
        if self.instance._state.adding:
            # A new server is always on; an unticked box would quietly create it disabled.
            del self.fields["is_enabled"]
            for name in LIMIT_FIELDS:  # sensible defaults first; tune it once it reports
                del self.fields[name]
        else:
            for name, default in zip(LIMIT_FIELDS, (settings.ALERT_CPU_PERCENT, settings.ALERT_MEMORY_PERCENT, settings.ALERT_DISK_PERCENT), strict=True):  # fmt: skip
                self.fields[name].widget.attrs["placeholder"] = f"{default:g}"
        if not self.instance.security_on:  # nothing would ever trigger them
            for name in SECURITY_FIELDS:
                del self.fields[name]
        for field in self.fields.values():
            if isinstance(field.widget, (forms.CheckboxInput, forms.CheckboxSelectMultiple)):
                field.widget.attrs.setdefault("class", "form-check-input")
            elif isinstance(field.widget, forms.Select):
                field.widget.attrs.setdefault("class", "form-select")
            else:
                field.widget.attrs.setdefault("class", "form-control")

    @property
    def limits(self) -> list:
        return [self[name] for name in LIMIT_FIELDS if name in self.fields]

    @property
    def security(self) -> list:
        return [self[name] for name in SECURITY_FIELDS if name in self.fields]

    @property
    def limits_open(self) -> bool:
        return any(f.errors or f.value() for f in [*self.limits, *self.security])

    def clean_new_groups(self):
        from django.utils.text import slugify

        raw = self.cleaned_data.get("new_groups", "")
        return [s for s in (slugify(p) for p in raw.split(",")) if s]

    def _save_m2m(self):
        super()._save_m2m()
        for slug in self.cleaned_data.get("new_groups", []):
            group, _ = ServerGroup.objects.get_or_create(account=self.instance.account, name=slug)
            self.instance.groups.add(group)


class LogRuleForm(forms.ModelForm):
    class Meta:
        model = LogRule
        fields = ["log", "text", "threshold", "minutes"]

    def __init__(self, *args, server, **kwargs):
        super().__init__(*args, **kwargs)
        self.server = server
        self.fields["log"] = forms.ChoiceField(choices=[(n, n) for n in server.log_names])

    def clean(self):
        data = super().clean()
        if self.server.log_rules.count() >= LogRule.MAX_PER_SERVER:
            raise forms.ValidationError(
                f"A server can have {LogRule.MAX_PER_SERVER} log alerts. Remove one first."
            )
        return data
