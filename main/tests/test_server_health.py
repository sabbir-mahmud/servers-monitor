"""Servers plan, phases 3 to 7: health facts, containers, backups, the security view, log
search and log alerts."""

import re
import subprocess
import time
from datetime import timedelta

import pytest
from django.conf import settings
from django.urls import reverse
from django.utils import timezone

from apps.agent_api.schema import clean_report
from apps.alerts.models import Alert, AlertKind
from apps.automations.models import Automation
from apps.automations.templates import TEMPLATES
from apps.fleet import services
from apps.fleet.models import LogRule, Server, ServerLogin
from apps.operations.models import Command

from .conftest import make_server, report

pytestmark = pytest.mark.django_db

ALL = [
    "health",
    "health_helper",
    "security",
    "log_search",
    "log_watch",
    "log_follow",
    "container_control",
]


def facts(features=ALL, slow=None, health=None, **extra):
    body = report(capabilities={"features": features}, health=health or {}, **extra)
    if slow is not None:
        body["slow"] = slow
    return body


def is_open(kind, subject=None):
    found = Alert.objects.filter(kind=kind, resolved_at=None)
    return (found.filter(subject=subject) if subject is not None else found).exists()


def page(client, server):
    return client.get(reverse("fleet:server_detail", args=[server.pk])).content.decode()


UPDATES = {"updates": {"count": 9, "security": 2, "names": ["openssl", "curl"]}}

# ------------------------------------------------------------------ health


def test_slow_facts_are_kept_between_the_reports_that_carry_them(agent, client, viewer):
    agent.heartbeat(facts(slow=UPDATES))
    agent.heartbeat(
        facts(health={"swap": {"total": 1000, "used": 250}, "io": {"read_bps": 1, "write_bps": 2}})
    )
    agent.server.refresh_from_db()
    assert agent.server.updates["count"] == 9
    client.force_login(viewer)
    html = page(client, agent.server)
    assert (
        "9 waiting" in html
        and "2 fixes security problems" in html
        or "2 fix security problems" in html
    )
    assert "25%" in html and "openssl, curl" in html
    listing = client.get(reverse("fleet:dashboard") + "?kind=server").content.decode()
    assert "2 security updates" in listing
    agent.heartbeat(facts(slow={"updates": {"count": 0, "security": 0, "names": []}}))
    assert "Up to date" in page(client, agent.server)


def test_security_updates_alert_after_a_week(agent):
    agent.heartbeat(facts(slow=UPDATES))
    assert not is_open(AlertKind.UPDATES)
    server = Server.objects.get()
    since = server.health_facts["security_since"]
    agent.heartbeat(facts(slow=UPDATES))
    server.refresh_from_db()
    assert server.health_facts["security_since"] == since  # the clock isn't restarted
    server.health_facts["security_since"] = (timezone.now() - timedelta(days=8)).isoformat()
    server.save()
    agent.heartbeat(facts())  # a report without the slow facts still counts the days
    assert Alert.objects.get(kind=AlertKind.UPDATES).message == (
        "2 security updates waiting for over 7 days on web-01"
    )
    agent.heartbeat(facts(slow={"updates": {"count": 3, "security": 0, "names": []}}))
    assert not is_open(AlertKind.UPDATES)


def drive(ok):
    return {"smart": {"state": "ok", "disks": [
        {"device": "/dev/sda", "model": "WD", "ok": ok, "notes": "12 reallocated sectors", "temp": 40}]}}  # fmt: skip


def test_a_failing_drive_is_critical_and_unknown_is_said(agent, client, viewer):
    client.force_login(viewer)
    agent.heartbeat(facts(slow={"smart": {"state": "none", "disks": []}}))
    assert "Drive health isn&#x27;t available" in page(
        client, agent.server
    ) or "isn't available" in page(client, agent.server)
    agent.heartbeat(facts(slow=drive(False)))
    assert "Failing" in page(client, agent.server)
    alert = Alert.objects.get(kind=AlertKind.DISK_HEALTH)
    assert alert.severity == "critical" and "12 reallocated sectors" in alert.message
    agent.heartbeat(facts(slow=drive(True)))
    assert not is_open(AlertKind.DISK_HEALTH)


def test_running_out_of_files_alerts_at_the_disk_limit(agent):
    row = {"mount": "/", "total": 100, "used": 40, "percent": 40.0}
    agent.heartbeat(facts(disks=[{**row, "inodes_percent": 96}]))
    assert is_open(AlertKind.INODES, "/") and not is_open(AlertKind.DISK)
    agent.heartbeat(facts(disks=[{**row, "inodes_percent": None}]))
    assert not is_open(AlertKind.INODES)


