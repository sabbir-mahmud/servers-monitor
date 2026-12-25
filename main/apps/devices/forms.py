from django import forms

from apps.tenants.forms import _style
from apps.tenants.scoping import AccountFormMixin

from . import domains
from .models import COMPUTERS, PHONES, Device, DeviceControls


class DeviceForm(AccountFormMixin, forms.ModelForm):
    class Meta:
        model = Device
        fields = ["platform", "name", "person"]
        labels = {"platform": "Type", "name": "Name"}
        help_texts = {"name": 'As you\'d say it: "Sara\'s iPhone", "Work laptop".'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["platform"].choices = [
            ("", "Choose one"),
            ("Phones and tablets", [(p.value, p.label) for p in PHONES]),
            ("Computers", [(p.value, p.label) for p in COMPUTERS]),
        ]
        person = self.fields["person"]
        if self.account is not None and self.account.kind == "solo":
            del self.fields["person"]  # just you: nobody to assign it to
            self.fields["name"].help_text = 'As you\'d say it: "Work laptop", "My Pixel".'
        elif self.account is not None:
            person.label = "Belongs to" if self.account.kind == "family" else "Assigned to"
            person.empty_label = "Shared"
        if not self.instance._state.adding and self.instance.is_paired:
            # The app on the device is for one platform; a different one needs a new entry.
            self.fields["platform"].disabled = True
        _style(self)


class DeviceControlsForm(forms.ModelForm):
    class Meta:
        model = DeviceControls
        fields = ["screen_time", "web_activity", "location", "block_adult", "safe_search",
                  "blocked_domains", "allowed_domains"]  # fmt: skip
        labels = {
            "screen_time": "Screen time",
            "web_activity": "Websites visited",
            "location": "Location",
            "block_adult": "Block adult websites",
            "safe_search": "SafeSearch",
            "blocked_domains": "Also block",
            "allowed_domains": "Always allow",
        }
        widgets = {
            "blocked_domains": forms.Textarea(attrs={"rows": 4, "placeholder": "tiktok.com"}),
            "allowed_domains": forms.Textarea(attrs={"rows": 3, "placeholder": "school.edu"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ("screen_time", "web_activity", "location", "block_adult", "safe_search"):
            self.fields[name].widget.attrs["role"] = "switch"
        _style(self)

    def _domains(self, field):
        return "\n".join(domains.parse_list(self.cleaned_data.get(field, "")))

    def clean_blocked_domains(self):
        return self._domains("blocked_domains")

    def clean_allowed_domains(self):
        return self._domains("allowed_domains")
