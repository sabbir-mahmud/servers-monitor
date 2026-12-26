"""The sidebar: which links the current account and role get, in which section, and which
one is active. Worked out here rather than in the template so it can be tested: every page
has at most one active link, and nobody is offered a page they can't open."""

from dataclasses import dataclass, field

from django.urls import reverse


@dataclass
class Item:
    label: str
    icon: str
    url: str
    active: bool = False  # this page, or one inside it
    count: int = 0
    tone: str = ""  # "" is a plain count; critical, warning and info need a look
    count_text: str = ""  # what the count means, for tooltips and screen readers

    @property
    def shown_count(self) -> str:
        return "99+" if self.count > 99 else str(self.count or "")


@dataclass
class Section:
    label: str
    items: list[Item] = field(default_factory=list)


def _badge(problems: int, problem_text: str, total: int = 0, tone: str = "critical") -> dict:
    """Problems when there are any, otherwise the plain total."""
    if problems:
        return {"count": problems, "tone": tone, "count_text": problem_text}
    return {"count": total or 0}


def _where(request) -> str:
    """Which sidebar entry the current page belongs to."""
    match = getattr(request, "resolver_match", None)
    if match is None:
        return ""
    app, name = match.app_name, match.url_name or ""
    solo, lists_devices = request.account.kind == "solo", request.account.lists_devices
    if name == "account_2fa":
        return "settings"
    if app == "devices":
        return "devices" if lists_devices else "people"
    if app == "fleet":
        return "devices" if lists_devices and request.GET.get("kind") == "device" else "servers"
    if app == "tenants":
        return "people" if name == "people" or "person" in name else name
    if app == "operations":
        if "ssh" in name:  # developers open it from Servers
            return "servers" if solo else "terminal"
        return "automations"
    if app == "alerts":
        if "maintenance" in name:
            return "maintenance"
        return "notifications" if "channel" in name else "alerts"
    return app or name  # monitors, automations, users, audit; system


def build(request, counts: dict) -> list[Section]:
    account, user = request.account, request.user
    if account is None:
        return []
    here, can, has, n = _where(request), user.has_perm, account.has, counts.get
    solo, family = account.kind == "solo", account.kind == "family"

    def link(key, label, icon, url_name, query="", **badge):
        return Item(label, icon, reverse(url_name) + query, active=here == key, **badge)

    people, machines, alerting, team, manage = [], [], [], [], []

    if has("people") and can("tenants.view_person"):
        # The point of a family account, so first there; in a company, below Members.
        people.append(link("people", account.people_label, "users", "tenants:people",
                           **_badge(n("people_attention"), "need a look", n("people"))))  # fmt: skip

    if has("servers") and can("fleet.view_server"):
        machines.append(link("servers", "Servers", "server", "fleet:dashboard", "?kind=server",
                             **_badge(n("servers_offline"), "offline", n("servers"))))  # fmt: skip
    if account.lists_devices and can("devices.view_device"):
        machines.append(link("devices", "Devices", "laptop", "fleet:dashboard", "?kind=device",
                             **_badge(0, "", n("devices"))))  # fmt: skip
    if has("monitors") and can("monitors.view_monitor"):
        machines.append(link("monitors", "Applications", "globe", "monitors:list",
                             **_badge(n("apps_down"), "down", n("apps"))))  # fmt: skip
    if has("operations") and can("automations.view_automation"):
        machines.append(link("automations", "Automations", "zap", "automations:list",
                             **_badge(n("runs_waiting"), "waiting for approval", tone="warning")))  # fmt: skip
    if has("operations") and can("operations.run_shell") and not solo:
        machines.append(link("terminal", "Terminal", "terminal", "operations:ssh"))

    if can("alerts.view_alert"):
        alerting.append(link("alerts", "Alerts", "bell", "alerts:list",
                             **_badge(n("alerts"), "open")))  # fmt: skip
    if has("maintenance") and can("alerts.view_maintenancewindow"):
        alerting.append(link("maintenance", "Maintenance", "wrench", "alerts:maintenance",
                             **_badge(n("maintenance"), "active now", tone="info")))  # fmt: skip
    if can("alerts.view_channel"):
        alerting.append(link("notifications", "Notifications", "send", "alerts:channels"))

    if has("team") and can("users.view_user"):
        team.append(link("users", "Members", "user", "users:list"))
    if family:
        manage, team = team, []
    else:
        team, people = team + people, []
    if can("audit.view_auditlog"):
        manage.append(link("audit", "Audit log", "shield", "audit:list"))
    manage.append(link("settings", "Settings", "settings", "settings"))
    if user.is_superuser:
        manage.append(link("system", "System", "activity", "system",
                           **_badge(int(bool(n("system_problem"))), "needs attention",
                                    tone="warning")))  # fmt: skip

    sections = [
        Section("Family", people),
        Section("Infrastructure", machines),
        Section("Alerting", alerting),
        Section("Team", team),
        Section("Account", manage),
    ]
    return [s for s in sections if s.items]
