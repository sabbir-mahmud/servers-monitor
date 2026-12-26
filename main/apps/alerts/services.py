"""Alert rules. Threshold and service rules run inside the heartbeat transaction; offline
detection runs in the periodic sweep (a dead server sends no heartbeat to evaluate)."""

import hashlib
import logging
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.fleet.models import Health, MetricSample, Server

from .models import Alert, AlertKind, Severity

logger = logging.getLogger(__name__)

CRITICAL_PERCENT = 97.0
DOWN_STATES = {"down"}


def _open(server, open_alerts, kind, message, severity, subject="", value=None) -> None:
    existing = open_alerts.get((kind, subject))
    if existing is not None:
        if existing.value != value or existing.severity != severity:
            existing.value, existing.severity, existing.message = value, severity, message
            existing.save(update_fields=["value", "severity", "message"])
        return
    try:
        with transaction.atomic():  # savepoint: a lost race must not poison the heartbeat
            alert = Alert.objects.create(
                account_id=server.account_id,
                server=server,
                kind=kind,
                subject=subject,
                severity=severity,
                message=message[:300],
                value=value,
            )
    except IntegrityError:
        logger.info("Alert %s/%s on %s already opened concurrently", kind, subject, server)
        return
    open_alerts[(kind, subject)] = alert  # the relay's notification outbox announces it


def _resolve(open_alerts, kind, subject="") -> None:
    alert = open_alerts.pop((kind, subject), None)
    if alert is None:
        return
    alert.resolved_at = timezone.now()
    alert.save(update_fields=["resolved_at"])


def _threshold(server, open_alerts, kind, value, threshold, label, subject="") -> None:
    if value is None:
        return
    if value >= threshold:
        severity = Severity.CRITICAL if value >= CRITICAL_PERCENT else Severity.WARNING
        _open(
            server,
            open_alerts,
            kind,
            f"{label} at {value:.0f}% on {server.name}",
            severity,
            subject=subject,
            value=value,
        )
    elif value < threshold - settings.ALERT_HYSTERESIS_PERCENT:
        _resolve(open_alerts, kind, subject)


def short_subject(mount: str) -> str:
    """A mount or service as an alert subject (100 characters), still unique when it's cut."""
    if len(mount) <= 100:
        return mount
    return f"{mount[:88]}…{hashlib.sha256(mount.encode()).hexdigest()[:10]}"


def _disk_alerts(server, open_alerts) -> None:
    """One alert per mount: a disk that's always full must not hide another filling up."""
    disks = {
        d["mount"]: d["percent"]
        for d in server.disks or []
        if d.get("mount") and d.get("percent") is not None
    }
    limit = server.disk_limit
    if not disks:  # an agent that only sends the fullest disk's number
        _threshold(server, open_alerts, AlertKind.DISK, server.disk_percent, limit, "Disk")
        return
    # Opened before alerts were per mount: it was about the fullest disk. Give it that name
    # rather than closing it and announcing the same problem again.
    unnamed = open_alerts.pop((AlertKind.DISK, ""), None)
    if unnamed is not None:
        subject = short_subject(max(disks, key=disks.get))
        if (AlertKind.DISK, subject) in open_alerts:
            open_alerts[(AlertKind.DISK, "")] = unnamed
            _resolve(open_alerts, AlertKind.DISK)
        else:
            unnamed.subject = subject
            unnamed.save(update_fields=["subject"])
            open_alerts[(AlertKind.DISK, subject)] = unnamed
    for mount, percent in disks.items():
        _threshold(server, open_alerts, AlertKind.DISK, percent, limit, mount, short_subject(mount))
    _resolve_gone(open_alerts, AlertKind.DISK, {short_subject(m) for m in disks})


def _resolve_gone(open_alerts, kind, still_there: set) -> None:
    """Close alerts about things that aren't reported any more: they can't recover."""
    for k, subject in list(open_alerts):
        if k == kind and subject not in still_there:
            _resolve(open_alerts, k, subject)


