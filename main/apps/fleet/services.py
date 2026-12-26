"""Server lifecycle and heartbeat ingestion. Views and the agent API call these; they hold
the multi-model writes so every path gets the same transaction and audit behaviour."""

import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.alerts import services as alert_services
from apps.audit.services import record

from .models import Health, MetricSample, Server
from .tokens import hash_token


def _relay():
    from apps.agent_api import relay  # late: avoids an import cycle via the bridge

    return relay


def _remember_credential(server: Server, agent_url: str) -> None:
    """Store only a digest and a short display prefix of the agent's relay password."""
    from urllib.parse import unquote, urlsplit

    password = unquote(urlsplit(agent_url).password or "")
    server.token_hash, server.token_prefix = hash_token(password), password[:8]


logger = logging.getLogger(__name__)


@transaction.atomic
def create_server(request, form) -> tuple[Server, str]:
    """Save a new server and create its relay (Redis ACL) user. Returns (server, the agent's
    connection URL); the URL holds the password and is shown once, never stored."""
    server = form.save(commit=False)
    server.created_by = request.user
    server.save()  # the pk names the ACL user and its keys
    agent_url = _relay().provision(server)  # RelayError rolls the whole create back
    _remember_credential(server, agent_url)
    server.save(update_fields=["token_hash", "token_prefix", "signing_salt"])
    form.save_m2m()
    record(request, "server.create", target=server.name, server=server)
    return server, agent_url


@transaction.atomic
def rotate_token(request, server: Server) -> str:
    """Issue a new relay password; the old one stops working immediately."""
    agent_url = _relay().provision(server)
    _remember_credential(server, agent_url)
    server.save(update_fields=["token_hash", "token_prefix", "signing_salt", "updated_at"])
    record(request, "server.rotate_token", target=server.name, server=server)
    return agent_url


def server_settings_changed(server: Server, changed: list[str]) -> None:
    """Push dashboard-side changes the agent must know about right away."""
    relay = _relay()
    try:
        if "is_enabled" in changed:
            relay.set_enabled(server)
        if "report_interval" in changed and server.is_enabled:
            relay.push(server, {"t": "cfg", "report_interval": server.report_interval})
    except Exception as exc:  # the next heartbeat re-syncs the interval anyway
        logger.warning("Could not notify %s's agent of new settings: %s", server.name, exc)


def delete_server(server: Server) -> None:
    _relay().deprovision(server)
    server.delete()


def _merge_facts(server: Server, report: dict, now) -> tuple[list[dict], int]:
    """Fold agent 2.5's facts into the server (not saved here). A report without the slow
    ones keeps the last. Returns what's new and worth an alert: (ports, sign-in addresses)."""
    facts, slow = dict(report.get("health") or {}), report.get("slow")
    old = server.health_facts or {}
    features = (report.get("capabilities") or {}).get("features") or []
    if slow is None and "health" in features:
        facts.update({k: old[k] for k in ("updates", "smart") if k in old})
    elif slow:
        facts.update({k: slow[k] for k in ("updates", "smart") if slow.get(k)})
    if (facts.get("updates") or {}).get("security"):
        facts["security_since"] = old.get("security_since") or now.isoformat()
    server.health_facts = facts

    if "security" not in features:
        server.security_facts = {}  # turned off there: what we had is no longer true
        return [], 0
    found = (slow or {}).get("security")
    if not found:
        return [], 0
    known = (server.security_facts or {}).get("known_ports")
    open_now = [p for p in found["ports"] or [] if p["public"] and p["proto"] == "tcp"]
    new_ports = [p for p in open_now if known is not None and p["port"] not in known]
    server.security_facts = {
        "ports": found["ports"], "failed": found["failed"], "firewall": found["firewall"],
        # Ports ever seen open: one that closes and opens again isn't news.
        "known_ports": sorted({*(known or []), *(p["port"] for p in open_now)})[-1000:],
    }  # fmt: skip
    new_addresses = _store_logins(server, found["logins"], now)
    return (new_ports if server.alert_new_ports else [],
            new_addresses if server.alert_new_logins else 0)  # fmt: skip


