"""Validation for agent payloads. Hand-rolled (no DRF): the shapes are small and fixed, and
everything is bounded so one misbehaving agent can't bloat the servers table."""

import math

from apps.operations.server_tasks import TASKS

TASK_NAMES = set(TASKS)
MAX_APPS = 50


def _sha(value) -> str:
    value = str(value or "")
    return value if len(value) == 40 and all(c in "0123456789abcdef" for c in value) else ""


MAX_SERVICES = 100
MAX_DISKS = 32
MAX_ACTIONS = 100
MAX_LOGS = 100
SERVICE_STATES = {"up", "down", "unknown"}
FINAL_RESULT_STATES = {"running", "succeeded", "failed"}
MAX_OUTPUT_CHUNK = 64 * 1024


class PayloadError(ValueError):
    pass


def _str(value, limit: int) -> str:
    return str(value if value is not None else "")[:limit]


def _num(value, *, lo=None, hi=None, required=False, integer=False):
    if value is None:
        if required:
            raise PayloadError("missing required metric")
        return None
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise PayloadError(f"not a number: {value!r}")
    if lo is not None:
        value = max(lo, value)
    if hi is not None:
        value = min(hi, value)
    return int(value) if integer else float(value)


def _pct(value, required=True):
    return _num(value, lo=0.0, hi=100.0, required=required)


def _list(value, limit):
    return [x for x in value[:limit] if isinstance(x, dict)] if isinstance(value, list) else []


def clean_inventory(inv) -> dict:
    """Containers, top processes, temperatures and GPUs (agent 2.2+). Bounded: a heartbeat
    must stay small whatever the agent sends."""
    if not isinstance(inv, dict) or not inv:
        return {}
    procs = inv.get("processes") if isinstance(inv.get("processes"), dict) else {}

    def proc(p):
        return {"pid": _num(p.get("pid"), lo=0, integer=True), "name": _str(p.get("name"), 60),
                "user": _str(p.get("user"), 32), "cpu": _num(p.get("cpu"), lo=0, hi=100_000),
                "rss": _num(p.get("rss"), lo=0, integer=True), "cmd": _str(p.get("cmd"), 120)}  # fmt: skip

    return {
        "containers": [
            {"id": _str(c.get("id"), 12), "name": _str(c.get("name"), 80), "image": _str(c.get("image"), 120),
             "state": _str(c.get("state"), 20), "cpu": _num(c.get("cpu"), lo=0, hi=100_000),
             "memory": _num(c.get("memory"), lo=0, integer=True),
             "restarts": _num(c.get("restarts"), lo=0, hi=10**6, integer=True)}
            for c in _list(inv.get("containers"), 50)
        ],
        "processes": {"cpu": [proc(p) for p in _list(procs.get("cpu"), 10)],
                      "memory": [proc(p) for p in _list(procs.get("memory"), 10)],
                      "count": _num(procs.get("count"), lo=0, integer=True)},
        "temps": [
            {"sensor": _str(t.get("sensor"), 60), "current": _num(t.get("current"), lo=-100, hi=300),
             "high": _num(t.get("high"), lo=0, hi=300), "critical": _num(t.get("critical"), lo=0, hi=300)}
            for t in _list(inv.get("temps"), 16) if t.get("sensor")
        ],
        "gpus": [
            {"name": _str(g.get("name"), 60), "util": _pct(g.get("util"), required=False),
             "mem_used": _num(g.get("mem_used"), lo=0), "mem_total": _num(g.get("mem_total"), lo=0),
             "temp": _num(g.get("temp"), lo=-100, hi=300)}
            for g in _list(inv.get("gpus"), 8)
        ],
    }  # fmt: skip


def _size(value):
    return _num(value, lo=0, hi=2**60, integer=True)


def clean_health(raw) -> dict:
    """Swap, disk speed and failed services (agent 2.5+), in every report."""
    if not isinstance(raw, dict) or not raw:
        return {}
    swap = raw.get("swap") if isinstance(raw.get("swap"), dict) else {}
    io = raw.get("io") if isinstance(raw.get("io"), dict) else {}
    failed = raw.get("failed")
    return {
        "swap": {"total": _size(swap.get("total")), "used": _size(swap.get("used"))},
        "io": {"read_bps": _num(io.get("read_bps"), lo=0), "write_bps": _num(io.get("write_bps"), lo=0)},
        "failed": [_str(u, 200) for u in failed[:30] if isinstance(u, str) and u]
        if isinstance(failed, list) else None,
    }  # fmt: skip


def clean_slow(raw) -> dict | None:
    """Pending updates, disk health and the security view: only in some reports. None: not
    in this one."""
    if not isinstance(raw, dict):
        return None
    out: dict = {"updates": None, "smart": None, "security": None}
    if isinstance(u := raw.get("updates"), dict):
        names = u.get("names") if isinstance(u.get("names"), list) else []
        out["updates"] = {"count": _num(u.get("count"), lo=0, hi=100_000, integer=True) or 0,
                          "security": _num(u.get("security"), lo=0, hi=100_000, integer=True),
                          "names": [_str(n, 80) for n in names[:20] if isinstance(n, str)]}  # fmt: skip
    if isinstance(s := raw.get("smart"), dict):
        out["smart"] = {
            "state": s.get("state") if s.get("state") in ("ok", "missing", "none") else "none",
            "disks": [{"device": _str(d["device"], 60), "model": _str(d.get("model"), 80), "ok": d.get("ok") is True,
                       "notes": _str(d.get("notes"), 200), "temp": _num(d.get("temp"), lo=-100, hi=300)}
                      for d in _list(s.get("disks"), 32) if d.get("device")],
        }  # fmt: skip
    if isinstance(x := raw.get("security"), dict):
        wall = x.get("firewall") if isinstance(x.get("firewall"), dict) else {}
        out["security"] = {
            "ports": [{"port": _num(p.get("port"), lo=0, hi=65535, required=True, integer=True),
                       "proto": "udp" if p.get("proto") == "udp" else "tcp",
                       "process": _str(p.get("process"), 40), "public": p.get("public") is True}
                      for p in _list(x.get("ports"), 80)] if isinstance(x.get("ports"), list) else None,
            "logins": [{"at": _num(n.get("at"), lo=0, hi=2**33, required=True, integer=True),
                        "user": _str(n.get("user"), 64), "address": _str(n.get("address"), 45),
                        "method": _str(n.get("method"), 30)} for n in _list(x.get("logins"), 50)],
            "failed": _num(x.get("failed"), lo=0, hi=10**9, integer=True),
            "firewall": {"name": _str(wall.get("name"), 20),
                         "on": wall.get("on") if isinstance(wall.get("on"), bool) else None},
        }  # fmt: skip
    return out