def _inode_alerts(server, open_alerts) -> None:
    used = {
        d["mount"]: d["inodes_percent"]
        for d in server.disks or []
        if d.get("mount") and d.get("inodes_percent") is not None
    }
    for mount, percent in used.items():
        _threshold(server, open_alerts, AlertKind.INODES, percent, server.disk_limit,
                   f"File limit on {mount}", short_subject(mount))  # fmt: skip
    _resolve_gone(open_alerts, AlertKind.INODES, {short_subject(m) for m in used})


def _health_alerts(server, open_alerts) -> None:
    facts = server.health_facts or {}
    count = (facts.get("updates") or {}).get("security")
    since = parse_datetime(facts.get("security_since") or "")
    if count and since:
        if timezone.now() - since >= timedelta(days=settings.ALERT_SECURITY_UPDATE_DAYS):
            _open(server, open_alerts, AlertKind.UPDATES,
                  f"{count} security update{'s' if count != 1 else ''} waiting for over "
                  f"{settings.ALERT_SECURITY_UPDATE_DAYS} days on {server.name}",
                  Severity.WARNING, value=count)  # fmt: skip
    else:
        _resolve(open_alerts, AlertKind.UPDATES)

    disks = {d["device"]: d for d in (facts.get("smart") or {}).get("disks") or []}
    for device, d in disks.items():
        if d["ok"]:
            _resolve(open_alerts, AlertKind.DISK_HEALTH, device)
        else:
            detail = f" ({d['notes']})" if d.get("notes") else ""
            _open(server, open_alerts, AlertKind.DISK_HEALTH,
                  f"{device} on {server.name} is failing{detail}. Back it up and replace it",
                  Severity.CRITICAL, subject=device)  # fmt: skip
    _resolve_gone(open_alerts, AlertKind.DISK_HEALTH, set(disks))

    if facts.get("failed") is not None:  # None: the agent couldn't tell this time
        for unit in server.failed_units:
            _open(server, open_alerts, AlertKind.UNIT_FAILED, f"{unit} failed on {server.name}",
                  Severity.WARNING, subject=short_subject(unit))  # fmt: skip
        failed = {short_subject(u) for u in server.failed_units}
        _resolve_gone(open_alerts, AlertKind.UNIT_FAILED, failed)
    elif not facts:
        _resolve_gone(open_alerts, AlertKind.UNIT_FAILED, set())


def ignore_unit(server: Server, unit: str) -> None:
    """Someone chose not to hear about it: close its alert now."""
    _resolve(_open_alerts(server), AlertKind.UNIT_FAILED, short_subject(unit))


def _event(server, kind, subject, message) -> None:
    """Something that happened, said once: created already resolved."""
    Alert.objects.create(
        account_id=server.account_id, server=server, kind=kind, is_event=True,
        subject=subject[:100], severity=Severity.WARNING, message=message[:300],
        resolved_at=timezone.now(),
    )  # fmt: skip


def security_news(server: Server, new_ports: list[dict], new_addresses: int) -> None:
    """Never says who or from where: alerts are read by every role and leave by chat."""
    for p in new_ports:
        who = f" ({p['process']})" if p.get("process") else ""
        _event(server, AlertKind.NEW_PORT, f"tcp:{p['port']}",
               f"Port {p['port']}{who} is now open to the network on {server.name}")  # fmt: skip
    if new_addresses:
        _event(server, AlertKind.NEW_LOGIN, "",
               f"SSH sign-in from a new address on {server.name}")  # fmt: skip


def drop_log_rule(server: Server, rule_id) -> None:
    _resolve(_open_alerts(server), AlertKind.LOG_PATTERN, str(rule_id))


def evaluate_log_rules(server: Server, rules, counts: dict) -> None:
    """`counts`: {rule id: the most matches in one window since the last report}."""
    open_alerts = _open_alerts(server)
    for rule in rules:
        count = counts.get(str(rule.pk))
        if count is None:
            continue
        if count >= rule.threshold:
            _open(server, open_alerts, AlertKind.LOG_PATTERN,
                  f"“{rule.text}” {count} times in {rule.minutes} min in {rule.log} on {server.name}",
                  Severity.WARNING, subject=str(rule.pk), value=count)  # fmt: skip
        else:
            _resolve(open_alerts, AlertKind.LOG_PATTERN, str(rule.pk))
    _resolve_gone(open_alerts, AlertKind.LOG_PATTERN, {str(r.pk) for r in rules})


