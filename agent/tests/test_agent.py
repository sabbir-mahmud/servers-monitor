import json
import sys
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server_monitor_agent as sma  # noqa: E402


def write_config(tmp_path, body=""):
    path = tmp_path / "agent.toml"
    path.write_text(
        textwrap.dedent("""
        [main]
        redis_url = "rediss://sm-srv1:tok@relay.test:6379"
    """)
        + textwrap.dedent(body)
    )
    return path


@pytest.fixture
def cfg(tmp_path):
    log = tmp_path / "app.log"
    log.write_text("".join(f"line {i}\n" for i in range(5000)))
    return sma.load_config(
        write_config(
            tmp_path,
            f'''
        [services.nginx]
        kind = "systemd"
        restartable = true
        [services.cache]
        kind = "systemd"
        [logs]
        app = "{log}"
        [actions.deploy]
        command = ["echo", "deployed"]
        timeout = 5
    ''',
        )
    )


def test_requires_tls_unless_opted_out(tmp_path):
    p = tmp_path / "a.toml"
    p.write_text('[main]\nredis_url = "redis://sm-abc:pw@localhost:6379"\n')
    with pytest.raises(sma.ConfigError, match="rediss"):
        sma.load_config(p)
    p.write_text('[main]\nredis_url = "redis://sm-abc:pw@localhost:6379"\nallow_insecure = true\n')
    cfg = sma.load_config(p)
    assert cfg.server_id == "abc" and cfg.report_interval == 120


def test_server_id_comes_from_the_relay_username(tmp_path):
    p = tmp_path / "a.toml"
    p.write_text('[main]\nredis_url = "rediss://default:pw@relay.test:6379"\n')
    with pytest.raises(sma.ConfigError, match="server's id"):
        sma.load_config(p)


def test_builtin_names_cannot_be_shadowed(tmp_path):
    with pytest.raises(sma.ConfigError, match="reserved"):
        sma.load_config(write_config(tmp_path, '[actions.shell]\ncommand = ["sh"]\n'))


def test_unknown_action_rejected(cfg):
    with pytest.raises(sma.Rejected):
        sma.plan_command(cfg, "rm_everything", {})


def test_shell_disabled_by_default(cfg):
    with pytest.raises(sma.Rejected, match="disabled"):
        sma.plan_command(cfg, "shell", {"command": "id"})


def test_tail_only_declared_logs(cfg):
    with pytest.raises(sma.Rejected):
        sma.plan_command(cfg, "tail_log", {"name": "/etc/shadow"})
    with pytest.raises(sma.Rejected):
        sma.plan_command(cfg, "tail_log", {"name": "../app"})


def test_tail_returns_last_lines_and_caps(cfg):
    out = sma.plan_command(cfg, "tail_log", {"name": "app", "lines": 3}).inline_output
    assert out == "line 4997\nline 4998\nline 4999\n"
    out = sma.plan_command(cfg, "tail_log", {"name": "app", "lines": 10**6}).inline_output
    assert len(out.splitlines()) == sma.MAX_TAIL_LINES


def test_restart_only_restartable(cfg, monkeypatch):
    monkeypatch.setattr(sma.os, "geteuid", lambda: 1000)
    plan = sma.plan_command(cfg, "restart_service", {"name": "nginx"})
    assert plan.argv == ["sudo", "-n", "systemctl", "restart", "nginx"]
    with pytest.raises(sma.Rejected):
        sma.plan_command(cfg, "restart_service", {"name": "cache"})


def test_custom_action_args_are_ignored(cfg):
    # Arguments from main can never change a declared action's argv.
    plan = sma.plan_command(cfg, "deploy", {"command": "; rm -rf /"})
    assert plan.argv == ["echo", "deployed"]


class FakeRelay:
    def __init__(self):
        self.sent = []

    def send(self, message):
        self.sent.append(message)


def test_executor_runs_and_reports(cfg):
    relay = FakeRelay()
    sma.Executor(cfg, relay)._run("c1", "deploy", {})
    final = relay.sent[-1]
    assert final["t"] == "res" and final["id"] == "c1"
    assert final["status"] == "succeeded" and final["exit_code"] == 0
    assert "deployed" in "".join(m["output"] for m in relay.sent)


def test_executor_timeout_kills_process(tmp_path):
    cfg = sma.load_config(
        write_config(tmp_path, '[actions.slow]\ncommand = ["sleep", "30"]\ntimeout = 1\n')
    )
    relay = FakeRelay()
    sma.Executor(cfg, relay)._run("c2", "slow", {})
    assert relay.sent[-1]["status"] == "failed" and "timeout" in relay.sent[-1]["output"]


def test_executor_cancel_stops_a_running_command(tmp_path):
    import threading

    cfg = sma.load_config(
        write_config(tmp_path, '[actions.slow]\ncommand = ["sleep", "30"]\ntimeout = 60\n')
    )
    relay = FakeRelay()
    ex = sma.Executor(cfg, relay)
    threading.Timer(0.5, ex.cancel, args=("c9",)).start()
    ex._run("c9", "slow", {})
    assert relay.sent[-1]["status"] == "failed" and "cancelled" in relay.sent[-1]["output"]


def test_executor_reports_rejection(cfg):
    relay = FakeRelay()
    sma.Executor(cfg, relay)._run("c3", "nope", {})
    assert relay.sent[-1]["status"] == "failed"
    assert "rejected by agent" in relay.sent[-1]["output"]


