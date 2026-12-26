"""The dashboard's side of the relay: one small process, `manage.py relay`.

- Receiver thread: BLPOPs every enabled server's inbox, every paired device's (computers
  and phones) and the devices' pairing inbox while a code is out, and applies heartbeats,
  acks, command output, device check-ins and pairing requests. One blocking call covers
  the whole fleet.
- Scheduler thread: re-sends commands Redis couldn't take at queue time (an outbox), runs
  the offline/expiry sweep every 15 s and prunes old metrics hourly. These are DB-only and
  cost no Redis commands while nothing is queued.
- Checker thread: application health checks (plain HTTPS from this machine, no Redis).
- Notify thread: sends alert notifications from the database outbox (Telegram, webhooks).

It replaces Celery + beat. Run exactly one per dashboard.
"""

import ipaddress
import json
import logging
import re
import threading
import time
from collections import deque

import redis
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import close_old_connections
from django.db.models import Q
from django.utils import timezone

from apps.alerts import delivery, forecast
from apps.alerts import services as alert_services
from apps.alerts.services import sweep
from apps.automations import services as automations
from apps.core import backup
from apps.devices import activity as device_activity
from apps.devices import blocklist as device_blocklist
from apps.devices import geoip as device_geoip
from apps.devices import services as device_services
from apps.devices.models import COMPUTERS, PHONES, Device
from apps.devices.services import prune_locations
from apps.devices.services import prune_samples as prune_device_samples
from apps.fleet import rollups
from apps.fleet.models import Server
from apps.fleet.services import (
    ingest_report,
    log_rule_specs,
    prune_logins,
    prune_samples,
    receive_log_counts,
)
from apps.monitors.checker import Checker, prune_checks
from apps.operations import services as ops
from apps.operations.models import CommandStatus

from . import relay, signing, usage
from .schema import PayloadError, clean_report, clean_result

logger = logging.getLogger(__name__)

STOP_AGENT_STATUSES = {CommandStatus.LOST, CommandStatus.CANCELLED, CommandStatus.EXPIRED}


def _address(report: dict) -> str | None:
    raw = ((report.get("host") or {}).get("address") or "") if isinstance(report, dict) else ""
    try:
        return str(ipaddress.ip_address(str(raw)))
    except ValueError:
        return None


