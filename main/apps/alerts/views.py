from datetime import timedelta

from django.contrib import messages
from django.db.models import Q
from django.shortcuts import redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.text import get_text_list
from django.views import View
from django.views.generic import CreateView, DeleteView, ListView, UpdateView

from apps.audit.services import record
from apps.core.mixins import HtmxTemplateMixin, StaffViewMixin
from apps.core.templatetags.monitor import every
from apps.core.utils import safe_next
from apps.tenants.models import Person
from apps.tenants.permissions import can_see_activity
from apps.tenants.roles import Kind
from apps.tenants.scoping import AccountScopedMixin, get_scoped_or_404, scoped

from . import delivery, maintenance
from .forms import ChannelForm, MaintenanceForm
from .models import Alert, AlertKind, Channel, ChannelKind, Delivery, MaintenanceWindow

SHARED = "shared"  # ?person=shared: devices that belong to nobody in particular


class AlertListView(StaffViewMixin, AccountScopedMixin, HtmxTemplateMixin, ListView):
    permission_required = "alerts.view_alert"
    template_name = "alerts/list.html"
    htmx_partial = "rows"
    paginate_by = 50

    model = Alert

    @cached_property
    def family(self) -> list[Person]:
        """Whose alerts a parent can pick from (other accounts don't get this filter)."""
        if self.request.account.kind != Kind.FAMILY:
            return []
        if not self.request.user.has_perm("tenants.view_person"):
            return []
        return list(scoped(self.request, Person))

    @cached_property
    def person_filter(self) -> str:
        """A family member's id, SHARED, or "" for everyone (also for an unknown id)."""
        wanted = self.request.GET.get("person", "")
        known = {SHARED, *(str(p.pk) for p in self.family)} if self.family else set()
        return wanted if wanted in known else ""

    def get_queryset(self):
        sees_activity = can_see_activity(self.request)
        qs = super().get_queryset()
        qs = qs.select_related("server", "monitor", "device__person", "acknowledged_by")
        state = self.request.GET.get("state", "open")
        if state == "open":
            qs = qs.filter(resolved_at__isnull=True)
        elif state == "resolved":
            qs = qs.filter(resolved_at__isnull=False)
        if person := self.person_filter:
            qs = qs.filter(
                device__isnull=False, device__person_id=None if person == SHARED else person
            )
        if q := self.request.GET.get("q", "").strip():
            in_message = Q(message__icontains=q)
            if not sees_activity:  # searching must not reveal the location either
                in_message &= ~Q(kind=AlertKind.SOS)
            qs = qs.filter(Q(server__name__icontains=q) | in_message)
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["state"] = self.request.GET.get("state", "open")
        ctx["family"], ctx["person"] = self.family, self.person_filter
        cov = maintenance.coverage(account=self.request.account)
        for alert in ctx["object_list"]:
            alert.muted = alert.is_open and cov.covers_alert(alert)
        return ctx


class AlertAcknowledgeView(StaffViewMixin, View):
    permission_required = "alerts.change_alert"
    http_method_names = ["post"]

    def post(self, request, pk):
        alert = get_scoped_or_404(
            request,
            Alert.objects.select_related("server"),
            pk=pk,
        )
        if alert.acknowledged_at is None:
            alert.acknowledged_by, alert.acknowledged_at = request.user, timezone.now()
            alert.save(update_fields=["acknowledged_by", "acknowledged_at"])
            record(request, "alert.acknowledge", target=str(alert), server=alert.server)
            messages.success(request, "Alert acknowledged.")
        return redirect(safe_next(request, reverse("alerts:list")))


# --------------------------------------------------------------------------- notifications


