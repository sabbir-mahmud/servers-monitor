from django.conf import settings
from django.contrib import messages
from django.db.models import Q
from django.http import Http404
from django.shortcuts import redirect
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.text import format_lazy
from django.views import View
from django.views.generic import DeleteView, DetailView, ListView, TemplateView, UpdateView
from django.views.generic.edit import CreateView

from apps.agent_api.relay import RelayError
from apps.alerts import maintenance
from apps.alerts import services as alerts
from apps.alerts.services import resolve_all
from apps.audit.services import record
from apps.core import crypto
from apps.core.mixins import HtmxTemplateMixin, StaffViewMixin
from apps.devices.models import Machine, MachineKind
from apps.tenants.scoping import AccountScopedMixin, get_scoped_or_404, scoped

from . import agentdist, services
from .forms import LogRuleForm, ServerForm
from .models import Environment, Health, LogRule, Server, ServerGroup

ENROLL_SESSION_KEY = "enroll-token:{}"
FEW_ROWS = 5  # up to this many, search and filters would only be in the way
MUTE_CHOICES = [(60, "Mute for 1 hour"), (240, "Mute for 4 hours"), (1440, "Mute for 24 hours")]


class DashboardView(StaffViewMixin, AccountScopedMixin, HtmxTemplateMixin, ListView):
    """Everything the account watches, in one table: servers or, for developers and
    companies, computers and phones. One query on the shared Machine table joins each
    row's details. The `fleet` partial re-renders every 10 s via HTMX polling."""

    permission_required = "fleet.view_server"
    template_name = "fleet/dashboard.html"
    htmx_partial = "fleet"
    context_object_name = "machines"
    model = Machine

    def get(self, request, *args, **kwargs):
        # The page is always one list: /devices/?kind=server or ?kind=device. A bare
        # /devices/ (or any other kind) is not a route. Runs after the login,
        # permission and account checks in dispatch().
        allowed = {MachineKind.SERVER} | ({MachineKind.DEVICE} if self.with_devices else set())
        if request.GET.get("kind") not in allowed:
            raise Http404("Pick ?kind=server or ?kind=device.")
        return super().get(request, *args, **kwargs)

    @property
    def with_devices(self) -> bool:
        # A family sees computers and phones under People instead.
        return self.request.account.lists_devices and self.request.user.has_perm(
            "devices.view_device"
        )

    def get_queryset(self):
        qs = (
            super()
            .get_queryset()
            .select_related("server", "device__person")
            .prefetch_related("server__groups")
        )
        g = self.request.GET
        qs = qs.filter(kind=g["kind"])
        # Environment and group are server settings: picking one narrows to servers.
        if env := g.get("environment"):
            qs = qs.filter(server__environment=env)
        if group := g.get("group"):
            qs = qs.filter(server__groups__name=group)
        if q := g.get("q", "").strip():
            # "Jordan" finds the devices assigned to Jordan too.
            qs = qs.filter(Q(name__icontains=q) | Q(device__person__name__icontains=q))
        return qs.order_by("name")

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        now = timezone.now()
        g = self.request.GET
        rows = []
        for m in ctx["machines"]:
            row = m.details
            if m.kind == MachineKind.SERVER:
                row.status = row.health_at(now)
                row.status_label = Health(row.status).label
            else:
                # One vocabulary for the status filter: a device waiting to pair is "pending".
                row.status = Health.PENDING if row.state == "waiting" else row.state
                row.status_label = row.state_label
            rows.append(row)
        filtering = any(g.get(k) for k in ("q", "environment", "group", "health"))
        show_filters = filtering or len(rows) > FEW_ROWS
        # Health is derived from last_seen_at, so this filter runs in Python on the
        # already-fetched rows rather than as SQL.
        if health := g.get("health"):
            rows = [r for r in rows if r.status == health]
        ctx.update(
            rows=rows,
            kind=g["kind"],
            filtering=filtering,
            show_filters=show_filters,
            environments=Environment.choices,
            groups=scoped(self.request, ServerGroup),
            healths=Health.choices,
            filters=g,
        )
        return ctx


class ServerCreateView(StaffViewMixin, AccountScopedMixin, CreateView):
    permission_required = "fleet.add_server"
    template_name = "fleet/server_form.html"
    form_class = ServerForm

    def form_valid(self, form):
        try:
            server, agent_url = services.create_server(self.request, form)
        except RelayError as exc:
            form.add_error(None, f"Could not reach the relay (Redis): {exc}")
            return self.form_invalid(form)
        # The connection URL waits (encrypted) in this session until the enrolment page
        # shows it once.
        self.request.session[ENROLL_SESSION_KEY.format(server.pk)] = crypto.encrypt(agent_url)
        return redirect("fleet:server_enroll", pk=server.pk)