class RateLimiter:
    """Per-server token bucket: a burst of `capacity` messages, refilled at `rate`/s.
    Enough for streamed output from several commands; a flooding agent just loses the
    excess instead of filling the database (and your Redis bill)."""

    def __init__(self, capacity: int = 120, rate: float = 2.0):
        self.capacity, self.rate = capacity, rate
        self.buckets: dict[str, tuple[float, float]] = {}
        self.warned: dict[str, float] = {}

    def allow(self, server_id: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        tokens, last = self.buckets.get(server_id, (self.capacity, now))
        tokens = min(self.capacity, tokens + (now - last) * self.rate)
        if tokens < 1:
            self.buckets[server_id] = (tokens, now)
            if now - self.warned.get(server_id, -1e9) > 60:
                self.warned[server_id] = now
                logger.warning("Server %s is over its message budget; dropping messages", server_id)
            return False
        self.buckets[server_id] = (tokens - 1, now)
        return True


def _heartbeat_too_soon(server: Server) -> bool:
    """At most one stored heartbeat per half interval (5 s floor), however fast it sends."""
    if server.last_seen_at is None:
        return False
    gap = (timezone.now() - server.last_seen_at).total_seconds()
    return gap < max(5, server.report_interval / 2)


# How far an agent's clock may lag ours before its heartbeats look stale.
CLOCK_SKEW_SECONDS = 60
# Log a stale-heartbeat warning at most this often per server.
STALE_WARN_EVERY = 600
_stale_warned: dict[str, float] = {}


def _heartbeat_stale(server: Server, message: dict) -> bool:
    """True for a heartbeat that sat in the relay too long to count, e.g. a backlog left
    while this process was down. Taking it as fresh would mark a dead server online and
    show old numbers as current. Agents before `at` existed send none: always accepted."""
    sent_at = message.get("at")
    if isinstance(sent_at, bool) or not isinstance(sent_at, int | float):
        return False
    age = time.time() - sent_at
    limit = (
        server.report_interval * settings.MONITOR_LATE_AFTER_INTERVALS
        + settings.MONITOR_GRACE_SECONDS
        + CLOCK_SKEW_SECONDS
    )
    if age <= limit:
        return False
    now, key = time.monotonic(), str(server.pk)
    if now - _stale_warned.get(key, -1e9) > STALE_WARN_EVERY:
        _stale_warned[key] = now
        logger.warning(
            "Skipping heartbeats from %s sent %ds ago (backlog from relay downtime, or the "
            "server's clock is behind: check NTP)",
            server.name,
            int(age),
        )
    return True


def handle(server: Server, message: dict) -> None:
    """Apply one message from `server`'s agent. Never raises on bad input: one confused
    agent must not stop the receiver for the whole fleet."""
    kind = message.get("t")
    usage.count_agent_message(kind)
    if not signing.verify_from_server(server, message):
        # Forged (written by someone with Redis access but not this server's key) or
        # corrupted. Either way: not from the agent, so it changes nothing.
        logger.warning("Rejected unsigned or forged %r message for %s", kind, server.name)
        return
    try:
        if kind == "hb":
            if (
                not server.is_enabled
                or _heartbeat_stale(server, message)
                or _heartbeat_too_soon(server)
            ):
                return
            raw = message.get("report")
            ingest_report(server, clean_report(raw), _address(raw))
            cfg = {**(_probe_config(server, raw) or {}), **_log_watch_config(server, raw)}
            if cfg or message.get("interval") != server.report_interval:
                relay.push(server, {"t": "cfg", "report_interval": server.report_interval, **cfg})
        elif kind == "ack":
            command = ops.acknowledge(server, message.get("id"))
            if command is not None and command.status in STOP_AGENT_STATUSES:
                relay.push(server, {"t": "cancel", "id": str(command.pk)})
        elif kind == "res":
            result = clean_result(message)
            command = ops.report_progress(
                server, message.get("id"), result["status"], result["output"], result["exit_code"]
            )
            # Output for a command nobody is waiting on any more: tell the agent to stop.
            if command is not None and command.status in STOP_AGENT_STATUSES:
                relay.push(server, {"t": "cancel", "id": str(command.pk)})
        elif kind == "ping":
            _job_ping(server, message)
        else:
            logger.warning("Unknown message type %r from %s", kind, server.name)
    except PayloadError as exc:
        logger.warning("Bad %s message from %s: %s", kind, server.name, exc)
    except (ValueError, TypeError, ValidationError) as exc:  # e.g. a non-UUID command id
        logger.warning("Unusable %s message from %s: %s", kind, server.name, exc)


def _probe_config(server: Server, raw: dict) -> dict | None:
    """Agents as uptime probes (3.4): store the results riding on this heartbeat, and
    return new assignments if the agent's copy is out of date (it echoes their revision,
    so assignments are only re-sent when they change or the agent restarted)."""
    from apps.monitors import checker

    features = server.capabilities.get("features") or []
    if "probes" not in features or not server.signing_salt or not isinstance(raw, dict):
        return None  # older or legacy unsigned agents never get probes
    checker.receive_probe_results(server, raw.get("probe_results"))
    assignments = checker.probe_assignments(server)
    rev = checker.assignments_rev(assignments) if assignments else ""
    if str(raw.get("probes_rev") or "") == rev:
        return None
    return {"probes": assignments, "probes_rev": rev}


def _log_watch_config(server: Server, raw) -> dict:
    """Log patterns, the same way: counts ride on the heartbeat, and patterns are sent only
    when the agent's copy is out of date."""
    if not server._supports("log_watch") or not server.signing_salt or not isinstance(raw, dict):
        return {}
    specs, rev = log_rule_specs(server)
    if str(raw.get("log_watch_rev") or "") == rev:
        if specs:
            receive_log_counts(server, raw.get("log_watch"))
        return {}
    # Patterns changed, or their log isn't declared any more: close what can't recover.
    counted = {s["id"] for s in specs}
    alert_services.evaluate_log_rules(
        server, [r for r in server.log_rules.all() if str(r.pk) in counted], {}
    )
    return {"log_watch": specs, "log_watch_rev": rev}


def _job_ping(server: Server, message: dict) -> None:
    """`smctl ping`/`smctl run` on `server`: feed its Heartbeat monitor with that name.
    Only signed messages count (a legacy unsigned agent can't vouch for its pings), and
    a server can only ping its own heartbeats."""
    from apps.monitors.checker import receive_ping
    from apps.monitors.models import Kind, Monitor

    if not server.signing_salt:
        logger.warning("Ignoring job ping from %s: legacy unsigned agent", server.name)
        return
    name, status = message.get("name"), message.get("status")
    if not isinstance(name, str) or status not in ("ok", "fail", "start"):
        raise PayloadError("ping needs a name and a status of ok, fail or start")
    exit_code = message.get("exit")
    if exit_code is not None and not isinstance(exit_code, int):
        exit_code = None
    monitor = Monitor.objects.filter(
        kind=Kind.HEARTBEAT,
        server=server,
        account_id=server.account_id,
        target=name[:253],
        is_enabled=True,
    ).first()
    if monitor is None:
        logger.info("Job ping %r from %s matches no enabled Heartbeat monitor", name, server.name)
        return
    receive_ping(monitor, status, exit_code)


def handle_device(device: Device, message: dict) -> None:
    """Apply one message from a computer or phone: {"t": "ci" | "sos", "body": "<JSON
    text>", "sig": "<hex>"}. A check-in's body is {"at": <unix time>, "report": {…}}; an
    SOS's (phones) is {"at": …, "location": {…}, "cancel": false}. The device signs the
    body text itself. After a computer's or Android phone's check-in its settings in the
    relay are brought up to date. A phone's `{"partial": true, "tamper": […]}` report only
    tells that a protection was turned off. Never raises on bad input."""
    usage.count_agent_message(message.get("t"))
    body, sig, kind = message.get("body"), message.get("sig"), message.get("t")
    if kind not in ("ci", "sos") or not isinstance(body, str):
        logger.warning("Unknown message from device %s", device.name)
        return
    if not signing.verify_from_device(device, body, sig):
        logger.warning("Rejected unsigned or forged %s for device %s", kind, device.name)
        return
    try:
        data = json.loads(body)
    except ValueError:
        return
    if kind == "sos":
        if isinstance(data, dict) and device.platform in PHONES:
            device_services.sos(device, data)
        return
    report = data.get("report") if isinstance(data, dict) else None
    if not isinstance(report, dict) or _check_in_stale(device, data.get("at")):
        return
    recent = (
        device.last_seen_at
        and device.last_seen_at != device.paired_at  # the first check-in right after pairing
        and (timezone.now() - device.last_seen_at).total_seconds() < 30
    )
    partial = report.get("partial") is True  # a phone telling at once: protection turned off
    if "bye" in report or partial or not recent:  # at most one stored check-in per 30 s
        try:
            device_services.checkin(device, report, None)
        except (ValueError, TypeError, ValidationError) as exc:
            logger.warning("Unusable check-in from device %s: %s", device.name, exc)
            return
    if "bye" not in report and not partial:
        # Even for one not stored: it says which settings it has, and they may be stale.
        device_services.publish_settings(device, report)


PAIR_MAX_AGE = 10 * 60  # a pairing request older than this (relay backlog) is ignored
# Wrong codes, across all devices: the pairing logins are shared and phone codes are 6
# digits, so guessing is capped. 20 per 10 minutes makes hitting one of a few live codes before they
# expire hopeless; a legitimate typo costs nothing.
PAIR_FAILURE_LIMIT = 20
PAIR_FAILURE_WINDOW = 10 * 60
_NONCE = re.compile(r"^[0-9a-f]{16,64}$")


class FailureLimiter:
    def __init__(self, limit: int = PAIR_FAILURE_LIMIT, window: int = PAIR_FAILURE_WINDOW):
        self.limit, self.window = limit, window
        self.failures: deque[float] = deque()

    def _trim(self, now: float) -> None:
        while self.failures and now - self.failures[0] > self.window:
            self.failures.popleft()

    def blocked(self, now: float | None = None) -> bool:
        self._trim(now or time.time())
        return len(self.failures) >= self.limit

    def fail(self, now: float | None = None) -> None:
        self.failures.append(now or time.time())


pair_failures = FailureLimiter()


def handle_pairing(message: dict) -> None:
    """A device asking to pair, through a shared pairing login: {"t": "pair", "body":
    "<JSON text>"}, the body being {"at", "nonce", "code": "482913" or "K7PQ-3MXA",
    "secret": <hex key the device made>, "info": {platform, model, …}}, or for a computer
    {"preview": true, "at", "nonce", "code", "info"} to show who will see it first. The
    answer goes under the device's nonce: "paired" with its own relay login and who it's
    connected as, "preview" with the disclosure, or "error" with the reason. Never raises
    on bad input."""
    usage.count_agent_message("pair")
    body = message.get("body")
    if message.get("t") != "pair" or not isinstance(body, str) or len(body) > 8192:
        logger.warning("Unknown pairing message")
        return
    try:
        data = json.loads(body)
    except ValueError:
        return
    if not isinstance(data, dict):
        return
    nonce, at = data.get("nonce"), data.get("at")
    if not isinstance(nonce, str) or not _NONCE.match(nonce):
        return  # nowhere to answer
    if (
        isinstance(at, bool)
        or not isinstance(at, int | float)
        or abs(time.time() - at) > PAIR_MAX_AGE
    ):
        return  # sat in the relay too long: the phone has given up waiting

    def answer(payload: dict) -> None:
        try:
            relay.answer_pairing(nonce, payload)
        except relay.RelayError as exc:
            logger.warning("Could not answer a pairing device: %s", exc)

    if pair_failures.blocked():
        answer(
            {
                "state": "error",
                "message": "Too many wrong codes. Wait a few minutes, then try again.",
            }
        )
        return
    secret, info = data.get("secret"), data.get("info")
    info = info if isinstance(info, dict) else {}
    if data.get("preview") is True:
        try:
            device = device_services.preview(str(data.get("code", "")), info)
        except device_services.PairingError as exc:
            if exc.status == 404:
                pair_failures.fail()
            answer({"state": "error", "message": str(exc)})
            return
        answer({
            "state": "preview",
            "device": device_services.device_json(device),
            "disclosure": device_services.disclosure(device, info),
            # Android: whether controls can be turned on, so the app asks for their
            # permissions before pairing (and doesn't when they can't).
            "controls": device_services.phone_controls_possible(device, info),
        })  # fmt: skip
        return
    try:
        if not isinstance(secret, str) or len(bytes.fromhex(secret)) != 32:
            raise ValueError
    except ValueError:
        answer({"state": "error", "message": "Update the NexGuard app, then try again."})
        return
    try:
        device, login = device_services.pair_device(str(data.get("code", "")), info, secret)
    except device_services.PairingError as exc:
        if exc.status == 404:
            pair_failures.fail()
        answer({"state": "error", "message": str(exc)})
        return
    answer({
        "state": "paired",
        "relay": login,
        "device": device_services.device_json(device),
        "name": device_services.connected_name(device),
        "disclosure": device_services.disclosure(device, info),
        "checkin_seconds": device.checkin_seconds,
    })  # fmt: skip


def _check_in_stale(device: Device, sent_at) -> bool:
    """A check-in that sat in the relay longer than the device counts as online (a backlog
    while this process was down) would show old readings as current: skip it."""
    if isinstance(sent_at, bool) or not isinstance(sent_at, int | float):
        return True
    age = time.time() - sent_at
    return age > device.checkin_seconds * 2 + 120 + CLOCK_SKEW_SECONDS


class Bridge:
    def __init__(self, block_seconds: int | None = None):
        self.block = block_seconds or settings.RELAY_BLOCK_SECONDS
        self.stop = threading.Event()
        self.limiter = RateLimiter()

    # ---------------------------------------------------------------- receiver
    def receive_forever(self) -> None:
        backoff = 1
        while not self.stop.is_set():
            close_old_connections()
            ids = list(Server.objects.filter(is_enabled=True).values_list("pk", flat=True))
            devices = list(Device.objects.exclude(relay_salt="").values_list("pk", flat=True))
            pairing = (
                Device.objects.exclude(pairing_code_hash="")
                .filter(
                    Q(platform__in=COMPUTERS)
                    | Q(platform__in=PHONES, pairing_code_expires_at__gt=timezone.now())
                )
                .exists()
            )
            try:
                got = relay.receive(ids, self.block, devices, pairing)
                backoff = 1
            except (redis.RedisError, relay.RelayError, OSError) as exc:
                logger.warning("Relay unavailable: %s (retrying in %ss)", exc, backoff)
                self.stop.wait(backoff)
                backoff = min(backoff * 2, 60)
                continue
            if got is None:
                continue
            source, pk, message = got
            if not self.limiter.allow(pk):
                continue
            if source == "pairing":
                handle_pairing(message)
                continue
            if source == "device":
                device = (
                    Device.objects.select_related("account", "person", "created_by")
                    .filter(pk=pk)
                    .first()
                )
                if device is not None:
                    handle_device(device, message)
                continue
            server = Server.objects.filter(pk=pk).first()
            if server is not None:
                handle(server, message)

    # ---------------------------------------------------------------- scheduler
    def schedule_forever(self) -> None:
        last_sweep = last_prune = last_usage = 0.0
        while not self.stop.is_set():
            close_old_connections()
            now = time.monotonic()
            try:
                ops.dispatch_pending()
                automations.run_due()
                ops.advance_rollouts()
                automations.sync()  # settle finished runs, start the next queued one
                if now - last_sweep >= settings.MONITOR_SWEEP_SECONDS:
                    last_sweep = now
                    result = sweep()
                    if any(result.values()):
                        logger.info("Sweep: %s", result)
                if backup.snapshot_due():
                    backup.take_snapshot()
                if now - last_usage >= 60:
                    last_usage = now
                    usage.flush()
                if now - last_prune >= 3600:
                    last_prune = now
                    usage.prune()
                    prune_logins()
                    rollups.build_all()  # before the forecast, which reads them
                    forecast.update_all()
                    device_blocklist.refresh()  # at most daily; ~2 MB from ADULT_BLOCKLIST_URL
                    device_geoip.refresh_in_background()  # at most weekly; ~60 MB, own thread
                    if (
                        deleted := prune_samples()
                        + prune_checks()
                        + prune_locations()
                        + prune_device_samples()
                        + device_activity.prune()
                    ):
                        logger.info("Pruned %d samples/checks past retention", deleted)
            except Exception:  # keep scheduling even if one round hits a bug
                logger.exception("Scheduler round failed")
            relay.mark_alive()
            self.stop.wait(5)

    def notify_forever(self) -> None:
        """Alert notifications (Telegram, webhooks): outbound HTTPS, no Redis."""
        last_prune = 0.0
        while not self.stop.is_set():
            close_old_connections()
            try:
                delivery.process()
                if time.monotonic() - last_prune >= 3600:
                    last_prune = time.monotonic()
                    delivery.prune()
            except Exception:
                logger.exception("Notification round failed")
            self.stop.wait(5)

    def watchdog_forever(self) -> None:
        """Ping WATCHDOG_URL every minute (see apps/core/system.py)."""
        from apps.core.system import WATCHDOG_EVERY, ping_watchdog

        while not self.stop.is_set():
            close_old_connections()
            try:
                ping_watchdog()
            except Exception:
                logger.exception("Watchdog round failed")
            self.stop.wait(WATCHDOG_EVERY)

    def run(self) -> None:
        # Before marking ourselves alive again: was monitoring down, and for how long?
        from apps.core.system import check_downtime

        try:
            check_downtime(relay.last_alive_at())
        except Exception:
            logger.exception("Downtime check failed")
        relay.mark_alive()
        threads = [
            threading.Thread(target=self.watchdog_forever, name="watchdog", daemon=True),
            threading.Thread(target=self.notify_forever, name="notify", daemon=True),
            threading.Thread(target=self.receive_forever, name="relay-receive", daemon=True),
            threading.Thread(target=self.schedule_forever, name="relay-schedule", daemon=True),
            threading.Thread(target=Checker(self.stop).run_forever, name="app-checks", daemon=True),
        ]
        for t in threads:
            t.start()
        try:
            while not self.stop.wait(1):
                pass
        finally:
            self.stop.set()
