from datetime import datetime, timedelta

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.utils import timezone

from apps.devices.models import Machine, MachineKind


class Environment(models.TextChoices):
    PRODUCTION = "production", "Production"
    STAGING = "staging", "Staging"
    DEVELOPMENT = "development", "Development"


class Health(models.TextChoices):
    PENDING = "pending", "Awaiting agent"
    ONLINE = "online", "Online"
    LATE = "late", "Late"
    OFFLINE = "offline", "Offline"
    DISABLED = "disabled", "Disabled"


class ServerGroup(models.Model):
    """Free-form grouping (e.g. `api`, `workers`, `client-x`) — the Ansible inventory idea."""

    account = models.ForeignKey("tenants.Account", on_delete=models.CASCADE, related_name="+")
    name = models.SlugField(max_length=60)
    description = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["account", "name"],
                name="servergroup_name_per_account",
                violation_error_message="A group with this name already exists.",
            ),
        ]

    def __str__(self):
        return self.name


class Server(Machine):
    """A Linux server running the agent. Name, account and last-seen live on Machine."""

    KIND = MachineKind.SERVER

    machine_ptr = models.OneToOneField(
        Machine,
        on_delete=models.CASCADE,
        parent_link=True,
        primary_key=True,
        db_column="id",  # the id it had before the base table existed
        related_name="server",
    )
    environment = models.CharField(
        max_length=20, choices=Environment.choices, default=Environment.PRODUCTION
    )
    groups = models.ManyToManyField(ServerGroup, blank=True, related_name="servers")
    description = models.CharField(max_length=200, blank=True)
    is_enabled = models.BooleanField(
        default=True, help_text="Disabled servers get no commands and raise no alerts."
    )

    # When this server alerts, in percent. Empty: the install's ALERT_*_PERCENT.
    cpu_alert_percent = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(100)]
    )
    memory_alert_percent = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(100)]
    )
    disk_alert_percent = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(100)]
    )

    # Pushed to the agent in every heartbeat response, so changing them here retunes the
    # agent within one cycle — no SSH needed.
    report_interval = models.PositiveIntegerField(
        # Each heartbeat is ~2 relay (Redis) commands; 120 s keeps a server near 65K/month.
        default=120,
        validators=[MinValueValidator(5), MaxValueValidator(3600)],
        help_text="Seconds between metric reports.",
    )
    command_poll_interval = models.PositiveIntegerField(
        default=5,
        validators=[MinValueValidator(2), MaxValueValidator(300)],
        help_text="Seconds between checks for queued commands.",
    )

    # Only the SHA-256 of the agent token is stored. The token is 256 bits of randomness,
    # so a fast hash is sufficient (no dictionary to attack) and lookup stays one index hit.
    token_hash = models.CharField(max_length=64, unique=True, editable=False)
    # Salt for this server's message-signing key (see agent_api/signing.py). Blank only
    # for servers enrolled before signing existed: their traffic is unsigned (legacy).
    signing_salt = models.CharField(max_length=32, blank=True, editable=False)
    token_prefix = models.CharField(max_length=8, editable=False)

    # Reported by the agent.
    platform = models.CharField(max_length=255, blank=True)
    agent_version = models.CharField(max_length=32, blank=True)
    cpu_count = models.PositiveIntegerField(null=True, blank=True)
    memory_total = models.BigIntegerField(null=True, blank=True)
    uptime_seconds = models.BigIntegerField(null=True, blank=True)
    remote_addr = models.GenericIPAddressField(null=True, blank=True)
    # Browser SSH terminal: what to fill in next time (never a password or key).
    ssh_host = models.CharField(max_length=255, blank=True)
    ssh_port = models.PositiveIntegerField(default=22)
    ssh_user = models.CharField(max_length=64, blank=True)
    capabilities = models.JSONField(default=dict, blank=True)
    services = models.JSONField(default=list, blank=True)
    disks = models.JSONField(default=list, blank=True)
    # Containers, top processes, temperatures, GPUs from the latest heartbeat (agent 2.2+).
    inventory = models.JSONField(default=dict, blank=True)

    # Agent 2.5+: {swap, io, failed, updates, smart, security_since}. The rarely changing
    # ones arrive hourly or when they change; a report without them keeps the last.
    health_facts = models.JSONField(default=dict, blank=True)
    # {ports, known_ports, firewall, failed}: Owners and Admins only (sign-ins: ServerLogin).
    security_facts = models.JSONField(default=dict, blank=True)
    # Failed systemd services nobody wants to hear about.
    ignored_units = models.JSONField(default=list, blank=True)
    alert_new_ports = models.BooleanField(default=False)
    alert_new_logins = models.BooleanField(default=False)

    # Latest snapshot, denormalised so the dashboard is one query with no subqueries.
    cpu_percent = models.FloatField(null=True, blank=True)
    memory_percent = models.FloatField(null=True, blank=True)
    disk_percent = models.FloatField(null=True, blank=True)
    # When the fullest disk is predicted to reach 100 % (apps/alerts/forecast.py), or None.
    disk_full_at = models.DateTimeField(null=True, blank=True)
    load_1 = models.FloatField(null=True, blank=True)
    net_rx_bps = models.FloatField(null=True, blank=True)
    net_tx_bps = models.FloatField(null=True, blank=True)

    # The health the sweep last acted on. Display uses `health` (computed); this field only
    # exists so offline alerts fire on the transition, not on every sweep.
    last_health = models.CharField(max_length=20, choices=Health.choices, default=Health.PENDING)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.CheckConstraint(
                condition=Q(report_interval__gte=5, report_interval__lte=3600),
                name="server_report_interval_range",
            ),
            models.CheckConstraint(
                condition=Q(command_poll_interval__gte=2, command_poll_interval__lte=300),
                name="server_poll_interval_range",
            ),
        ]

    # -- health -----------------------------------------------------------------------

    def health_at(self, now: datetime) -> str:
        if not self.is_enabled:
            return Health.DISABLED
        if self.last_seen_at is None:
            return Health.PENDING
        age = (now - self.last_seen_at).total_seconds()
        grace = settings.MONITOR_GRACE_SECONDS
        if age <= self.report_interval * settings.MONITOR_LATE_AFTER_INTERVALS + grace:
            return Health.ONLINE
        if age <= self.offline_after_seconds + grace:
            return Health.LATE
        return Health.OFFLINE

    @property
    def offline_after_seconds(self) -> int:
        """Silence that counts as offline. By default 3 missed reports, but at least 3
        minutes so a hiccup on a fast interval isn't an outage, and at most 6 reports."""
        if settings.MONITOR_OFFLINE_AFTER_INTERVALS > 0:
            return self.report_interval * settings.MONITOR_OFFLINE_AFTER_INTERVALS
        return min(6 * self.report_interval, max(3 * self.report_interval, 180))

    # -- alert limits -----------------------------------------------------------------

    @property
    def cpu_limit(self) -> float:
        return self.cpu_alert_percent or settings.ALERT_CPU_PERCENT

    @property
    def memory_limit(self) -> float:
        return self.memory_alert_percent or settings.ALERT_MEMORY_PERCENT

    @property
    def disk_limit(self) -> float:
        return self.disk_alert_percent or settings.ALERT_DISK_PERCENT

    @property
    def memory_used(self) -> int | None:
        """Bytes in use, from the percentage and the total the agent reported."""
        if self.memory_total and self.memory_percent is not None:
            return round(self.memory_total * self.memory_percent / 100)
        return None

    @property
    def fullest_disk_free(self) -> int | None:
        """Free bytes on the fullest mount (the one disk_percent is about)."""
        disks = [d for d in self.disks or [] if isinstance(d, dict) and d.get("total")]
        if not disks:
            return None
        d = max(disks, key=lambda d: d.get("percent") or 0)
        return (
            max(0, int(d["total"]) - int(d.get("used") or 0)) if d.get("used") is not None else None
        )

    @property
    def health(self) -> str:
        return self.health_at(timezone.now())

    @property
    def health_label(self) -> str:
        return Health(self.health).label

    @property
    def actions(self) -> list[dict]:
        return list(self.capabilities.get("actions", []))

    @property
    def action_names(self) -> set[str]:
        return {a.get("name") for a in self.actions}

    @property
    def log_names(self) -> list[str]:
        return list(self.capabilities.get("logs", []))

    @property
    def journal_services(self) -> list[str]:
        """Declared systemd services, whose journals can be followed (agent 2.2+)."""
        return [s["name"] for s in self.services if s.get("kind") == "systemd"]

    @property
    def agent_outdated(self) -> bool:
        from .agentdist import agent_version

        latest = agent_version()
        return bool(self.agent_version and latest and self.agent_version != latest)

    @property
    def can_remote_upgrade(self) -> bool:
        return bool(self.signing_salt) and "remote_upgrade" in (
            self.capabilities.get("features") or []
        )

    @property
    def can_follow_logs(self) -> bool:
        return "log_follow" in (self.capabilities.get("features") or [])

    def _supports(self, feature: str) -> bool:
        return feature in (self.capabilities.get("features") or [])

    @property
    def can_search_logs(self) -> bool:
        return self._supports("log_search")

    @property
    def can_watch_logs(self) -> bool:
        return self._supports("log_watch") and bool(self.log_names and self.signing_salt)

    @property
    def can_control_containers(self) -> bool:
        return self._supports("container_control")

    @property
    def supports_health(self) -> bool:
        """Agent 2.5+ (whether or not root's helper is on)."""
        return self._supports("health")

    @property
    def health_helper_on(self) -> bool:
        return self._supports("health_helper")

    @property
    def security_on(self) -> bool:
        return self._supports("security")

    @property
    def container_names(self) -> list[str]:
        """Named containers, whose logs can be read. Podman's come without a name here."""
        return [c["name"] for c in (self.inventory or {}).get("containers", []) if c.get("image")]

    @property
    def updates(self) -> dict | None:
        return self.health_facts.get("updates") or None

    @property
    def failed_units(self) -> list[str]:
        """Failed services worth showing: not ignored, and not a declared one, which has its
        own row and alert."""
        declared = {str(s.get("name")) for s in self.services}
        skip = declared | set(self.ignored_units)
        return [u for u in self.health_facts.get("failed") or [] if u not in skip]

    @property
    def restartable_services(self) -> list[str]:
        return [s["name"] for s in self.services if s.get("restartable")]

    @property
    def shell_enabled(self) -> bool:
        return bool(self.capabilities.get("shell"))

    @property
    def apps(self) -> list[dict]:
        """Git projects this server's agent can deploy (agent 2.4+), with the commit each
        has checked out."""
        return list(self.capabilities.get("apps") or [])

    @property
    def supports_deploy(self) -> bool:
        return "deploy" in (self.capabilities.get("features") or [])

    def app(self, name: str) -> dict | None:
        return next((a for a in self.apps if a.get("name") == name), None)

    @property
    def supports_tasks(self) -> bool:
        """Agent 2.3+ knows server tasks (whether or not any are turned on)."""
        return "tasks" in (self.capabilities.get("features") or [])

    @property
    def tasks_enabled(self) -> list[str]:
        return list(self.capabilities.get("tasks") or [])

    @property
    def package_manager(self) -> str:
        return self.capabilities.get("package_manager") or ""

    @property
    def reboot_required(self) -> bool:
        return bool(self.capabilities.get("reboot_required"))