def _store_logins(server: Server, logins: list[dict], now) -> int:
    """Keep the sign-ins not stored yet. Returns how many addresses signed in for the first
    time (none on the first report: everything would be new)."""
    from .models import ServerLogin

    oldest = now - timedelta(days=settings.SERVER_LOGIN_DAYS)
    rows = []
    for x in logins:
        at = datetime.fromtimestamp(x["at"], UTC)
        if oldest < at <= now + timedelta(hours=1):
            rows.append(ServerLogin(server=server, at=at, user=x["user"], address=x["address"],
                                    method=x["method"]))  # fmt: skip
    known = set(server.logins.values_list("address", flat=True).distinct())
    ServerLogin.objects.bulk_create(rows, ignore_conflicts=True)
    return len({r.address for r in rows} - known) if known else 0


def prune_logins() -> int:
    from .models import ServerLogin

    cutoff = timezone.now() - timedelta(days=settings.SERVER_LOGIN_DAYS)
    return ServerLogin.objects.filter(at__lt=cutoff).delete()[0]


def log_rule_specs(server: Server) -> tuple[list[dict], str]:
    """The patterns this agent should count, and their revision (it echoes that back)."""
    specs = [{"id": str(r.pk), "log": r.log, "text": r.text, "minutes": r.minutes}
             for r in server.log_rules.all() if r.log in server.log_names]  # fmt: skip
    if not specs:
        return [], ""
    return specs, hashlib.sha256(json.dumps(specs, sort_keys=True).encode()).hexdigest()[:16]


def receive_log_counts(server: Server, results) -> None:
    rules = {str(r.pk): r for r in server.log_rules.all()}
    counts = {}
    for x in results[: 2 * len(rules)] if isinstance(results, list) else []:
        rule = rules.get(str(x.get("id"))) if isinstance(x, dict) else None
        count = x.get("count") if rule else None
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            continue
        counts[str(rule.pk)] = rule.last_count = min(count, 2_000_000_000)
        rule.last_sample = str(x.get("sample") or "")[:200]
        rule.save(update_fields=["last_count", "last_sample"])
    alert_services.evaluate_log_rules(server, list(rules.values()), counts)


def _restarted_at(server: Server, uptime, now):
    """When it booted, if that's after its last report; None if it's the same boot."""
    if uptime is None or server.uptime_seconds is None or server.last_seen_at is None:
        return None
    booted_at = now - timedelta(seconds=uptime)
    # Uptime going back is certain. After a long silence it may have grown past the old
    # value again, so compare boot times too, loosely: a report can wait in the relay.
    slack = timedelta(seconds=max(600, 3 * server.report_interval))
    if uptime < server.uptime_seconds - 10:
        return booted_at
    was_booted_at = server.last_seen_at - timedelta(seconds=server.uptime_seconds)
    return booted_at if booted_at > was_booted_at + slack else None


def ingest_report(server: Server, report: dict, remote_addr: str | None = None) -> None:
    """Store one validated heartbeat: snapshot on the server row, a sample, alert rules."""
    now = timezone.now()
    news = _merge_facts(server, report, now)
    booted_at = _restarted_at(server, report.get("uptime_seconds"), now)
    with transaction.atomic():
        for field in (
            "hostname",
            "platform",
            "agent_version",
            "cpu_count",
            "memory_total",
            "uptime_seconds",
            "capabilities",
            "services",
            "disks",
            "inventory",
            "cpu_percent",
            "memory_percent",
            "disk_percent",
            "load_1",
            "net_rx_bps",
            "net_tx_bps",
        ):
            if field == "inventory":
                server.previous_inventory = server.inventory  # for "container stopped" alerts
            setattr(server, field, report.get(field, {}))
        server.remote_addr = remote_addr
        server.last_seen_at = now
        was = server.last_health
        server.last_health = Health.ONLINE
        server.save(
            update_fields=[
                "hostname",
                "platform",
                "agent_version",
                "cpu_count",
                "memory_total",
                "uptime_seconds",
                "capabilities",
                "services",
                "disks",
                "inventory",
                "cpu_percent",
                "memory_percent",
                "disk_percent",
                "load_1",
                "net_rx_bps",
                "net_tx_bps",
                "remote_addr",
                "last_seen_at",
                "last_health",
                "health_facts",
                "security_facts",
            ]
        )
        MetricSample.objects.create(
            server=server,
            recorded_at=now,
            cpu_percent=report["cpu_percent"],
            memory_percent=report["memory_percent"],
            disk_percent=report["disk_percent"],
            load_1=report["load_1"],
            net_rx_bps=report["net_rx_bps"],
            net_tx_bps=report["net_tx_bps"],
        )
        if server.is_enabled:
            alert_services.evaluate_report(server, back_online=was == Health.OFFLINE)
            if booted_at is not None:
                alert_services.server_restarted(server, booted_at)
            alert_services.security_news(server, *news)


