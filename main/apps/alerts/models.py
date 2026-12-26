import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.fields import EncryptedTextField


class AlertKind(models.TextChoices):
    OFFLINE = "offline", "Server offline"
    CPU = "cpu", "High CPU"
    MEMORY = "memory", "High memory"
    DISK = "disk", "Disk filling up"
    SERVICE = "service", "Service down"
    APP_DOWN = "app_down", "Application down"
    CERT = "cert", "Certificate expiring"
    DISK_FORECAST = "disk_forecast", "Disk will fill up"
    DOMAIN = "domain", "Domain expiring"
    CONTAINER = "container", "Container stopped"
    TEMPERATURE = "temperature", "Running hot"
    RESTART = "restart", "Server restarted"
    UPDATES = "updates", "Security updates waiting"
    DISK_HEALTH = "disk_health", "Disk failing"
    INODES = "inodes", "Running out of files"
    UNIT_FAILED = "unit_failed", "Service failed"
    CONTAINER_LOOP = "container_loop", "Container keeps restarting"
    LOG_PATTERN = "log_pattern", "Log pattern"
    NEW_PORT = "new_port", "New open port"
    NEW_LOGIN = "new_login", "New SSH sign-in"
    # Devices (computers and phones)
    DEVICE_OFFLINE = "device_offline", "Device not reporting"
    BATTERY = "battery", "Battery low"
    SOS = "sos", "SOS"
    TAMPER = "tamper", "Protection removed"


class Severity(models.TextChoices):
    WARNING = "warning", "Warning"
    CRITICAL = "critical", "Critical"


class Alert(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid7, editable=False)
    # Copied from the server or monitor when the alert opens: routing and listing filter
    # on it without a join, and a channel only ever hears about its own account.
    account = models.ForeignKey("tenants.Account", on_delete=models.CASCADE, related_name="+")
    # Exactly one of these is set: server alerts come from heartbeats, monitor alerts from
    # application health checks, device alerts from check-ins and the sweep.
    server = models.ForeignKey(
        "fleet.Server", null=True, blank=True, on_delete=models.CASCADE, related_name="alerts"
    )
    monitor = models.ForeignKey(
        "monitors.Monitor", null=True, blank=True, on_delete=models.CASCADE, related_name="alerts"
    )
    device = models.ForeignKey(
        "devices.Device", null=True, blank=True, on_delete=models.CASCADE, related_name="alerts"
    )
    kind = models.CharField(max_length=20, choices=AlertKind.choices)
    # Distinguishes several open alerts of one kind on one server (the service name).
    subject = models.CharField(max_length=100, blank=True, default="")
    severity = models.CharField(max_length=10, choices=Severity.choices)
    message = models.CharField(max_length=300)
    value = models.FloatField(null=True, blank=True)
    # Something that happened rather than a condition (the agent was uninstalled): created already
    # resolved, announced once, never "resolved" or reminded.
    is_event = models.BooleanField(default=False)
    opened_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    acknowledged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    acknowledged_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-opened_at"]
        constraints = [
            # The dedupe rule lives in the database: two concurrent heartbeats cannot open
            # the same alert twice.
            models.UniqueConstraint(
                fields=["server", "kind", "subject"],
                condition=Q(resolved_at__isnull=True),
                name="alert_one_open_per_subject",
            ),
            models.UniqueConstraint(
                fields=["monitor", "kind"],
                condition=Q(resolved_at__isnull=True, monitor__isnull=False),
                name="alert_one_open_per_monitor_kind",
            ),
            models.UniqueConstraint(
                fields=["device", "kind", "subject"],
                condition=Q(resolved_at__isnull=True, device__isnull=False),
                name="alert_one_open_per_device_subject",
            ),
            models.CheckConstraint(
                condition=(
                    Q(server__isnull=False, monitor__isnull=True, device__isnull=True)
                    | Q(server__isnull=True, monitor__isnull=False, device__isnull=True)
                    | Q(server__isnull=True, monitor__isnull=True, device__isnull=False)
                ),
                name="alert_exactly_one_source",
            ),
        ]
        indexes = [
            models.Index(
                fields=["server"],
                condition=Q(resolved_at__isnull=True),
                name="alert_open_by_server",
            ),
            models.Index(fields=["account", "-opened_at"], name="alert_account_opened"),
        ]

    def __str__(self):
        source = self.server or self.monitor or self.device
        return f"{source} {self.get_kind_display()} {self.subject}".strip()

    @property
    def is_open(self) -> bool:
        return self.resolved_at is None

    @property
    def message_without_location(self) -> str:
        """For people who may not see where someone is: an SOS message carries coordinates."""
        if self.kind != AlertKind.SOS or self.device is None:
            return self.message
        who = self.device.person.name if self.device.person_id else self.device.name
        return f"SOS from {who}. An owner or admin can see where."


SEVERITY_RANK = {Severity.WARNING: 1, Severity.CRITICAL: 2}


class ChannelKind(models.TextChoices):
    TELEGRAM = "telegram", "Telegram"
    WEBHOOK = "webhook", "Webhook (Slack, Discord, Teams)"
    EMAIL = "email", "Email"
    NTFY = "ntfy", "ntfy"
    GOTIFY = "gotify", "Gotify"
    PUSHOVER = "pushover", "Pushover"
    PAGERDUTY = "pagerduty", "PagerDuty"
    SLACK = "slack", "Slack"
    DISCORD = "discord", "Discord"
    WEBPUSH = "webpush", "Browser push"


