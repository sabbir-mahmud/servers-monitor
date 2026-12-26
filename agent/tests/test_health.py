"""Agent 2.5: health facts, container control, log search and pattern watching."""

import json
import re
import sys
import time
from collections import namedtuple
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server_monitor_agent as sma  # noqa: E402
from test_agent import FakeRelay, write_config  # noqa: E402

DOCKER = "[docker]\nnames = true\ncontrol = true\n"


@pytest.fixture
def log(tmp_path):
    path = tmp_path / "app.log"
    path.write_text(
        "".join(f"line {i} {'ERROR boom' if i % 1000 == 0 else 'ok'}\n" for i in range(5000))
    )
    return path


@pytest.fixture
def cfg(tmp_path, log):
    return sma.load_config(write_config(tmp_path, f"""
[services.web]
kind = "systemd"
unit = "nginx.service"
[logs]
app = "{log}"
"""))  # fmt: skip


@pytest.fixture
def docker_cfg(tmp_path):
    return sma.load_config(write_config(tmp_path, DOCKER))


# ------------------------------------------------------------------ slow facts


def helper_file(tmp_path, monkeypatch, facts):
    path = tmp_path / "health.json"
    path.write_text(json.dumps(facts))
    monkeypatch.setattr(sma, "HEALTH_FILE", path)
    return path


def test_slow_facts_are_sent_when_they_change_then_hourly(cfg, tmp_path, monkeypatch):
    path = helper_file(tmp_path, monkeypatch, {"updates": {"count": 3}, "surprise": 1})
    col = sma.Collector(cfg)
    monkeypatch.setattr(col, "_refresh_in_background", col.refresh_slow)
    assert col.slow_facts() == {"updates": {"count": 3}}  # only what's known
    assert col.slow_facts() is None
    col.slow_not_sent()  # the report didn't get through
    assert col.slow_facts() == {"updates": {"count": 3}}
    path.write_text(json.dumps({"updates": {"count": 0}}))
    assert col.slow_facts() == {"updates": {"count": 0}}
    col._slow_sent = (col._slow_sent[0], time.monotonic() - sma.SLOW_EVERY - 1)
    assert col.slow_facts() == {"updates": {"count": 0}}


def test_without_the_helper_smctl_is_asked_unprivileged(cfg, tmp_path, monkeypatch):
    path = helper_file(tmp_path, monkeypatch, {"smart": {"state": "ok"}})
    import os

    os.utime(path, (1, 1))  # the timer stopped long ago: not presented as current
    asked = []

    def run(argv, timeout=5.0):
        asked.append(argv)
        return 0, '{"updates": {"count": 2, "security": 1, "names": []}}'

    monkeypatch.setattr(sma, "_run", run)
    col = sma.Collector(cfg)
    col.refresh_slow()
    col.refresh_slow()
    assert asked == [[sma.SMCTL_BIN, "collect", "--print"]]  # no sudo, and once an hour
    assert col._slow == {"updates": {"count": 2, "security": 1, "names": []}}


def test_disk_speed_counts_whole_disks_once(cfg, tmp_path, monkeypatch):
    for name in ("sda", "nvme0n1", "dm-0"):
        (tmp_path / name).mkdir()
    assert sma.is_whole_disk("sda", str(tmp_path)) and sma.is_whole_disk("nvme0n1", str(tmp_path))
    assert not sma.is_whole_disk("sda1", str(tmp_path)) and not sma.is_whole_disk(
        "dm-0", str(tmp_path)
    )
    monkeypatch.setattr(sma, "is_whole_disk", lambda name: name == "sda")
    IO = namedtuple("IO", "read_bytes write_bytes")
    reads = iter(
        [{"sda": IO(0, 0), "sda1": IO(0, 0)}, {"sda": IO(2000, 4000), "sda1": IO(2000, 4000)}]
    )
    monkeypatch.setattr(sma.psutil, "disk_io_counters", lambda perdisk: next(reads))
    col = sma.Collector(cfg)
    assert col.disk_io() is None  # nothing to compare with yet
    col._last_io = (col._last_io[0] - 2, 0, 0)
    io = col.disk_io()
    assert 900 < io["read_bps"] <= 1000 and 1800 < io["write_bps"] <= 2000