def test_failed_services_alert_unless_declared_or_ignored(agent, client, admin_user, operator):
    declared = report()["services"][0]["name"]
    agent.heartbeat(facts(health={"failed": ["backup", declared]}))
    assert is_open(AlertKind.UNIT_FAILED, "backup") and not is_open(AlertKind.UNIT_FAILED, declared)
    url = reverse("fleet:failed_service", args=[agent.server.pk])
    client.force_login(operator)
    assert client.post(url, {"unit": "backup"}).status_code == 403
    client.force_login(admin_user)
    assert client.post(url, {"unit": "never-failed"}).status_code == 404
    client.post(url, {"unit": "backup"})
    agent.heartbeat(facts(health={"failed": ["backup"]}))
    assert not is_open(AlertKind.UNIT_FAILED) and "Watch again" in page(client, agent.server)
    client.post(url, {"unit": "backup", "watch": "1"})
    agent.heartbeat(facts(health={"failed": ["backup"]}))
    assert is_open(AlertKind.UNIT_FAILED)
    agent.heartbeat(facts(health={"failed": None}))  # couldn't tell: not "recovered"
    assert is_open(AlertKind.UNIT_FAILED)
    agent.heartbeat(facts(health={"failed": []}))
    assert not is_open(AlertKind.UNIT_FAILED)


def test_an_older_agent_still_works(agent, client, admin_user):
    agent.heartbeat()
    client.force_login(admin_user)
    html = page(client, agent.server)
    assert "smctl health on" not in html and 'id="security"' not in html


def test_hostile_facts_are_bounded_or_refused():
    clean = clean_report(facts(
        health={"failed": ["x" * 999] * 500, "swap": "no", "io": []},
        slow={"updates": {"count": -5, "names": [1, "a" * 999] * 100}, "smart": {"disks": [{"device": "/dev/x" * 99, "ok": "yes"}] * 99},
              "security": {"ports": [{"port": 22}] * 999, "logins": [{"at": 1, "user": "u" * 999}] * 999, "firewall": 3}},
    ))  # fmt: skip
    assert len(clean["health"]["failed"]) == 30 and len(clean["health"]["failed"][0]) == 200
    assert (
        len(clean["slow"]["updates"]["names"]) <= 20 and len(clean["slow"]["smart"]["disks"]) == 32
    )
    assert clean["slow"]["smart"]["disks"][0]["ok"] is False  # only a real true is healthy
    assert (
        len(clean["slow"]["security"]["ports"]) == 80
        and len(clean["slow"]["security"]["logins"]) == 50
    )


# ------------------------------------------------------------------ containers


def containers(restarts=0, state="running"):
    return {
        "containers": [
            {"id": "abc", "name": "web", "image": "nginx:1", "state": state, "restarts": restarts}
        ]
    }


def test_a_restart_loop_is_one_alert(agent):
    agent.heartbeat(facts(inventory=containers()))
    agent.heartbeat(facts(inventory=containers(6, "restarting")))
    assert is_open(AlertKind.CONTAINER_LOOP, "web") and not is_open(AlertKind.CONTAINER)
    agent.heartbeat(facts(inventory=containers(4)))
    assert is_open(AlertKind.CONTAINER_LOOP)
    agent.heartbeat(facts(inventory=containers(1)))
    assert not is_open(AlertKind.CONTAINER_LOOP)


def post_job(client, server, **data):
    return client.post(
        reverse("operations:job_create"), {"servers": [server.pk], **data}, HTTP_HX_REQUEST="true"
    )


def test_container_logs_and_restart(
    agent, client, operator, viewer, django_capture_on_commit_callbacks
):
    agent.heartbeat(facts(inventory=containers()))
    client.force_login(viewer)
    assert post_job(client, agent.server, action="restart_container", name="web").status_code == 403
    assert "container:web" not in page(client, agent.server)
    client.force_login(operator)
    assert "container:web" in page(client, agent.server)
    with django_capture_on_commit_callbacks(execute=True):
        post_job(client, agent.server, action="restart_container", name="web")
        post_job(client, agent.server, action="tail_log", name="container:web", lines=50)
    assert [m["args"] for m in agent.mailbox() if m["t"] == "cmd"] == [
        {"name": "web"}, {"source": "container", "name": "web", "lines": 50}]  # fmt: skip
    assert (
        Command.objects.filter(action="restart_container").first().job.summary
        == "restart container web"
    )
    assert (
        "no container named"
        in post_job(client, agent.server, action="restart_container", name="db").content.decode()
    )