class ServerEnrollView(StaffViewMixin, TemplateView):
    permission_required = "fleet.add_server"
    template_name = "fleet/server_enroll.html"

    def get_template_names(self):
        # The page polls its connection status until the agent's first heartbeat lands.
        if self.request.htmx and self.request.GET.get("part") == "status":
            return [f"{self.template_name}#status"]
        return [self.template_name]

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        server = get_scoped_or_404(self.request, Server, pk=kwargs["pk"])
        token = None
        if self.request.GET.get("part") != "status":  # don't burn the one-time token on a poll
            stored = self.request.session.pop(ENROLL_SESSION_KEY.format(server.pk), None)
            token = crypto.decrypt(stored) if stored else None
        try:
            install, upgrade, dist_error = (
                agentdist.install_command(),
                agentdist.upgrade_command(),
                "",
            )
        except agentdist.AgentFilesMissing as exc:
            install = upgrade = ""
            dist_error = str(exc)
        ctx.update(
            server=server,
            agent_url=token,
            install_command=install,
            upgrade_command=upgrade,
            dist_error=dist_error,
            agent_ref=settings.AGENT_REF,
        )
        return ctx


# A day shows today's pattern at a glance; 1 h is one click away.
DEFAULT_CHART_RANGE = "24h"


class ServerDetailView(StaffViewMixin, AccountScopedMixin, DetailView):
    permission_required = "fleet.view_server"
    template_name = "fleet/server_detail.html"
    model = Server
    context_object_name = "server"

    def get_template_names(self):
        part = self.request.GET.get("part")
        if self.request.htmx and part in ("live", "charts"):
            return [f"{self.template_name}#{part}"]
        return [self.template_name]

    def get_queryset(self):
        return super().get_queryset().prefetch_related("groups")

    def _automations(self, server) -> list:
        """Automations that run here (saved targets) or can be pointed here (no saved
        targets), that this person may start."""
        from apps.automations.models import Automation
        from apps.automations.views import may_run

        user = self.request.user
        if not user.has_perm("automations.view_automation"):
            return []
        group_ids = {g.pk for g in server.groups.all()}
        found = []
        for a in (
            scoped(self.request, Automation)
            .filter(is_enabled=True)
            .prefetch_related("servers", "groups")[:200]
        ):
            saved = {s.pk for s in a.servers.all()}
            groups = {g.pk for g in a.groups.all()}
            here = server.pk in saved or groups & group_ids or server.environment in a.environments
            if (here or not (saved or groups or a.environments)) and may_run(user, a):
                a.targets_here = bool(here)
                found.append(a)
        return sorted(found, key=lambda a: (not a.targets_here, a.name))[:12]

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        server = self.object
        range_key = self.request.GET.get("range", DEFAULT_CHART_RANGE)
        if range_key not in services.CHART_RANGES:
            range_key = DEFAULT_CHART_RANGE
        # The `live` refresh doesn't show the charts, so it doesn't compute them either.
        live = self.request.htmx and self.request.GET.get("part") == "live"
        charts = None if live else services.chart_series(server, range_key)
        can_shell = self.request.user.has_perm("operations.run_shell")
        ssh_logins = []
        if can_shell and not self.request.htmx:
            from apps.operations.ssh_logins import mine

            ssh_logins = list(mine(self.request).filter(server=server))
        automations = [] if self.request.htmx else self._automations(server)
        from apps.operations import server_tasks

        user = self.request.user
        can_admin = user.has_perm("fleet.change_server")
        tasks = [
            {"task": t, "enabled": t.key in server.tasks_enabled,
             "confirm": t.confirm.format(server=server.name)}
            for t in server_tasks.TASKS.values()
            if server_tasks.can_run(user, t.key)
        ]  # fmt: skip
        ctx.update(
            server_tasks=tasks,
            package_manager_label=server_tasks.PACKAGE_MANAGERS.get(server.package_manager, ""),
            range_key=range_key,
            ranges=list(services.CHART_RANGES),
            charts=charts,
            open_alerts=server.alerts.filter(resolved_at__isnull=True),
            recent_commands=server.commands.select_related("job").order_by("-created_at")[:10],
            can_operate=self.request.user.has_perm("operations.add_job"),
            can_shell=can_shell,
            ssh_logins=ssh_logins,
            automations=automations,
            deploy_automations={a.app: a for a in automations if a.kind == "deploy"},
            can_admin=can_admin,
            # Who signs in from where is personal data: it never reaches other roles.
            ssh_sign_ins=server.logins.all()[:30]
            if can_admin and server.security_on and not self.request.htmx
            else [],
            sign_in_days=settings.SERVER_LOGIN_DAYS,
            log_rules=server.log_rules.all(),
            maintenance_window=maintenance.coverage(account=server.account_id).window_for_server(
                server.pk
            ),
            mute_choices=MUTE_CHOICES,
        )
        return ctx


class ServerUpdateView(StaffViewMixin, AccountScopedMixin, UpdateView):
    permission_required = "fleet.change_server"
    template_name = "fleet/server_form.html"
    form_class = ServerForm
    model = Server

    def form_valid(self, form):
        response = super().form_valid(form)
        services.log_settings_change(self.request, self.object, form.changed_data)
        services.server_settings_changed(self.object, form.changed_data)
        if "is_enabled" in form.changed_data and not self.object.is_enabled:
            resolve_all(self.object)
        messages.success(self.request, "Server updated. The agent picks up the change right away.")
        return response

    def get_success_url(self):
        return reverse("fleet:server_detail", args=[self.object.pk])