def test_failed_units(cfg, monkeypatch):
    text = "backup.service loaded failed failed Nightly backup\nmnt.mount loaded failed failed x\n"
    monkeypatch.setattr(sma.shutil, "which", lambda name: "/bin/" + name)
    monkeypatch.setattr(sma, "_run", lambda argv, timeout=5.0: (0, text))
    assert sma.Collector(cfg).failed_units() == ["backup"]
    monkeypatch.setattr(sma, "_run", lambda argv, timeout=5.0: (1, "Failed to connect to bus"))
    assert sma.Collector(cfg).failed_units() is None  # unknown isn't "none failed"


# ------------------------------------------------------------------ containers


def test_container_control_is_its_own_switch(tmp_path, docker_cfg):
    (tmp_path / "seen").mkdir()
    only_seen = sma.load_config(write_config(tmp_path / "seen", "[docker]\nnames = true\n"))
    for action, args in (("restart_container", {"name": "web"}),
                         ("tail_log", {"source": "container", "name": "web"}),
                         ("tail_follow", {"source": "container", "name": "web"}),
                         ("log_search", {"source": "container", "name": "web", "query": "x"})):  # fmt: skip
        with pytest.raises(sma.Rejected, match="docker control on"):
            sma.plan_command(only_seen, action, args)
        assert sma.plan_command(docker_cfg, action, args).argv[0] == "docker"
        with pytest.raises(sma.Rejected, match="not a container name"):
            sma.plan_command(docker_cfg, action, {**args, "name": "--privileged"})
    assert "container_control" in sma.Collector(docker_cfg).capabilities()["features"]
    assert "container_control" not in sma.Collector(only_seen).capabilities()["features"]


def test_restarts_in_the_last_hour(docker_cfg, monkeypatch):
    col, counts = sma.Collector(docker_cfg), iter([4, 7, 7, 0, 1])
    cid = "a" * 64
    monkeypatch.setattr(sma, "_run", lambda argv, timeout=5.0: (0, f"{cid}\t{next(counts)}\n"))
    clock = [0.0]
    monkeypatch.setattr(sma.time, "monotonic", lambda: clock[0])
    seen = []
    for at in (0, 120, 5000, 5100, 5200):
        clock[0] = float(at)
        found = {cid[:12]: {}}
        col._count_restarts(found)
        seen.append(found[cid[:12]]["restarts"])
    # 3 restarts; an hour later forgotten; started by hand (counter back to 0); one more.
    assert seen == [0, 3, 0, 0, 1]


# ------------------------------------------------------------------ search


def test_search_finds_the_newest_lines_in_any_case(cfg):
    out = sma.plan_command(cfg, "log_search", {"name": "app", "query": "error BOOM"}).inline_output
    lines = out.splitlines()
    assert lines[0] == "line 0 ERROR boom" and lines[4] == "line 4000 ERROR boom"
    assert "5 matching lines" in out
    out = sma.plan_command(cfg, "log_search", {"name": "app", "query": "line"}).inline_output
    assert "line 4999 ok" in out and "line 4000 " not in out and "only the newest" in out
    assert "No lines contain" in sma.search_file(cfg.logs["app"], "nothing like it")
    # A query is text, never a pattern that could run away.
    assert "No lines contain" in sma.search_file(cfg.logs["app"], "(a+)+$")


def test_search_joins_lines_split_between_blocks(tmp_path):
    path = tmp_path / "big.log"
    line = b"x" * 700 + b" needle\n"
    path.write_bytes(line * 4000)  # 2.8 MB: many lines straddle the 1 MB blocks
    out = sma.search_file(str(path), "needle", limit=10_000)
    assert all(re.fullmatch(r"x{700} needle", ln) for ln in out.splitlines()[:50])
    sma.SEARCH_BYTES, keep = 1 << 30, sma.SEARCH_BYTES
    try:
        assert "4000 matching lines" in sma.search_file(str(path), "NEEDLE", limit=10_000)
    finally:
        sma.SEARCH_BYTES = keep


def test_search_stops_in_time_and_refuses_what_isnt_declared(cfg, monkeypatch):
    assert "stopped after -1 s" in sma.search_file(cfg.logs["app"], "ok", seconds=-1)
    for args in ({"name": "/etc/shadow", "query": "x"}, {"name": "app", "query": " "},
                 {"name": "app", "query": "a\nb"}, {"name": "ssh", "query": "x", "source": "journal"}):  # fmt: skip
        with pytest.raises(sma.Rejected):
            sma.plan_command(cfg, "log_search", args)