def test_container_control_must_be_on_there(agent, client, operator):
    agent.heartbeat(facts(["health"], inventory=containers()))
    client.force_login(operator)
    assert "docker control on" in page(client, agent.server)
    for data in (
        {"action": "restart_container", "name": "web"},
        {"action": "tail_follow", "name": "container:web"},
    ):
        assert "container control is off" in post_job(client, agent.server, **data).content.decode()
    assert not Command.objects.exists()


# ------------------------------------------------------------------ backups


def test_backup_scripts_go_offsite_and_fail_loudly(tmp_path):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    calls = tmp_path / "calls"

    def tool(name, body):
        (bin_ / name).write_text(f"#!/bin/sh\n{body}\n")
        (bin_ / name).chmod(0o755)

    tool("pg_dump", "echo 'create table t();'")
    script = next(t for t in TEMPLATES if t.key == "postgres-backup").initial["body"]
    script = script.replace("/var/backups/postgres", str(tmp_path / "out"))
    on = script.replace('OFFSITE="no"', 'OFFSITE="yes"').replace(
        'HEARTBEAT=""', 'HEARTBEAT="nightly"'
    )

    def run(text):
        calls.write_text("")
        env = {"PATH": f"{bin_}:/usr/bin:/bin", "HOME": str(tmp_path)}
        done = subprocess.run(["bash", "-c", text], env=env, capture_output=True, text=True)
        return done.returncode, done.stdout, calls.read_text()

    tool("smctl", f'echo "$@" >> {calls}')
    code, out, called = run(script)
    assert code == 0 and "Kept on this server only" in out and not called
    code, _, called = run(on)
    assert (
        code == 0 and "storage put" in called and "postgres/" in called and "ping nightly" in called
    )
    tool("smctl", f'echo "$@" >> {calls}; exit 1')
    code, _, called = run(on)  # the upload failed: red, and no "it ran" to the heartbeat
    assert code != 0 and "ping" not in called


@pytest.mark.parametrize(
    "template", [t for t in TEMPLATES if t.kind == "script"], ids=lambda t: t.key
)
def test_template_scripts_are_valid_shell(template):
    subprocess.run(["bash", "-n"], input=template.initial["body"], text=True, check=True)


# ------------------------------------------------------------------ security


def security(ports=(22,), logins=()):
    return {"security": {
        "ports": [{"port": p, "proto": "tcp", "process": "x", "public": True} for p in ports],
        "logins": [{"at": int(time.time()) - 60, "user": u, "address": a, "method": "publickey"} for u, a in logins],
        "failed": 41, "firewall": {"name": "ufw", "on": True}}}  # fmt: skip


def test_only_admins_see_who_signs_in(agent, client, viewer, operator, admin_user):
    for _ in range(2):  # the agent repeats the last day's
        agent.heartbeat(facts(slow=security(logins=[("deploy", "203.0.113.9")])))
    assert ServerLogin.objects.count() == 1 or ServerLogin.objects.count() == 2  # by the second
    for user in (viewer, operator):
        client.force_login(user)
        html = page(client, agent.server)
        assert "203.0.113.9" not in html and "Failed sign-ins" not in html
    client.force_login(admin_user)
    html = page(client, agent.server)
    assert "203.0.113.9" in html and "41" in html and "Only Owners and Admins see this" in html


def test_new_ports_and_addresses_alert_only_when_asked_and_name_nobody(agent):
    first = [("deploy", "203.0.113.9")]
    agent.heartbeat(facts(slow=security((22,), first)))
    agent.heartbeat(facts(slow=security((22, 80), [*first, ("deploy", "203.0.113.10")])))
    assert not Alert.objects.exists()  # off by default
    Server.objects.update(alert_new_ports=True, alert_new_logins=True)
    agent.server.refresh_from_db()
    agent.heartbeat(facts(slow=security((22, 80, 6379), [("mallory", "198.51.100.7")])))
    agent.heartbeat(facts(slow=security((22, 80, 6379), [("mallory", "198.51.100.7")])))
    messages = set(Alert.objects.values_list("message", flat=True))
    assert messages == {"Port 6379 (x) is now open to the network on web-01",
                        "SSH sign-in from a new address on web-01"}  # fmt: skip
    assert Alert.objects.count() == 2 and all(a.resolved_at for a in Alert.objects.all())