def clean_report(data) -> dict:
    if not isinstance(data, dict):
        raise PayloadError("body must be a JSON object")
    host = data.get("host") or {}
    metrics = data.get("metrics") or {}
    caps = data.get("capabilities") or {}
    if not all(isinstance(x, dict) for x in (host, metrics, caps)):
        raise PayloadError("host, metrics and capabilities must be objects")

    services = []
    for svc in (data.get("services") or [])[:MAX_SERVICES]:
        if not isinstance(svc, dict) or not svc.get("name"):
            continue
        state = svc.get("state") if svc.get("state") in SERVICE_STATES else "unknown"
        services.append(
            {
                "name": _str(svc["name"], 100),
                "kind": _str(svc.get("kind"), 20),
                "state": state,
                "status": _str(svc.get("status"), 60),
                "version": _str(svc.get("version"), 100),
                "restartable": bool(svc.get("restartable")),
            }
        )

    disks = []
    for d in (data.get("disks") or [])[:MAX_DISKS]:
        if isinstance(d, dict) and d.get("mount"):
            disks.append(
                {
                    "mount": _str(d["mount"], 200),
                    "total": _num(d.get("total"), lo=0, integer=True),
                    "used": _num(d.get("used"), lo=0, integer=True),
                    "percent": _pct(d.get("percent"), required=False),
                    "inodes_percent": _pct(d.get("inodes_percent"), required=False),
                }
            )

    actions = []
    for a in (caps.get("actions") or [])[:MAX_ACTIONS]:
        if isinstance(a, dict) and a.get("name"):
            actions.append(
                {
                    "name": _str(a["name"], 64),
                    "description": _str(a.get("description"), 200),
                    "timeout": _num(a.get("timeout"), lo=1, hi=86400, integer=True) or 300,
                }
            )
    logs = [_str(n, 100) for n in (caps.get("logs") or [])[:MAX_LOGS] if n]

    return {
        "hostname": _str(host.get("hostname"), 255),
        "platform": _str(host.get("platform"), 255),
        "agent_version": _str(data.get("agent_version"), 32),
        "cpu_count": _num(host.get("cpu_count"), lo=0, hi=65535, integer=True),
        "memory_total": _num(host.get("memory_total"), lo=0, integer=True),
        "uptime_seconds": _num(host.get("uptime_seconds"), lo=0, integer=True),
        "cpu_percent": _pct(metrics.get("cpu_percent")),
        "memory_percent": _pct(metrics.get("memory_percent")),
        "disk_percent": _pct(metrics.get("disk_percent")),
        "load_1": _num(metrics.get("load_1"), lo=0),
        "net_rx_bps": _num(metrics.get("net_rx_bps"), lo=0),
        "net_tx_bps": _num(metrics.get("net_tx_bps"), lo=0),
        "services": services,
        "disks": disks,
        "capabilities": {
            "actions": actions,
            "logs": logs,
            "shell": bool(caps.get("shell")),
            "tasks": [t for t in (caps.get("tasks") or [])[:8] if t in TASK_NAMES],
            "package_manager": _str(caps.get("package_manager"), 16),
            "reboot_required": bool(caps.get("reboot_required")),
            "apps": [
                {
                    "name": _str(a["name"], 64),
                    "repo": _str(a.get("repo"), 300),
                    "branch": _str(a.get("branch"), 200),
                    "mode": "dashboard" if a.get("mode") == "dashboard" else "script",
                    "timeout": _num(a.get("timeout"), lo=30, hi=86400, integer=True) or 1800,
                    "sha": _sha(a.get("sha")),
                }
                for a in (caps.get("apps") or [])[:MAX_APPS]
                if isinstance(a, dict) and a.get("name")
            ],
            "features": [
                _str(f, 32) for f in (caps.get("features") or [])[:32] if isinstance(f, str)
            ],
        },
        "inventory": clean_inventory(data.get("inventory")),
        "health": clean_health(data.get("health")),
        "slow": clean_slow(data.get("slow")),
    }


def clean_result(data) -> dict:
    if not isinstance(data, dict):
        raise PayloadError("body must be a JSON object")
    status = data.get("status")
    if status not in FINAL_RESULT_STATES:
        raise PayloadError(f"status must be one of {sorted(FINAL_RESULT_STATES)}")
    output = data.get("output") or ""
    if not isinstance(output, str):
        raise PayloadError("output must be a string")
    exit_code = data.get("exit_code")
    if exit_code is not None and (isinstance(exit_code, bool) or not isinstance(exit_code, int)):
        raise PayloadError("exit_code must be an integer")
    return {"status": status, "output": output[:MAX_OUTPUT_CHUNK], "exit_code": exit_code}