class ChannelListView(StaffViewMixin, AccountScopedMixin, ListView):
    permission_required = "alerts.view_channel"
    template_name = "alerts/channels.html"
    context_object_name = "channels"
    model = Channel

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["deliveries"] = scoped(self.request, Delivery).select_related("channel", "alert")[:30]
        for channel in ctx["channels"]:
            channel.extras = self._extras(channel)
        return ctx

    def _extras(self, channel) -> str:
        """The rest of what a channel sends, in words: "Servers and devices, weekly report"."""
        parts = []
        if self.request.account.kind != Kind.FAMILY:  # a family's alerts are all from devices
            sources = [
                label
                for on, label in (
                    (channel.include_servers, "servers"),
                    (channel.include_apps, "applications"),
                    (channel.include_devices, "devices"),
                )
                if on
            ]
            parts += [get_text_list(sources, "and")] if sources else []
            parts += (
                [f"only {get_text_list(channel.environments, 'and')}"]
                if channel.environments
                else []
            )
        parts += ["also when resolved"] if channel.notify_resolved else []
        parts += (
            [f"reminders every {every(channel.repeat_minutes * 60)}"]
            if channel.repeat_minutes
            else []
        )
        parts += ["weekly report"] if channel.weekly_report else []
        text = ", ".join(parts)
        return text[:1].upper() + text[1:]


class _ChannelFormMixin:
    template_name = "alerts/channel_form.html"
    form_class = ChannelForm
    model = Channel
    success_url = reverse_lazy("alerts:channels")

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kind = self.request.GET.get("kind") or self.request.POST.get("kind")
        kwargs["kind"] = kind if kind in ChannelKind.values else None
        return kwargs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["kind"] = ctx["form"].kind
        ctx["kinds"] = ChannelKind.choices
        if ctx["kind"] == ChannelKind.WEBPUSH:
            from .webpush import vapid_keys

            ctx["vapid_public_key"] = vapid_keys()[1]
        from .channels import KINDS

        # Email only appears when this dashboard can send it.
        ctx["kind_choices"] = [
            (v, "Other webhook (Teams, Mattermost…)" if v == ChannelKind.WEBHOOK else label)
            for v, label in ChannelKind.choices
            if v not in KINDS or KINDS[v].available()
        ]
        return ctx


class ChannelCreateView(StaffViewMixin, AccountScopedMixin, _ChannelFormMixin, CreateView):
    permission_required = "alerts.add_channel"

    def form_valid(self, form):
        form.instance.created_by = self.request.user
        response = super().form_valid(form)
        record(self.request, "channel.create", target=self.object.name, kind=self.object.kind)
        messages.success(self.request, f"{self.object.name} added. Send a test to check it.")
        return response


class ChannelUpdateView(StaffViewMixin, AccountScopedMixin, _ChannelFormMixin, UpdateView):
    permission_required = "alerts.change_channel"

    def form_valid(self, form):
        response = super().form_valid(form)
        record(self.request, "channel.update", target=self.object.name, fields=form.changed_data)
        messages.success(self.request, "Channel saved.")
        return response


class ChannelDeleteView(StaffViewMixin, AccountScopedMixin, DeleteView):
    permission_required = "alerts.delete_channel"
    template_name = "confirm_delete.html"
    model = Channel
    success_url = reverse_lazy("alerts:channels")
    extra_context = {
        "delete_note": "Alerts stop going to this channel. Its delivery history is removed too.",
        "delete_label": "Delete channel",
    }

    def get_context_data(self, **kwargs):
        return super().get_context_data(cancel_url=reverse("alerts:channels"), **kwargs)

    def form_valid(self, form):
        record(self.request, "channel.delete", target=self.object.name)
        return super().form_valid(form)


class ChannelTestView(StaffViewMixin, View):
    permission_required = "alerts.change_channel"
    http_method_names = ["post"]

    def post(self, request, pk):
        channel = get_scoped_or_404(request, Channel, pk=pk)
        result = delivery.send_test(channel, request.user)
        if result.ok:
            messages.success(request, f"Test message sent to {channel.name}.")
        else:
            messages.error(request, f"{channel.name} failed: {result.error}")
        return redirect("alerts:channels")


class TelegramChatsView(StaffViewMixin, View):
    """Find the chat id: list chats that messaged the bot (getUpdates, outbound only)."""

    permission_required = "alerts.add_channel"
    http_method_names = ["post"]

    def post(self, request):
        token = request.POST.get("telegram_token", "").strip()
        if not token and (pk := request.POST.get("channel")):
            token = get_scoped_or_404(request, Channel, pk=pk).telegram_token
        error, chats = "", []
        if not token:
            error = "Paste the bot token first."
        else:
            try:
                chats = delivery.telegram_chats(token)
            except delivery.SendError as exc:
                error = str(exc)
        return render(request, "alerts/_telegram_chats.html", {"chats": chats, "error": error})