# A reboot asked for here can take this long to happen (the task waits a minute; people
# schedule them, and a server may be slow to shut down).
REBOOT_EXPECTED_WITHIN = timedelta(minutes=15)


def _reboot_was_ours(server, booted_at) -> bool:
    from apps.operations.models import Command

    for action, args in Command.objects.filter(
        server=server, action__in=["_task", "shell"],
        delivered_at__gte=booted_at - REBOOT_EXPECTED_WITHIN,
    ).values_list("action", "args"):  # fmt: skip
        if action == "_task" and args.get("task") == "reboot":
            return True
        text = str(args.get("command") or "")
        if action == "shell" and ("reboot" in text or "shutdown -r" in text):
            return True
    return False


def server_restarted(server: Server, booted_at) -> None:
    """The server came back with a newer boot time. Said once, unless we asked for it."""
    from .maintenance import coverage

    if _reboot_was_ours(server, booted_at):
        return
    if coverage(account=server.account_id).covers_server(server.pk, server.account_id):
        return  # planned work: not even afterwards
    _event(server, AlertKind.RESTART, str(int(booted_at.timestamp())),
           f"{server.name} restarted, and not from here")  # fmt: skip


def _open_alerts(server) -> dict:
    return {(a.kind, a.subject): a for a in Alert.objects.filter(server=server, resolved_at=None)}


def evaluate_report(server: Server, back_online: bool = False) -> None:
    open_alerts = _open_alerts(server)
    if back_online:
        _resolve(open_alerts, AlertKind.OFFLINE)

    recent = list(
        MetricSample.objects.filter(server=server)
        .order_by("-recorded_at")
        .values_list("cpu_percent", "memory_percent")[: settings.ALERT_CPU_SAMPLES]
    )
    # Not enough history yet means no verdict either way: one spike is not an incident.
    if len(recent) >= settings.ALERT_CPU_SAMPLES:
        cpu, memory = (sum(values) / len(recent) for values in zip(*recent, strict=True))
        _threshold(server, open_alerts, AlertKind.CPU, cpu, server.cpu_limit, "CPU")
        _threshold(server, open_alerts, AlertKind.MEMORY, memory, server.memory_limit, "Memory")
    _disk_alerts(server, open_alerts)
    _inode_alerts(server, open_alerts)
    _health_alerts(server, open_alerts)

    reported = set()
    for svc in server.services:
        name = svc["name"]
        reported.add(name)
        if svc.get("state") in DOWN_STATES:
            detail = svc.get("status") or "down"
            _open(
                server,
                open_alerts,
                AlertKind.SERVICE,
                f"{name} is {detail} on {server.name}",
                Severity.CRITICAL,
                subject=name,
            )
        elif svc.get("state") == "up":
            _resolve(open_alerts, AlertKind.SERVICE, name)
    _inventory_alerts(server, open_alerts)
    # A service removed from the agent config can no longer recover; close its alert.
    for kind, subject in list(open_alerts):
        if kind == AlertKind.SERVICE and subject not in reported:
            _resolve(open_alerts, kind, subject)


STOPPED_STATES = {"exited", "dead", "restarting"}
LOOP_RESTARTS = 5  # in an hour