class FailedServiceView(StaffViewMixin, View):
    """Stop (or resume) showing and alerting about one failed systemd service."""

    permission_required = "fleet.change_server"
    http_method_names = ["post"]

    def post(self, request, pk):
        server = get_scoped_or_404(request, Server, pk=pk)
        unit, ignored = request.POST.get("unit", "")[:200], set(server.ignored_units)
        if request.POST.get("watch"):
            ignored.discard(unit)
        elif unit in server.failed_units and len(ignored) < 200:
            ignored.add(unit)
            alerts.ignore_unit(server, unit)
        else:
            raise Http404("Not a failed service.")
        server.ignored_units = sorted(ignored)
        server.save(update_fields=["ignored_units"])
        services.log_settings_change(request, server, ["ignored_units"])
        return redirect(reverse("fleet:server_detail", args=[pk]) + "#services")


class LogRuleCreateView(StaffViewMixin, View):
    permission_required = "fleet.change_server"
    http_method_names = ["post"]

    def post(self, request, pk):
        server = get_scoped_or_404(request, Server, pk=pk)
        form = LogRuleForm(request.POST, server=server, instance=LogRule(server=server))
        if form.is_valid():
            rule = form.save()
            record(request, "server.log_alert_add", target=f"{server.name}: {rule}", server=server)
            messages.success(request, "Log alert added. The agent counts from its next report.")
        else:
            messages.error(request, " ".join(e for es in form.errors.values() for e in es))
        return redirect(reverse("fleet:server_detail", args=[pk]) + "#logs")


class LogRuleDeleteView(StaffViewMixin, View):
    permission_required = "fleet.change_server"
    http_method_names = ["post"]

    def post(self, request, pk, rule):
        server = get_scoped_or_404(request, Server, pk=pk)
        found = server.log_rules.filter(pk=rule).first()
        if found is None:
            raise Http404("No such log alert.")
        record(request, "server.log_alert_remove", target=f"{server.name}: {found}", server=server)
        found.delete()
        alerts.drop_log_rule(server, rule)
        return redirect(reverse("fleet:server_detail", args=[pk]) + "#logs")


class ServerDeleteView(StaffViewMixin, AccountScopedMixin, DeleteView):
    permission_required = "fleet.delete_server"
    template_name = "confirm_delete.html"
    model = Server
    success_url = format_lazy("{}?kind=server", reverse_lazy("fleet:dashboard"))

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            cancel_url=reverse("fleet:server_detail", args=[self.object.pk]), **kwargs
        )

    def form_valid(self, form):
        record(self.request, "server.delete", target=self.object.name)
        services.delete_server(self.object)  # also revokes its relay user
        messages.success(self.request, f"Removed {self.object.name}. Uninstall its agent too.")
        return redirect(self.success_url)


class ServerRotateTokenView(StaffViewMixin, View):
    permission_required = "fleet.change_server"
    http_method_names = ["post"]

    def post(self, request, pk):
        server = get_scoped_or_404(request, Server, pk=pk)
        try:
            agent_url = services.rotate_token(request, server)
        except RelayError as exc:
            messages.error(request, f"Could not reach the relay (Redis): {exc}")
            return redirect("fleet:server_detail", pk=server.pk)
        request.session[ENROLL_SESSION_KEY.format(server.pk)] = crypto.encrypt(agent_url)
        messages.warning(
            request, "Credentials rotated. The old ones no longer work: update the agent."
        )
        return redirect("fleet:server_enroll", pk=server.pk)


class AgentUpgradeView(StaffViewMixin, View):
    """Upgrade one server's agent, or every outdated one in rolling batches (no SSH)."""

    permission_required = "fleet.change_server"
    http_method_names = ["post"]

    def post(self, request, pk=None):
        from apps.operations import services as ops

        if pk is not None:
            targets, batch = [get_scoped_or_404(request, Server, pk=pk)], 0
        else:
            targets = [
                s for s in scoped(request, Server).filter(is_enabled=True) if s.agent_outdated
            ]
            try:
                batch = max(1, min(50, int(request.POST.get("batch_size") or 2)))
            except ValueError:
                batch = 2
        try:
            job, skipped = ops.upgrade_agents(request, targets, batch)
        except ops.JobError as exc:
            messages.error(request, str(exc))
            if pk is not None:
                return redirect("fleet:server_detail", pk=pk)
            if request.POST.get("back") == "system":
                return redirect("system")
            return redirect(reverse("fleet:dashboard") + "?kind=server")
        for server, reason in skipped:
            messages.warning(request, f"Skipped {server.name}: {reason}")
        messages.success(
            request, f"Upgrading {job.commands.count()} agent(s) to {job.args['ref']}."
        )
        return redirect("operations:job_detail", pk=job.pk)