# --------------------------------------------------------------------------- maintenance


class MaintenanceListView(StaffViewMixin, AccountScopedMixin, ListView):
    permission_required = "alerts.view_maintenancewindow"
    template_name = "alerts/maintenance.html"
    context_object_name = "windows"

    model = MaintenanceWindow

    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .prefetch_related("servers", "monitors")
            .select_related("created_by")
        )

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        now = timezone.now()
        windows = list(ctx["windows"])
        ctx.update(
            active=[w for w in windows if w.starts_at <= now < w.ends_at],
            upcoming=sorted((w for w in windows if w.starts_at > now), key=lambda w: w.starts_at),
            past=[w for w in windows if w.ends_at <= now][:20],
        )
        return ctx


class MaintenanceCreateView(StaffViewMixin, AccountScopedMixin, CreateView):
    permission_required = "alerts.add_maintenancewindow"
    template_name = "alerts/maintenance_form.html"
    form_class = MaintenanceForm
    success_url = reverse_lazy("alerts:maintenance")

    def get_initial(self):
        now = timezone.localtime().replace(second=0, microsecond=0)
        initial = {"starts_at": now, "ends_at": now + timedelta(hours=1)}
        if server := self.request.GET.get("server"):
            initial["servers"] = [server]
        if monitor := self.request.GET.get("monitor"):
            initial["monitors"] = [monitor]
        return initial

    def form_valid(self, form):
        form.instance.created_by = self.request.user
        response = super().form_valid(form)
        w = self.object
        record(
            self.request,
            "maintenance.create",
            target=w.title,
            starts=w.starts_at.isoformat(),
            ends=w.ends_at.isoformat(),
            everything=w.all_targets,
            servers=[s.name for s in w.servers.all()],
            apps=[m.name for m in w.monitors.all()],
        )
        messages.success(self.request, f"Maintenance window “{w.title}” scheduled.")
        return response


class MaintenanceEndView(StaffViewMixin, View):
    permission_required = "alerts.change_maintenancewindow"
    http_method_names = ["post"]

    def post(self, request, pk):
        window = get_scoped_or_404(request, MaintenanceWindow, pk=pk)
        maintenance.end_now(window)
        record(request, "maintenance.end", target=window.title)
        messages.success(
            request, f"“{window.title}” ended. Held alerts that are still open are sent now."
        )
        return redirect(safe_next(request, reverse("alerts:maintenance")))


class MaintenanceDeleteView(StaffViewMixin, AccountScopedMixin, DeleteView):
    permission_required = "alerts.delete_maintenancewindow"
    template_name = "confirm_delete.html"
    model = MaintenanceWindow
    success_url = reverse_lazy("alerts:maintenance")
    extra_context = {
        "delete_note": "Removes this window from the schedule.",
        "delete_label": "Delete window",
    }

    def get_context_data(self, **kwargs):
        return super().get_context_data(cancel_url=reverse("alerts:maintenance"), **kwargs)

    def form_valid(self, form):
        record(self.request, "maintenance.delete", target=self.object.title)
        return super().form_valid(form)


class QuickMuteView(StaffViewMixin, View):
    """“Mute for 1 h” from a server or application page."""

    permission_required = "alerts.add_maintenancewindow"
    http_method_names = ["post"]

    def post(self, request):
        from apps.fleet.models import Server
        from apps.monitors.models import Monitor

        try:
            minutes = max(5, min(int(request.POST.get("minutes", 60)), 7 * 24 * 60))
        except ValueError:
            minutes = 60
        server = monitor = None
        if pk := request.POST.get("server"):
            server = get_scoped_or_404(request, Server, pk=pk)
        elif pk := request.POST.get("monitor"):
            monitor = get_scoped_or_404(request, Monitor, pk=pk)
        else:
            return redirect("alerts:maintenance")
        window = maintenance.quick_mute(request.user, minutes, server=server, monitor=monitor)
        record(request, "maintenance.create", target=window.title, minutes=minutes, server=server)
        messages.success(
            request,
            f"{(server or monitor).name} muted until {timezone.localtime(window.ends_at):%H:%M}. "
            "Alerts are still recorded; notifications wait.",
        )
        return redirect(safe_next(request, reverse("alerts:maintenance")))