class ServerLogin(models.Model):
    """One SSH sign-in, reported by servers that opted in (`smctl security on`). Personal
    data: for Owners and Admins only, and deleted after SERVER_LOGIN_DAYS."""

    server = models.ForeignKey(Server, on_delete=models.CASCADE, related_name="logins")
    at = models.DateTimeField()
    user = models.CharField(max_length=64)
    address = models.CharField(max_length=45)
    method = models.CharField(max_length=30, blank=True)

    class Meta:
        ordering = ["-at"]
        constraints = [
            # The agent repeats the last day's: the same one is stored once.
            models.UniqueConstraint(
                fields=["server", "at", "user", "address"], name="server_login_once"
            )
        ]

    def __str__(self):
        return f"{self.user} on {self.server_id} @ {self.at:%Y-%m-%d %H:%M}"


class LogRule(models.Model):
    """Alert when a line appears too often in a declared log. The agent counts."""

    MAX_PER_SERVER = 20

    server = models.ForeignKey(Server, on_delete=models.CASCADE, related_name="log_rules")
    log = models.CharField(max_length=100)
    text = models.CharField("lines containing", max_length=200)
    threshold = models.PositiveIntegerField(
        "times", default=20, validators=[MinValueValidator(1), MaxValueValidator(1_000_000)]
    )
    minutes = models.PositiveIntegerField(
        "in minutes", default=5, validators=[MinValueValidator(1), MaxValueValidator(1440)]
    )
    last_count = models.PositiveIntegerField(null=True, blank=True)
    last_sample = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["log", "text"]

    def __str__(self):
        return f"“{self.text}” in {self.log}"