def prune_samples(batch_size: int = 5000) -> int:
    """Delete samples past retention in bounded batches so no single DELETE holds locks long."""
    cutoff = MetricSample.retention_cutoff()
    total = 0
    while True:
        ids = list(
            MetricSample.objects.filter(recorded_at__lt=cutoff).values_list("pk", flat=True)[
                :batch_size
            ]
        )
        if not ids:
            return total
        total += MetricSample.objects.filter(pk__in=ids).delete()[0]


CHART_RANGES = {
    "1h": timedelta(hours=1),
    "6h": timedelta(hours=6),
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
    "90d": timedelta(days=90),
}
CHART_POINTS = 120
CHART_FIELDS = ("cpu", "memory", "disk", "load", "net_in", "net_out")
RAW_UP_TO = timedelta(hours=24)  # longer ranges read hourly rollups


def _chart_rows(server: Server, start, span):
    """(time, *CHART_FIELDS) rows: raw samples up to 24 h; beyond that, hourly rollups
    plus raw samples for the hours not rolled up yet (the current one, a fresh install)."""
    from .models import MetricRollup

    samples = MetricSample.objects.filter(server=server).order_by("recorded_at")
    fields = ("recorded_at", "cpu_percent", "memory_percent", "disk_percent", "load_1",
              "net_rx_bps", "net_tx_bps")  # fmt: skip
    if span <= RAW_UP_TO:
        return list(samples.filter(recorded_at__gte=start).values_list(*fields))
    hourly = list(
        MetricRollup.objects.filter(server=server, hour__gte=start)
        .order_by("hour")
        .values_list(
            "hour", "cpu_avg", "memory_avg", "disk_avg", "load_avg", "net_rx_avg", "net_tx_avg"
        )
    )
    raw_from = hourly[-1][0] + timedelta(hours=1) if hourly else start
    half = timedelta(minutes=30)  # plot an hour's average at its middle
    return [(hour + half, *values) for hour, *values in hourly] + list(
        samples.filter(recorded_at__gte=raw_from).values_list(*fields)
    )


def chart_series(server: Server, range_key: str) -> dict:
    """Bucket-averaged CHART_FIELDS for the range, at most CHART_POINTS per series."""
    span = CHART_RANGES.get(range_key, CHART_RANGES["1h"])
    end = timezone.now()
    start = end - span
    bucket = span.total_seconds() / CHART_POINTS
    buckets: dict[int, list] = {}
    rows = _chart_rows(server, start, span)  # oldest first
    for ts, *values in rows:
        idx = min(int((ts - start).total_seconds() // bucket), CHART_POINTS - 1)
        acc = buckets.setdefault(idx, [ts, [[] for _ in CHART_FIELDS]])
        acc[0] = ts
        for seen, value in zip(acc[1], values, strict=True):
            if value is not None:  # load and network can be missing (first report, old hours)
                seen.append(value)
    series = {name: [] for name in CHART_FIELDS}
    for idx in sorted(buckets):
        ts, columns = buckets[idx]
        for name, seen in zip(CHART_FIELDS, columns, strict=True):
            if seen:
                digits = 2 if name == "load" else 1
                series[name].append([int(ts.timestamp()), round(sum(seen) / len(seen), digits)])
    # When recording began partway through the range (a new server, or the relay was off),
    # say so: otherwise a mostly empty chart looks like lost data.
    # The first raw row, not the first bucket: a bucket is stamped with its last sample.
    data_from = rows[0][0] if rows and rows[0][0] - start > span / 20 else None
    return {
        "start": int(start.timestamp()),
        "end": int(end.timestamp()),
        "data_from": data_from,
        # The top of each chart that isn't a percentage. Load has its cores as a floor, so
        # a quiet server's line stays low; in and out share a scale to compare them.
        "load_max": max([server.cpu_count or 1, *(v for _, v in series["load"])]),
        "net_max": max([1024, *(v for k in ("net_in", "net_out") for _, v in series[k])]),
        **series,
    }


def fleet_summary(servers) -> dict:
    now = timezone.now()
    counts = {h.value: 0 for h in Health}
    for s in servers:
        counts[s.health_at(now)] += 1
    counts["total"] = len(servers)
    return counts


def log_settings_change(request, server: Server, changed: list[str]) -> None:
    if changed:
        record(request, "server.update", target=server.name, server=server, fields=changed)
        logger.info("Server %s updated: %s", server.name, ", ".join(changed))