def _inventory_alerts(server, open_alerts) -> None:
    inv = server.inventory or {}
    # Containers: alert when one that was running stops (an intentionally stopped container
    # was never seen running, so it stays quiet). Removing it (docker rm) resolves the alert.
    before = {
        c.get("name"): c.get("state")
        for c in (getattr(server, "previous_inventory", None) or {}).get("containers", [])
    }
    now_states = {c.get("name"): c.get("state") for c in inv.get("containers", [])}
    looping = set()
    for c in inv.get("containers", []):
        name, restarts = c.get("name"), c.get("restarts") or 0
        if restarts >= LOOP_RESTARTS:
            looping.add(name)
            _open(server, open_alerts, AlertKind.CONTAINER_LOOP,
                  f"Container {name} restarted {restarts} times in the last hour on {server.name}",
                  Severity.CRITICAL, subject=name, value=restarts)  # fmt: skip
        elif restarts < LOOP_RESTARTS - 2:
            _resolve(open_alerts, AlertKind.CONTAINER_LOOP, name)
    if "containers" in inv:
        _resolve_gone(open_alerts, AlertKind.CONTAINER_LOOP, set(now_states))
    for name, state in now_states.items():
        if name in looping:
            continue  # said once, as a loop: between two crashes it's "restarting"
        if state in STOPPED_STATES and (
            before.get(name) == "running" or (AlertKind.CONTAINER, name) in open_alerts
        ):
            _open(server, open_alerts, AlertKind.CONTAINER, f"Container {name} is {state} on {server.name}",
                  Severity.CRITICAL, subject=name)  # fmt: skip
        elif state == "running":
            _resolve(open_alerts, AlertKind.CONTAINER, name)
    for kind, subject in list(open_alerts):
        if kind == AlertKind.CONTAINER and subject not in now_states and "containers" in inv:
            _resolve(open_alerts, kind, subject)
    # Temperatures: the sensor's own high/critical marks.
    seen = set()
    for t in inv.get("temps", []):
        sensor, current, high, critical = (
            t.get("sensor"),
            t.get("current"),
            t.get("high"),
            t.get("critical"),
        )
        if not sensor or current is None:
            continue
        seen.add(sensor)
        if critical and current >= critical:
            _open(server, open_alerts, AlertKind.TEMPERATURE, f"{sensor} at {current:.0f}°C on {server.name} "
                  f"(critical {critical:.0f}°C)", Severity.CRITICAL, subject=sensor, value=current)  # fmt: skip
        elif high and current >= high:
            _open(server, open_alerts, AlertKind.TEMPERATURE, f"{sensor} at {current:.0f}°C on {server.name} "
                  f"(high {high:.0f}°C)", Severity.WARNING, subject=sensor, value=current)  # fmt: skip
        elif not high or current < high - 3:  # a few degrees of hysteresis
            _resolve(open_alerts, AlertKind.TEMPERATURE, sensor)
    for kind, subject in list(open_alerts):
        if kind == AlertKind.TEMPERATURE and subject not in seen:
            _resolve(open_alerts, kind, subject)


def resolve_all(server: Server) -> None:
    """Close every open alert (server disabled or deleted from monitoring)."""
    open_alerts = _open_alerts(server)
    for kind, subject in list(open_alerts):
        _resolve(open_alerts, kind, subject)


def sweep(now=None) -> dict:
    """Mark silent servers late/offline and open offline alerts on the transition."""
    from apps.operations.services import expire_commands

    now = now or timezone.now()
    went_offline = 0
    servers = Server.objects.filter(is_enabled=True, last_seen_at__isnull=False).only(
        "id", "name", "is_enabled", "report_interval", "last_seen_at", "last_health"
    )
    for server in servers:
        health = server.health_at(now)
        if health == server.last_health or health == Health.ONLINE:
            continue
        with transaction.atomic():
            # Conditional update: if a heartbeat landed since we read the row, it wins.
            changed = Server.objects.filter(
                pk=server.pk, last_health=server.last_health, last_seen_at=server.last_seen_at
            ).update(last_health=health)
            if changed and health == Health.OFFLINE:
                went_offline += 1
                silent = int((now - server.last_seen_at).total_seconds())
                ago = f"{silent} s" if silent < 120 else f"{silent // 60} min"
                _open(
                    server,
                    _open_alerts(server),
                    AlertKind.OFFLINE,
                    f"{server.name} has not reported for {ago}",
                    Severity.CRITICAL,
                )
    from . import device_rules, reports

    devices_silent = device_rules.sweep(now)
    reports.process(now)
    expired = expire_commands(now)
    return {"offline": went_offline, "devices_silent": devices_silent, "expired_commands": expired}