class MetricSample(models.Model):
    """One heartbeat's numbers. Pruned after MONITOR_METRIC_RETENTION_DAYS."""

    server = models.ForeignKey(Server, on_delete=models.CASCADE, related_name="samples")
    # Receipt time on main, not the agent's clock: a skewed agent must not reorder history.
    recorded_at = models.DateTimeField(default=timezone.now)
    cpu_percent = models.FloatField()
    memory_percent = models.FloatField()
    disk_percent = models.FloatField()
    load_1 = models.FloatField(null=True)
    net_rx_bps = models.FloatField(null=True)
    net_tx_bps = models.FloatField(null=True)

    class Meta:
        ordering = ["-recorded_at"]
        indexes = [
            # Chart and CPU-average queries: WHERE server_id = ? ORDER BY recorded_at DESC.
            models.Index(fields=["server", "-recorded_at"], name="sample_server_time"),
            # Retention prune: WHERE recorded_at < ?.
            models.Index(fields=["recorded_at"], name="sample_time"),
        ]

    def __str__(self):
        return f"{self.server_id} @ {self.recorded_at:%Y-%m-%d %H:%M:%S}"

    @classmethod
    def retention_cutoff(cls) -> datetime:
        return timezone.now() - timedelta(days=settings.MONITOR_METRIC_RETENTION_DAYS)


class MetricRollup(models.Model):
    """One server-hour of samples (UTC hours), kept ROLLUP_RETENTION_DAYS for long charts and
    forecasts. `disks` is the per-mount use at the end of the hour ({mount: percent})."""

    server = models.ForeignKey(Server, on_delete=models.CASCADE, related_name="rollups")
    hour = models.DateTimeField()
    samples = models.PositiveIntegerField()
    cpu_avg = models.FloatField()
    cpu_max = models.FloatField()
    memory_avg = models.FloatField()
    memory_max = models.FloatField()
    disk_avg = models.FloatField()
    disk_max = models.FloatField()
    load_avg = models.FloatField(null=True)
    net_rx_avg = models.FloatField(null=True)
    net_tx_avg = models.FloatField(null=True)
    disks = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-hour"]
        constraints = [
            models.UniqueConstraint(fields=["server", "hour"], name="rollup_one_per_server_hour")
        ]
        indexes = [models.Index(fields=["hour"], name="rollup_hour")]

    def __str__(self):
        return f"{self.server_id} @ {self.hour:%Y-%m-%d %H}:00"