class Channel(models.Model):
    """Where alert notifications go, and which alerts. Sent by the relay process from a
    database outbox (see delivery.py): retried on failure, never sent twice."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid7, editable=False)
    account = models.ForeignKey("tenants.Account", on_delete=models.CASCADE, related_name="+")
    name = models.CharField(max_length=80)
    kind = models.CharField(max_length=10, choices=ChannelKind.choices)
    is_enabled = models.BooleanField(default=True)

    # Telegram: a bot from @BotFather and the chat (person or group) it writes to.
    # The token and the webhook URL are secrets (whoever has them can post as you), so
    # they're encrypted at rest.
    telegram_token = EncryptedTextField(blank=True)
    telegram_chat_id = models.CharField(max_length=40, blank=True)
    webhook_url = EncryptedTextField(blank=True)
    # Every other kind (apps/alerts/channels.py): its settings as encrypted JSON.
    config = EncryptedTextField(blank=True, default="")

    # Routing rules.
    min_severity = models.CharField(
        max_length=10, choices=Severity.choices, default=Severity.WARNING
    )
    environments = models.JSONField(
        default=list, blank=True, help_text="Server environments to include; empty = all."
    )
    include_servers = models.BooleanField(default=True)
    include_apps = models.BooleanField(default=True)
    include_devices = models.BooleanField(default=True)
    weekly_report = models.BooleanField(default=False)
    last_report_at = models.DateTimeField(null=True, blank=True, editable=False)
    notify_resolved = models.BooleanField(default=True)
    repeat_minutes = models.PositiveIntegerField(
        default=0,
        help_text="Re-send while an alert stays open and unacknowledged. 0 = never.",
    )

    last_delivery_at = models.DateTimeField(null=True, blank=True)
    last_delivery_ok = models.BooleanField(null=True)
    last_error = models.CharField(max_length=300, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.CheckConstraint(
                condition=Q(repeat_minutes__lte=1440), name="channel_repeat_at_most_a_day"
            ),
            models.UniqueConstraint(
                fields=["account", "name"],
                name="channel_name_per_account",
                violation_error_message="A channel with this name already exists.",
            ),
        ]

    def __str__(self):
        return self.name

    @property
    def settings(self) -> dict:
        import json

        try:
            return json.loads(self.config or "{}")
        except ValueError:
            return {}

    @property
    def target_display(self) -> str:
        """Where it sends, without leaking the secret part."""
        from .channels import KINDS

        if self.kind in KINDS:
            return KINDS[self.kind].display(self.settings)
        if self.kind == ChannelKind.TELEGRAM:
            return f"chat {self.telegram_chat_id}" if self.telegram_chat_id else "no chat yet"
        from urllib.parse import urlsplit

        return urlsplit(self.webhook_url).hostname or "—"

    def matches(self, alert: Alert) -> bool:
        if alert.account_id != self.account_id:
            return False  # never tell one account about another's alerts
        if SEVERITY_RANK.get(alert.severity, 0) < SEVERITY_RANK.get(self.min_severity, 0):
            return False
        if alert.server_id and not self.include_servers:
            return False
        if alert.monitor_id and not self.include_apps:
            return False
        if alert.device_id:
            return self.include_devices  # devices have no environment
        if self.environments:
            server = alert.server if alert.server_id else getattr(alert.monitor, "server", None)
            # Apps not linked to a server have no environment; they always pass.
            if server is not None and server.environment not in self.environments:
                return False
        return True


class DeliveryEvent(models.TextChoices):
    OPENED = "opened", "Opened"
    RESOLVED = "resolved", "Resolved"
    REPEAT = "repeat", "Reminder"
    TEST = "test", "Test"
    SYSTEM = "system", "System"
    REPORT = "report", "Weekly report"


class Delivery(models.Model):
    """One notification to one channel; also the outbox's memory of what was sent."""

    account_path = "channel__account"

    id = models.UUIDField(primary_key=True, default=uuid.uuid7, editable=False)
    channel = models.ForeignKey(Channel, on_delete=models.CASCADE, related_name="deliveries")
    alert = models.ForeignKey(
        Alert, null=True, blank=True, on_delete=models.CASCADE, related_name="deliveries"
    )
    event = models.CharField(max_length=10, choices=DeliveryEvent.choices)
    ok = models.BooleanField(default=False)
    attempts = models.PositiveSmallIntegerField(default=0)
    error = models.CharField(max_length=300, blank=True)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            # Opened/resolved go out at most once per channel, even with two relay processes.
            models.UniqueConstraint(
                fields=["alert", "channel", "event"],
                condition=Q(event__in=["opened", "resolved"]),
                name="delivery_once_per_alert_channel_event",
            ),
        ]
        indexes = [models.Index(fields=["channel", "-created_at"], name="delivery_channel_recent")]

    def __str__(self):
        return f"{self.channel} {self.event} {'ok' if self.ok else 'failed'}"


class MaintenanceWindow(models.Model):
    """While active, alerts on covered servers/apps are still recorded but nobody is
    notified. Muting a server also mutes the applications linked to it."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid7, editable=False)
    account = models.ForeignKey("tenants.Account", on_delete=models.CASCADE, related_name="+")
    title = models.CharField(max_length=120)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    all_targets = models.BooleanField(
        default=False, help_text="Mute everything in this account: every server and application."
    )
    servers = models.ManyToManyField("fleet.Server", blank=True, related_name="maintenance")
    monitors = models.ManyToManyField("monitors.Monitor", blank=True, related_name="maintenance")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-starts_at"]
        constraints = [
            models.CheckConstraint(
                condition=Q(ends_at__gt=models.F("starts_at")), name="maintenance_ends_after_start"
            ),
        ]
        indexes = [models.Index(fields=["ends_at", "starts_at"], name="maintenance_time")]

    def __str__(self):
        return self.title

    @property
    def state(self) -> str:
        from django.utils import timezone

        now = timezone.now()
        return "upcoming" if now < self.starts_at else "active" if now < self.ends_at else "ended"