def test_journal_search_quotes_the_text(cfg):
    plan = sma.plan_command(
        cfg, "log_search", {"source": "journal", "name": "web", "query": "a.*b"}
    )
    assert plan.argv[:3] == ["journalctl", "--unit=nginx.service", r"--grep=a\.\*b"]
    assert plan.ok_codes == (0, 1)  # 1 is "no match", not a failure


def test_journal_results_are_shown_oldest_first(cfg, monkeypatch):
    script = "echo new; echo old; echo '    more of old'"
    plan = sma.Plan(argv=["/bin/sh", "-c", script], newest_first=True)
    monkeypatch.setattr(sma, "plan_command", lambda *a: plan)
    relay = FakeRelay()
    sma.Executor(cfg, relay)._run("s1", "log_search", {})
    assert relay.sent[-1]["output"] == "old\n    more of old\nnew\n"
    plan = None
    monkeypatch.undo()
    args = {"source": "journal", "name": "web", "query": "x"}
    assert "--reverse" in sma.plan_command(cfg, "log_search", args).argv


def test_searched_text_isnt_written_to_the_log(cfg, caplog):
    """It would match itself, and trip log alerts, wherever syslog is a declared log."""
    caplog.set_level("INFO")
    for args in ({"name": "app", "query": "needle"}, {"name": "gone", "filter": "needle"}):
        sma.Executor(cfg, FakeRelay())._run("s1", "log_search", args)
    assert "log_search" in caplog.text and "needle" not in caplog.text


def test_search_output_and_empty_result_from_a_command(cfg, monkeypatch):
    script = "for i in 1 2 3 4; do echo Hit $i; echo miss; done"
    for wanted, expect in (("hit", "Hit 3\nHit 4\n"), ("absent", "Nothing.\n")):
        plan = sma.Plan(argv=["/bin/sh", "-c", script], line_filter=wanted, ignore_case=True,
                        keep_lines=2, empty_output="Nothing.\n")  # fmt: skip
        monkeypatch.setattr(sma, "plan_command", lambda *a, plan=plan: plan)
        relay = FakeRelay()
        sma.Executor(cfg, relay)._run("s1", "log_search", {})
        assert relay.sent[-1]["output"] == expect and relay.sent[-1]["status"] == "succeeded"


# ------------------------------------------------------------------ patterns


def rule(**over):
    return {"id": "r1", "log": "app", "text": "error", "minutes": 5, **over}


def test_watcher_counts_only_new_lines_and_reports_the_worst_window(cfg, log):
    w = sma.LogWatcher(cfg.logs)
    w.assign([rule(), rule(id="bad", log="/etc/shadow")], "rev1")
    assert set(w.rules) == {"r1"} and w.rev == "rev1"
    w.tick(0)  # 5 old ERROR lines: not news
    assert w.take() == [{"id": "r1", "count": 0, "sample": ""}]
    with log.open("a") as fh:
        fh.write("Error one\nfine\nERROR two\nERR")
    w.tick(10)
    with log.open("a") as fh:
        fh.write("OR three\n")  # a line written in two parts counts once
    w.tick(20)
    w.tick(400)  # the burst has left the window, but it happened
    (seen,) = w.take()
    assert seen["count"] == 3 and seen["sample"] == "ERROR three"
    w.put_back([seen])
    assert w.take()[0]["count"] == 3
    assert w.take()[0]["count"] == 0


def test_watcher_follows_rotation_and_keeps_unchanged_rules(cfg, log):
    w = sma.LogWatcher(cfg.logs)
    w.assign([rule()], "1")
    w.tick(0)
    with log.open("a") as fh:
        fh.write("ERROR a\n")
    w.tick(1)
    w.assign([rule(), rule(id="r2", text="other")], "2")
    log.rename(log.with_suffix(".1"))
    log.write_text("ERROR b\n")
    w.tick(2)
    assert {r["id"]: r["count"] for r in w.take()} == {"r1": 2, "r2": 0}


def test_patterns_arrive_with_the_settings_and_ride_on_reports(cfg, monkeypatch):
    agent = sma.Agent(cfg)
    agent.relay = FakeRelay()
    monkeypatch.setattr(agent.collector, "report", lambda: {"agent_version": sma.VERSION})
    agent.handle({"t": "cfg", "report_interval": 120, "log_watch": [rule()], "log_watch_rev": "7"})
    assert agent.heartbeat()
    sent = agent.relay.sent[-1]["report"]
    assert sent["log_watch_rev"] == "7" and sent["log_watch"][0]["id"] == "r1"
