"""Servers plan, phases 1 and 2: per-disk and per-server alerts, offline timing, restarts,
load and network history."""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.alerts.maintenance import quick_mute
from apps.alerts.models import Alert, AlertKind, Severity
from apps.alerts.services import short_subject
from apps.fleet import rollups, services
from apps.fleet.models import Health, MetricRollup, MetricSample, Server
from apps.operations.models import Command, Job

from .conftest import acme, make_server, report

pytestmark = pytest.mark.django_db


def disks(**percents):
    rows = [{"mount": m, "total": 100, "used": p, "percent": p} for m, p in percents.items()]
    return report(metrics={"disk_percent": max(percents.values())}, disks=rows)


def open_disks():
    return set(
        Alert.objects.filter(kind=AlertKind.DISK, resolved_at=None).values_list(
            "subject", flat=True
        )
    )


def test_each_full_disk_has_its_own_alert(agent):
    agent.heartbeat(disks(**{"/": 95.0, "/var": 50.0}))
    assert open_disks() == {"/"}
    agent.heartbeat(disks(**{"/": 95.0, "/var": 92.0}))  # hidden behind "/" before
    assert open_disks() == {"/", "/var"}
    assert Alert.objects.get(subject="/var").message == "/var at 92% on web-01"
    agent.heartbeat(disks(**{"/": 95.0, "/var": 40.0}))
    assert open_disks() == {"/"}
    agent.heartbeat(disks(**{"/var": 40.0}))  # unmounted: nothing left to recover
    assert open_disks() == set()


def test_long_mounts_keep_separate_subjects():
    a, b = "/mnt/" + "x" * 150 + "a", "/mnt/" + "x" * 150 + "b"
    assert len(short_subject(a)) <= 100 and short_subject(a) != short_subject(b)


def test_disk_alert_open_during_the_upgrade_is_renamed_not_repeated(agent):
    old = Alert.objects.create(account=acme(), server=agent.server, kind=AlertKind.DISK,
                               severity=Severity.WARNING, message="Disk at 93%", value=93)  # fmt: skip
    agent.heartbeat(disks(**{"/": 30.0, "/data": 93.0}))
    assert Alert.objects.filter(kind=AlertKind.DISK).count() == 1
    old.refresh_from_db()
    assert old.subject == "/data" and old.is_open


def test_a_server_can_have_its_own_limits(agent):
    Server.objects.update(memory_alert_percent=97)
    for _ in range(3):
        agent.heartbeat(report(metrics={"memory_percent": 92.0}))
    assert not Alert.objects.filter(kind=AlertKind.MEMORY).exists()
    Server.objects.update(memory_alert_percent=None)
    agent.heartbeat(report(metrics={"memory_percent": 92.0}))
    assert Alert.objects.filter(kind=AlertKind.MEMORY, resolved_at=None).exists()


def test_one_memory_spike_is_not_an_alert(agent):
    for percent in (40.0, 40.0, 96.0):
        agent.heartbeat(report(metrics={"memory_percent": percent}))
    assert not Alert.objects.filter(kind=AlertKind.MEMORY).exists()


def test_limits_are_set_on_the_edit_page(client, admin_user):
    server, _ = make_server("db-01", memory_percent=92.0)
    client.force_login(admin_user)
    url = reverse("fleet:server_update", args=[server.pk])
    page = client.get(url).content.decode()
    assert "Alert limits" in page and 'placeholder="90"' in page
    data = {
        "name": "db-01",
        "environment": "production",
        "report_interval": 120,
        "is_enabled": "on",
    }
    assert client.post(url, {**data, "memory_alert_percent": 0}).status_code == 200  # refused
    assert client.post(url, {**data, "memory_alert_percent": 97}).status_code == 302
    server.refresh_from_db()
    assert server.memory_limit == 97 and server.cpu_limit == 90
    # The list's bar follows it: amber at 92, not red.
    page = client.get(reverse("fleet:dashboard") + "?kind=server").content.decode()
    assert "meter-critical" not in page and "meter-warning" in page
    assert "Alert limits" not in client.get(reverse("fleet:server_create")).content.decode()