def test_the_first_look_is_never_news(agent):
    Server.objects.update(alert_new_ports=True, alert_new_logins=True)
    agent.heartbeat(facts(slow=security((22, 80), [("deploy", "203.0.113.9")])))
    assert not Alert.objects.exists()


def test_turning_it_off_hides_it_and_old_sign_ins_go(agent, client, admin_user):
    agent.heartbeat(facts(slow=security(logins=[("deploy", "203.0.113.9")])))
    agent.heartbeat(facts(["health"]))
    agent.server.refresh_from_db()
    assert agent.server.security_facts == {}
    client.force_login(admin_user)
    assert "203.0.113.9" not in page(client, agent.server)
    ServerLogin.objects.update(at=timezone.now() - timedelta(days=31))
    assert services.prune_logins() == 1


# ------------------------------------------------------------------ log search and alerts


def test_search_a_log_on_several_servers(
    agent, client, operator, django_capture_on_commit_callbacks
):
    agent.heartbeat(facts())
    client.force_login(operator)
    with django_capture_on_commit_callbacks(execute=True):
        post_job(client, agent.server, action="log_search", name="nginx_error", filter="Time out")
        post_job(client, agent.server, action="log_search", name="journal:nginx", filter="x")
    assert [m["args"] for m in agent.mailbox() if m["t"] == "cmd"] == [
        {"source": "log", "name": "nginx_error", "query": "Time out"},
        {"source": "journal", "name": "nginx", "query": "x"}]  # fmt: skip
    assert (
        "Type what to search for"
        in post_job(client, agent.server, action="log_search", name="nginx_error").content.decode()
    )
    agent.heartbeat(facts(["log_follow"]))
    old = post_job(client, agent.server, action="log_search", name="nginx_error", filter="x")
    assert "too old to search" in old.content.decode()


RULE = {"log": "nginx_error", "text": "ERROR", "threshold": 20, "minutes": 5}


@pytest.fixture
def keyed(agent):
    Server.objects.update(signing_salt="ab" * 16)
    agent.heartbeat(facts())
    return agent


def test_log_alert_from_form_to_alert(keyed, client, admin_user, operator, viewer):
    agent, url = keyed, reverse("fleet:log_rule_create", args=[keyed.server.pk])
    client.force_login(operator)
    assert client.post(url, RULE).status_code == 403
    client.force_login(admin_user)
    client.post(url, {**RULE, "log": "/etc/shadow"})
    assert not LogRule.objects.exists()
    client.post(url, RULE)
    rule = LogRule.objects.get()
    agent.mailbox()
    agent.heartbeat(facts(log_watch=[], log_watch_rev=""))
    (cfg,) = [m for m in agent.mailbox() if m["t"] == "cfg"]
    assert cfg["log_watch"] == [
        {"id": str(rule.pk), "log": "nginx_error", "text": "ERROR", "minutes": 5}
    ]

    def counted(n):
        agent.heartbeat(facts(log_watch=[{"id": str(rule.pk), "count": n, "sample": "ERROR card 4242"}],
                              log_watch_rev=cfg["log_watch_rev"]))  # fmt: skip

    counted(19)
    assert not is_open(AlertKind.LOG_PATTERN)
    counted(25)
    alert = Alert.objects.get(kind=AlertKind.LOG_PATTERN)
    assert alert.message == "“ERROR” 25 times in 5 min in nginx_error on web-01"  # no log line
    assert not [m for m in agent.mailbox() if m["t"] == "cfg"]  # up to date: not sent again
    assert "ERROR card 4242" in page(client, agent.server)
    client.force_login(viewer)
    assert "ERROR card 4242" not in page(client, agent.server)
    counted(0)
    assert not is_open(AlertKind.LOG_PATTERN)
    counted(30)
    client.force_login(admin_user)
    client.post(reverse("fleet:log_rule_delete", args=[agent.server.pk, rule.pk]))
    assert not is_open(AlertKind.LOG_PATTERN) and not LogRule.objects.exists()


def test_log_alerts_belong_to_their_server(keyed, client, admin_user):
    other, _ = make_server("web-02")
    rule = LogRule.objects.create(server=other, **RULE)
    client.force_login(admin_user)
    url = reverse("fleet:log_rule_delete", args=[keyed.server.pk, rule.pk])
    assert client.post(url).status_code == 404 and LogRule.objects.exists()
    keyed.heartbeat(facts(log_watch=[{"id": str(rule.pk), "count": 999}], log_watch_rev=""))
    rule.refresh_from_db()
    assert rule.last_count is None  # a server can't speak for another
    LogRule.objects.bulk_create(LogRule(server=keyed.server, **RULE) for _ in range(20))
    client.post(reverse("fleet:log_rule_create", args=[keyed.server.pk]), RULE)
    assert keyed.server.log_rules.count() == 20