def test_agent_handles_relay_messages(cfg, monkeypatch):
    import time

    agent = sma.Agent(cfg)
    relay, submitted = FakeRelay(), []
    agent.relay = relay
    monkeypatch.setattr(agent.executor, "submit", submitted.append)
    agent.handle({"t": "cmd", "id": "old", "action": "deploy", "exp": time.time() - 1})
    assert submitted == [] and relay.sent == []  # expired while offline: never runs
    agent.handle({"t": "cmd", "id": "new", "action": "deploy", "exp": time.time() + 60})
    assert [c["id"] for c in submitted] == ["new"] and relay.sent == [{"t": "ack", "id": "new"}]
    agent.handle({"t": "cfg", "report_interval": 300})
    assert agent.report_interval == 300
    agent.handle({"t": "cancel", "id": "new"})
    assert agent.executor._is_cancelled("new")


def test_agent_code_runs_on_python_311():
    """Servers run their system Python (Debian 12 = 3.11). Guard against newer syntax."""
    import ast

    for name in ("server_monitor_agent.py", "smctl.py"):
        source = (Path(__file__).resolve().parents[1] / name).read_text()
        ast.parse(source, feature_version=(3, 11))


def test_report_shape_matches_main_schema(cfg):
    collector = sma.Collector(cfg)
    collector._refresh_in_background = lambda: None
    report = collector.report()
    json.dumps(report)
    assert set(report) == {
        "agent_version",
        "host",
        "metrics",
        "disks",
        "services",
        "capabilities",
        "inventory",
        "health",
    }
    assert report["capabilities"]["logs"] == ["app"]
    assert 0 <= report["metrics"]["memory_percent"] <= 100


def test_containers_from_cgroup_files_without_docker(cfg, tmp_path, monkeypatch):
    cid = "ab" * 32
    scope = tmp_path / f"docker-{cid}.scope"
    scope.mkdir()
    (scope / "cpu.stat").write_text("usage_usec 1000000\nuser_usec 1\n")
    (scope / "memory.current").write_text(str(64 * 2**20))
    monkeypatch.setattr(sma, "CGROUP_GLOBS", (str(tmp_path / "docker-*.scope"),))
    clock = iter([100.0, 102.0])
    monkeypatch.setattr(sma.time, "monotonic", lambda: next(clock))
    col = sma.Collector(cfg)
    (first,) = col.containers()
    assert first == {"id": cid[:12], "name": cid[:12], "image": "", "state": "running", "cpu": None,
                     "memory": 64 * 2**20}  # fmt: skip
    (scope / "cpu.stat").write_text("usage_usec 2000000\n")  # 1 CPU-second over 2 s
    assert col.containers()[0]["cpu"] == 50.0


def test_temperatures_and_processes(cfg, monkeypatch):
    from types import SimpleNamespace as NS

    monkeypatch.setattr(sma.psutil, "sensors_temperatures", lambda: {
        "coretemp": [NS(label="Package id 0", current=71.0, high=80.0, critical=100.0),
                     NS(label="Core 0", current=0.0, high=None, critical=None)]}, raising=False)  # fmt: skip
    col = sma.Collector(cfg)
    assert col.temperatures() == [{"sensor": "coretemp Package id 0", "current": 71.0, "high": 80.0,
                                   "critical": 100.0}]  # fmt: skip
    procs = col.processes()
    assert (
        procs["count"] > 0
        and len(procs["cpu"]) <= 10
        and {"pid", "name", "cpu", "rss"} <= set(procs["cpu"][0])
    )


def test_inventory_can_be_turned_off(tmp_path):
    cfg = sma.load_config(write_config(tmp_path, "[agent]\ninventory = false\n"))
    assert sma.Collector(cfg).report()["inventory"] == {}


def test_heartbeat_carries_its_send_time(cfg, monkeypatch):
    # The dashboard skips heartbeats that waited in the relay while it was down.
    agent = sma.Agent(cfg)
    agent.relay = relay = FakeRelay()
    monkeypatch.setattr(agent.collector, "report", lambda: {"agent_version": sma.VERSION})
    before = int(sma.time.time())
    assert agent.heartbeat()
    assert before <= relay.sent[-1]["at"] <= int(sma.time.time())


def test_server_tasks_run_only_when_enabled_and_through_sudo(cfg, monkeypatch):
    with pytest.raises(sma.Rejected, match="off on this server"):
        sma.plan_command(cfg, "_task", {"task": "reboot"})
    cfg.tasks = ["reboot", "upgrade"]
    monkeypatch.setattr(sma.os, "geteuid", lambda: 999)
    plan = sma.plan_command(cfg, "_task", {"task": "upgrade"})
    assert plan.argv == ["sudo", "-n", sma.SMCTL_BIN, "task", "upgrade"]
    assert plan.timeout == sma.TASKS["upgrade"]
    with pytest.raises(sma.Rejected, match="unknown"):
        sma.plan_command(cfg, "_task", {"task": "upgrade; rm -rf /"})


def test_tasks_config_is_validated(tmp_path):
    base = 'main.redis_url = "rediss://sm-srv1:tok@relay.test:6379"\n'
    path = tmp_path / "a.toml"
    path.write_text(base + 'tasks.enabled = ["updates", "reboot"]\n')
    assert sma.load_config(path).tasks == ["reboot", "updates"]
    path.write_text(base + 'tasks.enabled = ["format_disk"]\n')
    with pytest.raises(sma.ConfigError):
        sma.load_config(path)