@pytest.mark.parametrize(
    "interval,seconds", [(5, 30), (30, 180), (60, 180), (120, 360), (3600, 10800)]
)
def test_offline_after(settings, interval, seconds):
    server, _ = make_server(report_interval=interval)
    assert server.offline_after_seconds == seconds
    server.last_seen_at = timezone.now()
    for age, health in ((seconds + 5, Health.LATE), (seconds + 15, Health.OFFLINE)):
        assert server.health_at(server.last_seen_at + timedelta(seconds=age)) == health
    settings.MONITOR_OFFLINE_AFTER_INTERVALS = 6  # an install's own choice wins
    assert server.offline_after_seconds == 6 * interval


# ---------------------------------------------------------------------------- restarts


def up(seconds):
    return report(host={"uptime_seconds": seconds})


def restarts():
    return Alert.objects.filter(kind=AlertKind.RESTART)


def test_a_restart_is_said_once(agent):
    agent.heartbeat(up(50_000))
    agent.heartbeat(up(50_120))
    assert not restarts().exists()
    agent.heartbeat(up(40))
    agent.heartbeat(up(160))
    alert = restarts().get()
    assert alert.is_event and not alert.is_open and "restarted" in alert.message


def test_a_restart_during_a_long_silence_is_noticed(agent):
    agent.heartbeat(up(3600))
    Server.objects.update(last_seen_at=timezone.now() - timedelta(days=3))
    agent.heartbeat(up(2 * 86400))  # longer than before, yet a newer boot
    assert restarts().count() == 1


def test_a_report_held_up_in_the_relay_is_not_a_restart(agent):
    agent.heartbeat(up(3600))
    agent.heartbeat(up(3600))
    assert not restarts().exists()


@pytest.mark.parametrize("action,args", [
    ("_task", {"task": "reboot"}), ("shell", {"command": "sudo reboot", "script": "Patch"}),
])  # fmt: skip
def test_a_restart_from_here_is_quiet(agent, action, args):
    agent.heartbeat(up(3600))
    job = Job.objects.create(account=acme(), action=action, args=args)
    Command.objects.create(job=job, server=agent.server, action=action, args=args, timeout_seconds=60,
                           deliver_by=timezone.now(), delivered_at=timezone.now() - timedelta(minutes=2))  # fmt: skip
    agent.heartbeat(up(20))
    assert not restarts().exists()


def test_a_restart_during_maintenance_is_quiet(agent, admin_user):
    agent.heartbeat(up(3600))
    quick_mute(admin_user, 60, server=agent.server)
    agent.heartbeat(up(20))
    assert not restarts().exists()


# ----------------------------------------------------------------------------- history


def test_load_and_network_are_charted_and_kept(client, viewer):
    server, _ = make_server(cpu_count=4)
    now = timezone.now()
    for minutes in (200, 199, 5):
        MetricSample.objects.create(server=server, recorded_at=now - timedelta(minutes=minutes), cpu_percent=1,
                                    memory_percent=1, disk_percent=1, load_1=1.25, net_rx_bps=2048, net_tx_bps=None)  # fmt: skip
    day = services.chart_series(server, "24h")
    assert day["load"][-1][1] == 1.25 and day["net_in"][-1][1] == 2048 and day["net_out"] == []
    assert day["load_max"] == 4 and day["net_max"] == 2048
    rollups.build_hourly()
    kept = MetricRollup.objects.first()
    assert kept.net_rx_avg == 2048 and kept.net_tx_avg is None
    assert services.chart_series(server, "7d")["net_in"]
    client.force_login(viewer)
    page = client.get(reverse("fleet:server_detail", args=[server.pk])).content.decode()
    assert "Network in" in page and "2.0 KB/s" in page and "1.25" in page


def test_restart_needed_shows_on_the_list_and_gpus_have_a_table(client, viewer):
    gpu = {"name": "RTX 4090", "util": 71.0, "mem_used": 2**30, "mem_total": 2**34, "temp": 60.0}
    server, _ = make_server(capabilities={"reboot_required": True}, inventory={"gpus": [gpu]})
    client.force_login(viewer)
    assert (
        "Restart needed" in client.get(reverse("fleet:dashboard") + "?kind=server").content.decode()
    )
    page = client.get(reverse("fleet:server_detail", args=[server.pk])).content.decode()
    assert ">GPUs<" in page and "71%" in page and ">Temperatures<" not in page