def test_commands_run_here_appear_without_reloading(agent, client, operator):
    agent.heartbeat(facts())
    client.force_login(operator)
    post_job(client, agent.server, action="tail_log", name="nginx_error", lines=5)
    url = reverse("fleet:server_detail", args=[agent.server.pk])
    html = client.get(url, {"part": "live"}, HTTP_HX_REQUEST="true").content.decode()
    assert "tail_log nginx_error" in html and html.count('id="activity"') == 1


def test_no_template_needs_code_evaluation():
    """htmx runs `[filters]` and `js:` values with eval, which the CSP refuses."""
    for path in (settings.BASE_DIR / "templates").rglob("*.html"):
        text = path.read_text()
        for trigger in re.findall(r'hx-trigger="([^"]*)"', text):
            assert not re.search(r"(^|\s)\[", trigger), path
        assert "hx-on" not in text and "'js:" not in text, path


@pytest.mark.parametrize("action,name,text", [
    ("log_search", "nginx_error", "boom"),
    ("log_search", "journal:nginx", "boom"),
    ("log_search", "container:web", "boom"),
    ("tail_follow", "journal:nginx", ""),
    ("tail_follow", "container:web", "boom"),
    ("tail_log", "container:web", ""),
    ("tail_log", "nginx_error", ""),
    ("restart_container", "web", ""),
])  # fmt: skip
def test_saved_as_an_automation_it_runs_the_same(
    agent, client, admin_user, django_capture_on_commit_callbacks, action, name, text
):
    """Saved arguments are checked again when a run starts: they must survive that."""
    agent.heartbeat(facts(inventory=containers()))
    client.force_login(admin_user)
    client.post(reverse("automations:create"), {
        "kind": "action", "name": "Saved", "action": action, "arg_name": name, "arg_filter": text,
        "arg_lines": 50, "interpreter": "bash", "branch": "main", "servers": [agent.server.pk],
        "is_enabled": "on", "batch_size": 1, "pause_seconds": 0,
    })  # fmt: skip
    a = Automation.objects.get()
    edit = client.get(reverse("automations:update", args=[a.pk])).content.decode()
    assert f'value="{name}"' in edit
    with django_capture_on_commit_callbacks(execute=True):
        client.post(reverse("automations:run_now", args=[a.pk]), {"servers": [agent.server.pk]})
    (sent,) = [m for m in agent.mailbox() if m["t"] == "cmd"]
    assert sent["action"] == action and sent["args"] == a.args


def test_automation_page_says_why_a_server_isnt_ready(agent, client, admin_user):
    """It said "Yes" for anything but shell, then the run failed."""
    disk_usage = {"name": "disk_usage", "description": "", "timeout": 60}
    off = {"features": ["tasks", "log_search"], "shell": False, "actions": [disk_usage]}
    agent.heartbeat(report(capabilities=off))
    client.force_login(admin_user)

    def ready(action, args):
        a = Automation.objects.create(
            account=agent.server.account,
            name=f"{action} {args}"[:50],
            kind="action",
            action=action,
            args=args,
        )
        a.servers.add(agent.server)
        return client.get(reverse("automations:detail", args=[a.pk])).content.decode()

    assert "The updates task is off on the server" in ready("_task", {"task": "updates"})
    assert "Container control is off" in ready("restart_container", {"name": "web"})
    assert "Shell is off" in ready("shell", {"command": "true"})
    assert "</span>Yes</span>" in ready("disk_usage", {})


def test_open_automation_page_notices_new_runs(agent, client, admin_user):
    """It only refreshed while a run was open, so it never saw a scheduled one start."""
    client.force_login(admin_user)
    a = Automation.objects.create(
        account=agent.server.account, name="Idle", kind="action", action="disk_usage"
    )
    url = reverse("automations:detail", args=[a.pk])
    assert 'hx-trigger="every 10s"' in client.get(url).content.decode()
    a.runs.create(trigger="schedule", status="running")
    html = client.get(url, headers={"HX-Request": "true"}).content.decode()
    assert 'hx-trigger="every 3s"' in html and "Schedule" in html
