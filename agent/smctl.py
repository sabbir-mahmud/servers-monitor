#!/usr/bin/env python3
"""
smctl: manage the Server Monitor agent on this server.

The agent dials OUT to a Redis relay (the dashboard does too); nothing ever connects in,
so no SSH, no open ports and no public dashboard are needed.
This tool edits the agent's allowlist (/etc/server-monitor-agent/agent.toml), keeps the
sudo rules it needs in step, validates every change with the agent itself, and restarts
it. The dashboard shows the result on the next heartbeat.

  sudo smctl status                         is it running and connected?
  sudo smctl doctor                         check everything, explain what's wrong
  sudo smctl detect [--apply]               find services and logs on this host
  sudo smctl list                           show what the dashboard may see and run
  sudo smctl service add api --unit gunicorn-api --restartable
  sudo smctl log add api /var/www/api/logs/app.log
  sudo smctl action add deploy --sudo -- /opt/deploy/deploy.sh
  sudo smctl tasks on [updates upgrade cleanup reboot]   one-click server tasks
  sudo smctl health on                      disk health and fresh update counts
  sudo smctl security on                    open ports, SSH sign-ins, firewall
  sudo smctl storage set                    S3-compatible storage for backups
  sudo smctl app add api --repo git@github.com:acme/api.git --branch main \
       --path /var/www/api --user deploy --dashboard-steps   git deploys
  sudo smctl connect 'rediss://sm-...'      install rotated credentials
  sudo smctl upgrade | uninstall

Standard library only (Python 3.11+), so it runs before the agent's venv exists.
"""

from __future__ import annotations

import argparse
import grp
import hashlib
import hmac
import http.client
import json
import os
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

CONF = Path(os.environ.get("SMCTL_CONF", "/etc/server-monitor-agent/agent.toml"))
PREFIX = Path(os.environ.get("SMCTL_PREFIX", "/opt/server-monitor-agent"))
SUDOERS = Path(os.environ.get("SMCTL_SUDOERS", "/etc/sudoers.d/server-monitor"))
AGENT_PY = PREFIX / "server_monitor_agent.py"
AGENT_PYTHON = PREFIX / "venv" / "bin" / "python"
UNIT = "server-monitor-agent"
AGENT_USER = "server-monitor"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
# What a systemd unit / container / pm2 app may be called here. Nothing that sudoers could
# read as syntax (`,` separates commands, spaces add arguments, `!` negates, `*` globs).
UNIT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$")
SERVICE_KINDS = ("systemd", "docker", "pm2", "process", "http")
RESERVED = {
    "log_search",
    "restart_container",
    "tail_log",
    "tail_follow",
    "restart_service",
    "shell",
    "_upgrade",
    "_task",
    "_deploy",
}
STATE_DIR = Path(os.environ.get("SMCTL_STATE", "/var/lib/server-monitor-agent"))
# Root's facts for the agent. Not in STATE_DIR: the agent owns that one, and could swap a
# file root is about to write for a link to something else.
HEALTH_DIR = Path(os.environ.get("SMCTL_HEALTH", "/var/lib/server-monitor-health"))
SYSTEMD_DIR = Path(os.environ.get("SMCTL_SYSTEMD", "/etc/systemd/system"))
STORAGE_FILE = Path(os.environ.get("SMCTL_STORAGE", "/etc/server-monitor-agent/storage.json"))
EMPTY_SHA = hashlib.sha256(b"").hexdigest()
UPGRADE_REQUEST = STATE_DIR / "upgrade-request.json"
UPGRADE_UNITS = ("server-monitor-upgrade.path", "server-monitor-upgrade.service")
# What a dashboard-requested upgrade may contain (checked again here, as root).
REF_RE = re.compile(r"^v\d{1,4}\.\d{1,4}\.\d{1,4}$")
SUM_RE = re.compile(r"^[0-9a-f]{64}$")
COMMAND_ID_RE = re.compile(r"^[0-9a-f-]{36}$")
UPGRADE_FILES = ("install", "agent", "smctl", "unit", "upath", "uservice")
# Where install.sh puts this file. Server tasks run as root through an exact sudo rule for
# `<SMCTL_BIN> task <name>`, so this path must stay root-owned.
SMCTL_BIN = Path(os.environ.get("SMCTL_BIN", "/usr/local/bin/smctl"))
TASKS = {
    "updates": "Check for package updates",
    "upgrade": "Upgrade all packages",
    "cleanup": "Remove unused packages, clear package caches, trim old journal logs",
    "reboot": "Reboot the server (one minute after it's asked)",
}
PACKAGE_MANAGERS = ("apt-get", "dnf", "yum", "zypper", "apk", "pacman")
# One small JSON file per app, root-owned and world-readable, that `smctl deploy-run`
# (running as the app's user, who can't read agent.toml) trusts for repo, branch and path.
APPS_DIR = Path(os.environ.get("SMCTL_APPS", "/etc/server-monitor-agent/apps"))
BRANCH_RE = re.compile(r"^(?!-)(?!.*\.\.)[A-Za-z0-9._/-]{1,200}$")
USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")

HEADER = """\
# Server Monitor agent: the allowlist for this server. Managed by `smctl`.
# The dashboard can only offer (and the agent will only run) what is declared here.
# Edit with `sudo smctl ...` or `sudo smctl edit`; both validate and restart the agent.
"""


# --------------------------------------------------------------------------- output

_TTY = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _TTY else text


def ok(msg: str) -> None:
    print(f"  {_c('32', '✓')} {msg}")


def warn(msg: str) -> None:
    print(f"  {_c('33', '!')} {msg}")


def bad(msg: str) -> None:
    print(f"  {_c('31', '✗')} {msg}")


def head(msg: str) -> None:
    print(_c("1", msg))


def dim(text: str) -> str:
    return _c("2", text)


class Fail(Exception):
    """A user-facing error: printed without a traceback, exit code 1."""


# --------------------------------------------------------------------------- helpers


def run(argv: list[str], timeout: float = 15, user: str | None = None) -> tuple[int, str]:
    if user and os.geteuid() == 0:
        if shutil.which("runuser"):
            argv = ["runuser", "-u", user, "--", *argv]
        else:
            argv = ["sudo", "-n", "-u", user, *argv]
    try:
        p = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL
        )
        return p.returncode, (p.stdout + p.stderr).strip()
    except FileNotFoundError:
        return 127, f"{argv[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, "timed out"


def need_root() -> None:
    if os.geteuid() != 0:
        raise Fail("this needs root: run it with sudo")


def check_name(name: str, what: str) -> str:
    if not NAME_RE.match(name):
        raise Fail(f"{what} name {name!r}: use letters, digits, '_', '-', '.' (max 64)")
    return name


# --------------------------------------------------------------------------- toml


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int | float):
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)  # JSON string escapes are valid TOML
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{_key(k)} = {_toml_value(x)}" for k, x in v.items()) + " }"
    raise TypeError(f"cannot write {type(v).__name__} to TOML")


def _key(k: str) -> str:
    return k if re.fullmatch(r"[A-Za-z0-9_-]+", k) else json.dumps(k)


def dump_toml(data: dict) -> str:
    """Write the agent config schema back out: scalar tables, plus [services.*] and
    [actions.*] sub-tables. Comments are not preserved; HEADER explains that."""
    out = [HEADER]

    def table(name: str, body: dict) -> None:
        out.append(f"\n[{name}]")
        for k, v in body.items():
            if not isinstance(v, dict) or k == "env":
                out.append(f"{_key(k)} = {_toml_value(v)}")

    for section in ("main", "agent"):
        if section in data:
            table(section, data[section])
    for section in ("services", "actions", "apps"):
        for name, body in data.get(section, {}).items():
            table(f"{section}.{_key(name)}", body)
    table("logs", data.get("logs", {}))
    table("shell", data.get("shell", {"enabled": False}))
    for section, body in data.items():  # anything else a human added, kept verbatim
        if section not in {"main", "agent", "services", "actions", "apps", "logs", "shell"}:
            table(section, body)
    return "\n".join(out) + "\n"


def load() -> dict:
    try:
        with CONF.open("rb") as fh:
            return tomllib.load(fh)
    except FileNotFoundError:
        raise Fail(f"{CONF} not found: install the agent first") from None
    except PermissionError:
        raise Fail(f"cannot read {CONF}: run with sudo") from None
    except tomllib.TOMLDecodeError as exc:
        raise Fail(f"{CONF} is not valid TOML: {exc} (fix it with `sudo smctl edit`)") from None


def validate_text(text: str) -> None:
    """Ask the installed agent to parse the candidate config, so smctl can never write a
    file the agent would refuse to start with."""
    if not AGENT_PY.exists():
        tomllib.loads(text)
        return
    with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as fh:
        fh.write(text)
        tmp = fh.name
    try:
        python = str(AGENT_PYTHON) if AGENT_PYTHON.exists() else sys.executable
        code, out = run([python, str(AGENT_PY), "-c", tmp, "--check"])
    finally:
        os.unlink(tmp)
    if code != 0:
        raise Fail("the agent rejected this change:\n    " + out.splitlines()[-1])


def save(data: dict, restart: bool = True) -> None:
    need_root()
    text = dump_toml(data)
    validate_text(text)
    tmp = CONF.with_suffix(".toml.tmp")
    tmp.write_text(text)
    os.chmod(tmp, 0o640)
    try:
        os.chown(tmp, 0, grp.getgrnam(AGENT_USER).gr_gid)
    except KeyError:
        pass
    os.replace(tmp, CONF)
    sync_sudoers(data)
    if restart:
        restart_agent()


def restart_agent() -> None:
    if not shutil.which("systemctl"):
        return
    code, out = run(["systemctl", "restart", UNIT])
    if code == 0:
        ok("agent restarted; the dashboard updates on its next heartbeat")
    else:
        warn(f"could not restart {UNIT}: {out}")


# --------------------------------------------------------------------------- sudoers

_SUDO_UNSAFE = re.compile(r"[\s,:=\\*?\[\]!#\"']")


def sudo_rules(data: dict) -> list[str]:
    """Exact-argv NOPASSWD rules ("(runas) NOPASSWD: command") for restartable systemd
    units, --sudo actions, server tasks and app deploys. Each names one full command line,
    so the agent user gains nothing beyond it."""
    systemctl = shutil.which("systemctl") or "/usr/bin/systemctl"
    cmds = []
    for name, svc in data.get("services", {}).items():
        if svc.get("restartable") and svc.get("kind", "systemd") == "systemd":
            if not svc.get("restart_command"):
                unit = str(svc.get("unit") or name)
                # Checked again here, not just at `service add`: a hand-edited agent.toml
                # with "nginx, /bin/sh" would otherwise become a root shell rule.
                if not UNIT_RE.match(unit):
                    raise Fail(f"service {name}: unit {unit!r} has characters that aren't allowed")
                cmds.append(f"{systemctl} restart {unit}")
    for act in data.get("actions", {}).values():
        argv = act.get("command") or []
        if len(argv) > 2 and argv[:2] == ["sudo", "-n"]:
            cmds.append(" ".join(argv[2:]))
    for task in enabled_tasks(data):  # names from TASKS only: nothing user-typed
        cmds.append(f"{SMCTL_BIN} task {task}")
    rules = [f"(root) NOPASSWD: {c}" for c in sorted(set(cmds))]
    for name, app in sorted(data.get("apps", {}).items()):
        user = str(app.get("user") or "")
        if user and user != AGENT_USER:
            if not USER_RE.match(user) or not NAME_RE.match(name):
                raise Fail(f"app {name}: user or name has characters that aren't allowed")
            rules.append(f"({user}) NOPASSWD: {SMCTL_BIN} deploy-run {name}")
    return rules


def sync_app_specs(data: dict) -> None:
    """Write APPS_DIR/<name>.json for each app (and remove stale ones)."""
    apps = data.get("apps", {})
    if not apps and not APPS_DIR.exists():
        return
    APPS_DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
    for name, app in apps.items():
        spec = {"name": name, "repo": app["repo"], "branch": app.get("branch", "main"),
                "path": app["path"], "script": app.get("script") or [],
                "dashboard_steps": bool(app.get("dashboard_steps"))}  # fmt: skip
        target = APPS_DIR / f"{name}.json"
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(spec, indent=2) + "\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    for stale in APPS_DIR.glob("*.json"):
        if stale.stem not in apps:
            stale.unlink()


def sync_sudoers(data: dict) -> None:
    sync_app_specs(data)
    rules = sudo_rules(data)
    if not rules:
        if SUDOERS.exists():
            SUDOERS.unlink()
        return
    body = (
        "# Managed by smctl: exact commands the Server Monitor agent may run as root.\n"
        + "".join(f"{AGENT_USER} ALL={r}\n" for r in rules)
    )
    if SUDOERS.exists() and SUDOERS.read_text() == body:
        return
    tmp = SUDOERS.with_name(".server-monitor.tmp")
    tmp.write_text(body)
    os.chmod(tmp, 0o440)
    if shutil.which("visudo"):
        code, out = run(["visudo", "-cf", str(tmp)])
        if code != 0:
            tmp.unlink()
            raise Fail(f"generated sudoers did not validate, nothing changed: {out}")
    os.replace(tmp, SUDOERS)
    ok(f"sudo rules updated ({len(rules)} command{'s' if len(rules) != 1 else ''})")


# --------------------------------------------------------------------------- server tasks


def enabled_tasks(data: dict) -> list[str]:
    tasks = data.get("tasks", {}).get("enabled", [])
    return sorted(t for t in tasks if t in TASKS) if isinstance(tasks, list) else []


def package_manager(which=None) -> str:
    which = which or shutil.which
    for name in PACKAGE_MANAGERS:
        if which(name):
            return "apt" if name == "apt-get" else name
    return ""


Step = tuple[str, list[str], frozenset]  # (what it does, argv, exit codes that mean OK)
OK = frozenset({0})

APT = ["apt-get", "-q", "-o", "DPkg::Lock::Timeout=300"]  # wait out unattended-upgrades
APT_KEEP_CONFIG = ["-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold"]


def task_steps(task: str, pm: str, which=None) -> list[Step]:
    """What `task` runs with package manager `pm`, in order. Pure, so it can be tested."""
    which = which or shutil.which
    if task == "reboot":
        if not which("shutdown"):
            raise Fail("no shutdown command on this server")
        # Scheduled, not immediate: the result reaches the dashboard before the reboot.
        return [("Scheduling a reboot in one minute",
                 ["shutdown", "-r", "+1", "NexGuard: reboot requested from the dashboard"], OK)]  # fmt: skip
    steps: dict[str, dict[str, list[Step]]] = {
        "apt": {
            "updates": [("Refreshing package lists", [*APT, "update"], OK),
                        ("Packages with updates", ["apt", "list", "--upgradable"], OK)],
            "upgrade": [("Refreshing package lists", [*APT, "update"], OK),
                        ("Upgrading packages", [*APT, "-y", *APT_KEEP_CONFIG, "upgrade"], OK)],
            "cleanup": [("Removing packages nothing needs", [*APT, "-y", "autoremove"], OK),
                        ("Clearing the package cache", [*APT, "clean"], OK)],
        },
        "dnf": {
            "updates": [("Packages with updates", ["dnf", "-q", "check-update"], frozenset({0, 100}))],
            "upgrade": [("Upgrading packages", ["dnf", "-y", "upgrade"], OK)],
            "cleanup": [("Removing packages nothing needs", ["dnf", "-y", "autoremove"], OK),
                        ("Clearing the package cache", ["dnf", "clean", "all"], OK)],
        },
        "yum": {
            "updates": [("Packages with updates", ["yum", "-q", "check-update"], frozenset({0, 100}))],
            "upgrade": [("Upgrading packages", ["yum", "-y", "update"], OK)],
            "cleanup": [("Removing packages nothing needs", ["yum", "-y", "autoremove"], OK),
                        ("Clearing the package cache", ["yum", "clean", "all"], OK)],
        },
        "zypper": {
            "updates": [("Refreshing repositories", ["zypper", "-n", "refresh"], OK),
                        ("Packages with updates", ["zypper", "-n", "list-updates"], OK)],
            "upgrade": [("Refreshing repositories", ["zypper", "-n", "refresh"], OK),
                        ("Upgrading packages", ["zypper", "-n", "update"], OK)],
            "cleanup": [("Clearing the package cache", ["zypper", "-n", "clean", "--all"], OK)],
        },
        "apk": {
            "updates": [("Refreshing package lists", ["apk", "update"], OK),
                        ("Packages with updates", ["apk", "version", "-l", "<"], OK)],
            "upgrade": [("Refreshing package lists", ["apk", "update"], OK),
                        ("Upgrading packages", ["apk", "upgrade"], OK)],
            "cleanup": [("Clearing the package cache", ["apk", "cache", "clean"], frozenset({0, 1}))],
        },
        "pacman": {
            # checkupdates uses a copy of the sync database, so it never half-updates the
            # system (pacman -Sy alone would). Exit 2 = nothing to update.
            "updates": [("Packages with updates", ["checkupdates"], frozenset({0, 2}))]
            if which("checkupdates")
            else [("Packages with updates (from the last sync)", ["pacman", "-Qu"], frozenset({0, 1}))],
            "upgrade": [("Upgrading packages", ["pacman", "-Syu", "--noconfirm"], OK)],
            "cleanup": [("Clearing the package cache", ["pacman", "-Sc", "--noconfirm"], OK)],
        },
    }  # fmt: skip
    if not pm:
        raise Fail(f"no supported package manager found ({', '.join(PACKAGE_MANAGERS)})")
    plan = list(steps[pm][task])
    if task == "cleanup" and which("journalctl"):
        plan.append(("Trimming journal logs older than 14 days",
                     ["journalctl", "--vacuum-time=14d"], OK))  # fmt: skip
    return plan


def _task_env() -> dict:
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "LC_ALL", "HOME")}
    env.setdefault("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
    # Never stop to ask: there is nobody at a terminal. Keep changed config files as they
    # are, and only list (not restart) services that need a restart after an upgrade.
    env.update(DEBIAN_FRONTEND="noninteractive", APT_LISTCHANGES_FRONTEND="none",
               NEEDRESTART_MODE="l", NEEDRESTART_SUSPEND="1")  # fmt: skip
    return env


def _say(text: str) -> None:
    print(text, flush=True)  # the agent streams this to the dashboard as it comes


def reboot_hint(which=None, exists=None) -> str:
    which, exists = which or shutil.which, exists or os.path.exists
    if exists("/var/run/reboot-required"):
        pkgs = ""
        try:
            pkgs = Path("/var/run/reboot-required.pkgs").read_text().split()
        except OSError:
            pass
        return (
            "A reboot is needed to finish"
            + (f" ({', '.join(sorted(set(pkgs))[:8])})" if pkgs else "")
            + "."
        )
    if which("needs-restarting"):
        code, _ = run(["needs-restarting", "-r"], timeout=60)
        if code == 1:
            return "A reboot is needed to finish (needs-restarting)."
    return ""


def cmd_task(opts) -> None:
    """Run one server task, as root. The agent calls this through sudo (an exact rule per
    enabled task); it re-checks the config, so a rule left behind does nothing."""
    need_root()
    task = opts.task
    if task not in enabled_tasks(load()):
        raise Fail(f"the {task!r} task is off on this server (sudo smctl tasks on {task})")
    pm = "" if task == "reboot" else package_manager()
    steps = task_steps(task, pm)
    env = _task_env()
    _say(f"{TASKS[task]}" + (f" with {pm}" if pm else "") + f" on {os.uname().nodename}")
    for title, argv, ok_codes in steps:
        _say(f"\n== {title}\n$ {shlex.join(argv)}")
        try:
            code = subprocess.run(argv, stdin=subprocess.DEVNULL, env=env, check=False).returncode
        except FileNotFoundError:
            raise Fail(f"{argv[0]}: not found") from None
        if code not in ok_codes:
            raise Fail(f"{title.lower()} failed (exit {code})")
    if task in ("updates", "upgrade") and health_on(data := load()):
        try:
            write_facts(data)  # the dashboard's count follows right away
        except OSError as exc:
            _say(f"(could not refresh the update count: {exc})")
    if task == "upgrade" and (hint := reboot_hint()):
        _say(f"\n{hint} Use the Reboot task when it suits you.")
    _say("\nDone.")


def cmd_tasks(opts) -> None:
    """Turn server tasks on or off (all of them, or the ones named)."""
    data = load()
    current = set(enabled_tasks(data))
    if opts.state == "list":
        pm = package_manager() or "none found"
        head(f"Server tasks (package manager: {pm})")
        for name, what in TASKS.items():
            state = _c("32", "on ") if name in current else dim("off")
            print(f"  {state} {name:<9} {dim(what)}")
        return
    names = opts.names or list(TASKS)
    for name in names:
        if name not in TASKS:
            raise Fail(f"unknown task {name!r}: choose from {', '.join(TASKS)}")
    if opts.state == "on":
        current |= set(names)
        if {"upgrade", "reboot"} & set(names):
            warn("dashboard Admins can now upgrade packages and reboot this server, as root")
        if not SMCTL_BIN.exists():
            warn(f"{SMCTL_BIN} is missing: re-run the installer so the sudo rules work")
    else:
        current -= set(names)
    data["tasks"] = {"enabled": sorted(current)}
    save(data)
    ok(f"server tasks on: {', '.join(sorted(current)) or 'none'}")


# --------------------------------------------------------------------------- health facts

# What `smctl collect` runs with package manager `pm`: (refresh, list, list security). An
# ordinary user can only read apt's, apk's and pacman's lists, and never refreshes them.
UPDATE_LISTS: dict[str, tuple[list[str] | None, list[str], list[str] | None]] = {
    "apt": ([*APT, "update"], ["apt", "list", "--upgradable"], None),
    "dnf": (None, ["dnf", "-q", "check-update"], ["dnf", "-q", "check-update", "--security"]),
    "yum": (None, ["yum", "-q", "check-update"], ["yum", "-q", "check-update", "--security"]),
    "zypper": (["zypper", "-n", "refresh"], ["zypper", "-n", "list-updates"],
               ["zypper", "-n", "list-patches", "--category", "security"]),
    "apk": (["apk", "update"], ["apk", "version", "-l", "<"], None),
    "pacman": (None, ["checkupdates"], None),
}  # fmt: skip
UPDATE_CODES = {"dnf": (0, 100), "yum": (0, 100), "pacman": (0, 1, 2)}
REFRESH_EVERY = 12 * 3600
RPM_LINE_RE = re.compile(r"^(\S+)\.(?:noarch|x86_64|aarch64|i686|ppc64le|s390x)\s+\S+\s+\S+\s*$")


def parse_updates(pm: str, text: str) -> tuple[list[str], list[str] | None]:
    """(packages with updates, those that fix security). None: `pm` doesn't say which."""
    names: list[str] = []
    security: list[str] = []
    for line in text.splitlines():
        if pm == "apt":
            # libc6/noble-updates,noble-security 2.39 amd64 [upgradable from: 2.38]
            if "[upgradable from" not in line or "/" not in line:
                continue
            name, _, rest = line.partition("/")
            names.append(name)
            if "-security" in rest.split(" ", 1)[0]:
                security.append(name)
        elif pm in ("dnf", "yum"):
            if line.startswith("Obsoleting"):
                break
            if m := RPM_LINE_RE.match(line):
                names.append(m.group(1))
        elif pm == "zypper":
            cells = [c.strip() for c in line.split("|")]
            if len(cells) >= 6 and cells[0] == "v":
                names.append(cells[2])
        elif pm == "apk":
            if m := re.match(r"^(\S+?)-\d\S*\s+<\s+\S+", line):
                names.append(m.group(1))
        elif pm == "pacman" and " -> " in line:
            names.append(line.split()[0])
    names = sorted(set(names))
    return names, sorted(set(security)) if pm == "apt" else None


def _quiet(argv: list[str], timeout: float) -> tuple[int, str]:
    """stdout only, in English (parsed below), never waiting for an answer."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, errors="replace",
                           stdin=subprocess.DEVNULL, env={**_task_env(), "LC_ALL": "C"})  # fmt: skip
        return p.returncode, p.stdout
    except (OSError, subprocess.TimeoutExpired):
        return 127, ""


def collect_updates(root: bool, runner=_quiet, which=None) -> dict | None:
    """{count, security, names}, or None when it can't be known here."""
    which = which or shutil.which
    pm = package_manager(which)
    if not pm or (not root and pm in ("dnf", "yum", "zypper")):
        return None  # those keep a cache per user: an ordinary one would download it all
    refresh, listing, security_listing = UPDATE_LISTS[pm]
    if pm == "pacman" and not which("checkupdates"):
        listing = ["pacman", "-Qu"]
    if root and refresh:
        stamp = HEALTH_DIR / "refreshed"
        try:
            due = time.time() - stamp.stat().st_mtime > REFRESH_EVERY
        except OSError:
            due = True
        if due and runner(refresh, 600)[0] == 0:
            stamp.touch()
    ok_codes = UPDATE_CODES.get(pm, (0,))
    code, text = runner(listing, 300)
    if code not in ok_codes:
        return None
    names, security = parse_updates(pm, text)
    if security_listing:
        code, text = runner(security_listing, 300)
        if code in ok_codes:
            if pm == "zypper":
                security = sorted({c[1] for c in ([x.strip() for x in ln.split("|")] for ln in text.splitlines())
                                   if len(c) > 5 and "needed" in c and "security" in c})  # fmt: skip
            else:
                security = parse_updates(pm, text)[0]
    first = security or []
    return {"count": len(names), "security": None if security is None else len(security),
            "names": [n[:80] for n in [*first, *(n for n in names if n not in first)][:20]]}  # fmt: skip


def parse_smart(data: dict, device: str) -> dict | None:
    """One disk's verdict from `smartctl -j`. None if it doesn't report its health (most
    virtual disks): "not available" is not "healthy"."""
    passed = (data.get("smart_status") or {}).get("passed")
    if not isinstance(passed, bool):
        return None
    notes = []
    for attr in (data.get("ata_smart_attributes") or {}).get("table") or []:
        raw = (attr.get("raw") or {}).get("value") or 0
        if attr.get("id") == 5 and raw:
            notes.append(f"{raw} reallocated sectors")
        elif attr.get("id") == 197 and raw:
            notes.append(f"{raw} unreadable sectors waiting")
        elif attr.get("id") == 198 and raw:
            notes.append(f"{raw} sectors that can't be read")
    nvme = data.get("nvme_smart_health_information_log") or {}
    if (used := nvme.get("percentage_used")) is not None:
        notes.append(f"{used}% of its rated life used")
    if nvme.get("critical_warning"):
        passed = False
        notes.append("the drive reports a critical warning")
    temp = (data.get("temperature") or {}).get("current")
    return {"device": device[:60], "model": str(data.get("model_name") or "")[:80], "ok": passed,
            "notes": ", ".join(notes)[:200], "temp": temp if isinstance(temp, int) else None}  # fmt: skip


def collect_smart(runner=_quiet, which=None) -> dict:
    """{"state": "ok" | "missing" | "none", "disks": [...]}: "none" when no disk tells.
    A disk that's asleep is left asleep; what it said last time still stands."""
    which = which or shutil.which
    try:
        last = json.loads((HEALTH_DIR / "health.json").read_text())["smart"]["disks"]
        before = {d["device"]: d for d in last}
    except (OSError, ValueError, KeyError, TypeError):
        before = {}
    if not which("smartctl"):
        return {"state": "missing", "disks": []}
    try:
        found = json.loads(runner(["smartctl", "--scan", "-j"], 30)[1]).get("devices") or []
    except (ValueError, AttributeError):
        found = []
    disks = []
    for d in found[:32]:
        name, kind = str(d.get("name") or ""), str(d.get("type") or "auto")
        if not name.startswith("/dev/"):
            continue
        # Its exit code is a bit mask, set for a failing disk too: the JSON is what counts.
        _, text = runner(
            ["smartctl", "-j", "-n", "standby", "-H", "-A", "-i", "-d", kind, name], 60
        )
        try:
            row = parse_smart(json.loads(text), name)
        except (ValueError, AttributeError, TypeError):
            row = None
        if row is None and re.search(r"in (STANDBY|SLEEP)", text):
            row = before.get(name)
        if row:
            disks.append(row)
    return {"state": "ok" if disks else "none", "disks": disks}


def parse_ports(text: str) -> list[dict]:
    """`ss -H -tulnp` -> [{port, proto, process, public}], one row per port."""
    rows: dict[tuple, dict] = {}
    for line in text.splitlines():
        cells = line.split(None, 6)
        if len(cells) < 6 or cells[0] not in ("tcp", "udp"):
            continue
        address, _, port = cells[4].rpartition(":")
        if not port.isdigit():
            continue
        address = address.strip("[]").split("%")[0]
        public = not (address.startswith("127.") or address in ("::1", "::ffff:127.0.0.1"))
        m = re.search(r'users:\(\("([^"]+)"', cells[6]) if len(cells) > 6 else None
        key = (cells[0], int(port))
        row = rows.setdefault(
            key, {"proto": cells[0], "port": int(port), "process": "", "public": False}
        )
        row["process"] = row["process"] or (m.group(1)[:40] if m else "")
        row["public"] = row["public"] or public  # listening on both: it's reachable
    return sorted(rows.values(), key=lambda r: (not r["public"], r["port"], r["proto"]))[:80]


ACCEPTED_RE = re.compile(r"^Accepted (\S+) for (\S+) from (\S+) port \d+")
REFUSED_RE = re.compile(r"^(Failed \S+ for|Invalid user|Connection (closed|reset) by "
                        r"(authenticating|invalid) user|Disconnected from (authenticating|invalid) user)")  # fmt: skip


def parse_logins(text: str) -> tuple[list[dict], int]:
    """sshd's journal as JSON lines -> (sign-ins, connections that failed to sign in)."""
    logins, failed = [], set()
    for line in text.splitlines():
        try:
            entry = json.loads(line)
            message, at = entry.get("MESSAGE"), int(entry["__REALTIME_TIMESTAMP"]) // 1_000_000
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if not isinstance(message, str):
            continue
        if m := ACCEPTED_RE.match(message):
            logins.append({"at": at, "method": m.group(1)[:30], "user": m.group(2)[:64],
                           "address": m.group(3)[:45]})  # fmt: skip
        elif REFUSED_RE.match(message):
            failed.add(entry.get("_PID") or len(failed))  # one attempt logs several lines
    return logins[-50:], len(failed)


def collect_firewall(runner=_quiet, which=None) -> dict:
    """{"name", "on"}: the first firewall that's on; "on": None if none can be read."""
    which = which or shutil.which
    known = None
    if which("ufw"):
        known = {"name": "ufw", "on": "Status: active" in runner(["ufw", "status"], 20)[1]}
        if known["on"]:
            return known
    if which("firewall-cmd"):
        code, _ = runner(["firewall-cmd", "--state"], 20)
        if code == 0:
            return {"name": "firewalld", "on": True}
        known = known or {"name": "firewalld", "on": False}
    if which("nft"):
        code, text = runner(["nft", "list", "ruleset"], 20)
        # A chain on the way in that drops or rejects something. (Docker's own chains only
        # touch forwarded traffic, so they don't count.)
        for chain in re.findall(r"chain [^{]+\{(.*?)\n\t\}", text, re.S) if code == 0 else []:
            if "hook input" in chain and re.search(r"\b(drop|reject)\b", chain):
                return {"name": "nftables", "on": True}
        known = known or {"name": "nftables", "on": False}
    return known or {"name": "", "on": None}


def collect_security(runner=_quiet, which=None) -> dict:
    which = which or shutil.which
    ports = parse_ports(runner(["ss", "-H", "-tulnp"], 30)[1]) if which("ss") else None
    logins, failed = [], None
    if which("journalctl"):
        code, text = runner(["journalctl", "-t", "sshd", "-t", "sshd-session", "--since=-24h",
                             "--output=json", "--output-fields=MESSAGE,_PID", "--no-pager",
                             "--quiet"], 60)  # fmt: skip
        if code == 0:
            logins, failed = parse_logins(text)
    return {"ports": ports, "logins": logins, "failed": failed,
            "firewall": collect_firewall(runner, which)}  # fmt: skip


def health_on(data: dict) -> bool:
    return bool(data.get("health", {}).get("enabled"))


def security_on(data: dict) -> bool:
    return bool(data.get("security", {}).get("enabled"))


def write_facts(data: dict, runner=_quiet) -> None:
    """Collect, as root, what this server opted in to. Read-only apart from refreshing the
    package lists. The folder is root's: the agent can read the file, never replace it."""
    HEALTH_DIR.mkdir(mode=0o750, parents=True, exist_ok=True)
    try:
        gid = grp.getgrnam(AGENT_USER).gr_gid
    except KeyError:
        gid = 0
    os.chown(HEALTH_DIR, 0, gid)
    os.chmod(HEALTH_DIR, 0o750)
    # Fresh package lists belong to `health`; without it, just what's already here.
    facts: dict = {"updates": collect_updates(health_on(data), runner)}
    if health_on(data):
        facts["smart"] = collect_smart(runner)
    if security_on(data):
        facts["security"] = collect_security(runner)
    tmp = HEALTH_DIR / ".health.tmp"
    tmp.write_text(json.dumps(facts))
    os.chown(tmp, 0, gid)
    os.chmod(tmp, 0o640)
    os.replace(tmp, HEALTH_DIR / "health.json")


def cmd_collect(opts) -> None:
    """Run hourly by server-monitor-collect.timer. With --print (what the agent runs
    itself, unprivileged, when the timer is off) it only reads and prints."""
    if opts.print_only:
        print(json.dumps({"updates": collect_updates(root=False)}))
        return
    need_root()
    data = load()
    if not (health_on(data) or security_on(data)):
        raise Fail("nothing to collect: sudo smctl health on, or sudo smctl security on")
    write_facts(data)


COLLECT_UNITS = {
    "server-monitor-collect.service": """\
# Written by smctl. Read-only facts the agent can't see as an ordinary user.
[Unit]
Description=Server Monitor: disk health, updates and security facts

[Service]
Type=oneshot
ExecStart=/usr/bin/env python3 {smctl} collect
TimeoutStartSec=1200
Nice=10
IOSchedulingClass=idle
PrivateTmp=true
ProtectHome=true
ProtectSystem=true
""",
    "server-monitor-collect.timer": """\
# Written by smctl.
[Unit]
Description=Server Monitor: collect facts every hour

[Timer]
OnActiveSec=1h
OnBootSec=2min
OnUnitActiveSec=1h
RandomizedDelaySec=60

[Install]
WantedBy=timers.target
""",
}


def sync_collector(data: dict) -> None:
    """The timer runs only while health or security is on."""
    timer = "server-monitor-collect.timer"
    if health_on(data) or security_on(data):
        for name, text in COLLECT_UNITS.items():
            (SYSTEMD_DIR / name).write_text(text.format(smctl=SMCTL_BIN))
        run(["systemctl", "daemon-reload"])
        code, out = run(["systemctl", "enable", "--now", timer])
        if code != 0:
            warn(f"could not start {timer}: {out}")
        return
    run(["systemctl", "disable", "--now", timer])
    for name in COLLECT_UNITS:
        (SYSTEMD_DIR / name).unlink(missing_ok=True)
    run(["systemctl", "daemon-reload"])
    shutil.rmtree(HEALTH_DIR, ignore_errors=True)


def _cmd_facts(opts, section: str) -> None:
    need_root()
    data = load()
    data.setdefault(section, {})["enabled"] = opts.state == "on"
    save(data, restart=False)
    sync_collector(data)
    if opts.state == "on" and section in ("health", "security"):
        try:
            write_facts(data)  # now, not in an hour
        except OSError as exc:
            warn(f"could not collect yet: {exc}")
    restart_agent()


def cmd_health(opts) -> None:
    """Disk health and fresh package lists, collected hourly by root."""
    _cmd_facts(opts, "health")
    if opts.state == "on" and not shutil.which("smartctl"):
        warn("install smartmontools to see disk health (e.g. sudo apt install smartmontools)")
    ok(f"health checks {opts.state}")


def cmd_security(opts) -> None:
    """Open ports, SSH sign-ins and the firewall's state, collected hourly by root."""
    if opts.state == "on":
        warn("the dashboard's Owners and Admins will see who signs in to this server over "
             "SSH, and from which address (kept 30 days)")  # fmt: skip
    _cmd_facts(opts, "security")
    ok(f"security view {opts.state}")


# --------------------------------------------------------------------------- off-site storage


def _storage() -> dict:
    try:
        return json.loads(STORAGE_FILE.read_text())
    except FileNotFoundError:
        raise Fail("no storage set up on this server: sudo smctl storage set") from None
    except PermissionError:
        raise Fail(f"cannot read {STORAGE_FILE}: run as root or {AGENT_USER}") from None
    except ValueError:
        raise Fail(f"{STORAGE_FILE} is damaged: sudo smctl storage set") from None


STORAGE_KEY_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9._/@+-]{0,500}$")
MAX_UPLOAD = 5 * 2**30  # S3's own limit for one upload


def sign_s3(cfg: dict, method: str, path: str, query: dict, payload_sha: str, now=None,
            extra: dict | None = None) -> tuple[str, dict]:  # fmt: skip
    """(path?query, headers) for one S3 request, signed with AWS Signature Version 4."""
    now = now or datetime.now(UTC)
    stamp, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    host = urllib.parse.urlsplit(cfg["endpoint"]).netloc
    headers = {"host": host, "x-amz-content-sha256": payload_sha, "x-amz-date": stamp,
               **{k.lower(): v for k, v in (extra or {}).items()}}  # fmt: skip
    signed = ";".join(sorted(headers))
    uri = urllib.parse.quote(path, safe="/-_.~")
    text = "&".join(f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(str(v), safe='-_.~')}"
                    for k, v in sorted(query.items()))  # fmt: skip
    canonical = "\n".join([method, uri, text, *(f"{k}:{headers[k]}" for k in sorted(headers)), "",
                           signed, payload_sha])  # fmt: skip
    scope = f"{day}/{cfg['region']}/s3/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", stamp, scope,
                         hashlib.sha256(canonical.encode()).hexdigest()])  # fmt: skip
    key = f"AWS4{cfg['secret_key']}".encode()
    for part in (day, cfg["region"], "s3", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    headers["authorization"] = (f"AWS4-HMAC-SHA256 Credential={cfg['access_key']}/{scope}, "
                                f"SignedHeaders={signed}, Signature={signature}")  # fmt: skip
    return uri + (f"?{text}" if text else ""), headers


def _s3(cfg: dict, method: str, key: str = "", query: dict | None = None, body=None,
        sha: str = "", extra: dict | None = None):  # fmt: skip
    """Send one request; returns the open response. Raises Fail with S3's own reason."""
    url = urllib.parse.urlsplit(cfg["endpoint"])
    secure = url.scheme == "https"
    path = f"{url.path.rstrip('/')}/{cfg['bucket']}" + (f"/{key}" if key else "")
    target, headers = sign_s3(cfg, method, path, query or {}, sha or EMPTY_SHA, extra=extra)
    if body is not None:
        headers["content-length"] = str(os.fstat(body.fileno()).st_size)
    make = http.client.HTTPSConnection if secure else http.client.HTTPConnection
    try:
        conn = make(url.hostname, url.port, timeout=120)
        conn.request(method, target, body=body, headers=headers)
        resp = conn.getresponse()
    except (OSError, http.client.HTTPException) as exc:
        raise Fail(f"cannot reach {url.hostname}: {exc}") from None
    if resp.status >= 300:
        text = resp.read(4096).decode("utf-8", errors="replace")
        m = re.search(r"<Code>([^<]+)</Code>(?:.*?<Message>([^<]+)</Message>)?", text, re.S)
        why = " ".join(x for x in m.groups() if x) if m else ""
        raise Fail(f"storage refused ({resp.status}){': ' + why if why else ''}")
    return resp


def _file_sha(path: Path) -> str:
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _storage_key(key: str) -> str:
    if not STORAGE_KEY_RE.match(key):
        raise Fail(f"storage name {key!r}: use letters, digits and . _ / @ + -")
    return key


def storage_put(cfg: dict, path: Path, key: str) -> None:
    if not path.is_file():
        raise Fail(f"{path} is not a file")
    size = path.stat().st_size
    if size > MAX_UPLOAD:
        raise Fail(f"{path} is over 5 GB, the most one upload can hold: split the backup")
    sha = _file_sha(path)
    with path.open("rb") as fh:
        _s3(cfg, "PUT", _storage_key(key), body=fh, sha=sha,
            extra={"x-amz-meta-sha256": sha}).read()  # fmt: skip


def storage_get(cfg: dict, key: str, path: Path, force: bool = False) -> None:
    if path.exists() and not force:
        raise Fail(f"{path} exists (use --force to replace it)")
    resp = _s3(cfg, "GET", _storage_key(key))
    part = path.with_name(path.name + ".part")
    digest = hashlib.sha256()
    try:
        with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as fh:
            while chunk := resp.read(1 << 20):
                digest.update(chunk)
                fh.write(chunk)
        want = resp.headers.get("x-amz-meta-sha256")
        if want and want != digest.hexdigest():
            raise Fail(f"{key} arrived damaged: its checksum doesn't match")
        os.replace(part, path)
    finally:
        part.unlink(missing_ok=True)


def storage_list(cfg: dict, prefix: str = "") -> list[tuple[str, str, int]]:
    """[(modified, key, bytes)], oldest first."""
    from xml.etree import ElementTree

    out, token = [], ""
    while True:
        query = {"list-type": "2", "prefix": prefix}
        if token:
            query["continuation-token"] = token
        root = ElementTree.fromstring(_s3(cfg, "GET", query=query).read())
        ns = root.tag.partition("}")[0] + "}" if root.tag.startswith("{") else ""
        for item in root.iter(f"{ns}Contents"):
            out.append((item.findtext(f"{ns}LastModified") or "", item.findtext(f"{ns}Key") or "",
                        int(item.findtext(f"{ns}Size") or 0)))  # fmt: skip
        token = root.findtext(f"{ns}NextContinuationToken") or ""
        if not token:
            return sorted(out)


def _storage_set(opts) -> None:
    import getpass

    need_root()

    def ask(value, prompt, default=""):
        if value:
            return value
        shown = f" [{default}]" if default else ""
        return input(f"{prompt}{shown}: ").strip() or default

    cfg = {
        "endpoint": ask(opts.endpoint, "Endpoint, e.g. https://s3.eu-central-1.amazonaws.com"),
        "bucket": ask(opts.bucket, "Bucket"),
        "region": ask(opts.region, "Region", "us-east-1"),
        "access_key": ask(opts.access_key, "Access key"),
    }
    # Never an argument: it would sit in `ps` output and shell history.
    cfg["secret_key"] = (getpass.getpass("Secret key (input hidden): ") if sys.stdin.isatty()
                         else sys.stdin.readline()).strip()  # fmt: skip
    url = urllib.parse.urlsplit(cfg["endpoint"])
    if url.scheme not in ("https", "http") or not url.hostname:
        raise Fail("the endpoint must look like https://s3.example.com")
    if url.scheme == "http" and not opts.allow_http:
        raise Fail("the endpoint must use https (or pass --allow-http on a private network)")
    if not all(cfg.values()) or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,62}", cfg["bucket"]):
        raise Fail("bucket, region, access key and secret key are all needed")
    _storage_test(cfg)  # before saving: a typo shouldn't replace what works
    tmp = STORAGE_FILE.with_suffix(".tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
        json.dump(cfg, fh, indent=2)
    try:
        os.chown(tmp, 0, grp.getgrnam(AGENT_USER).gr_gid)
    except KeyError:
        pass
    os.chmod(tmp, 0o640)
    os.replace(tmp, STORAGE_FILE)
    ok(f"saved in {STORAGE_FILE}; these keys never leave this server")


def _storage_test(cfg: dict) -> None:
    with tempfile.TemporaryDirectory() as folder:
        out, back = Path(folder) / "out", Path(folder) / "back"
        out.write_text("NexGuard storage test\n")
        key = f"nexguard-test/{os.uname().nodename or 'server'}.txt"
        storage_put(cfg, out, key)
        storage_get(cfg, key, back)
        if back.read_bytes() != out.read_bytes():
            raise Fail("the test file came back different")
    ok(f"wrote and read a test file in {cfg['bucket']}")


def cmd_storage(opts) -> None:
    """S3-compatible storage for backups, used by the backup templates."""
    if opts.op == "set":
        _storage_set(opts)
    elif opts.op == "off":
        need_root()
        STORAGE_FILE.unlink(missing_ok=True)
        ok("storage forgotten (files already uploaded stay there)")
    elif opts.op == "test":
        _storage_test(_storage())
    elif opts.op == "put":
        storage_put(_storage(), Path(opts.file), opts.key)
        ok(f"uploaded {opts.key}")
    elif opts.op == "get":
        storage_get(_storage(), opts.key, Path(opts.file), opts.force)
        ok(f"downloaded {opts.file}, checksum verified")
    elif opts.op == "latest":
        rows = storage_list(_storage(), opts.prefix)
        if not rows:
            raise Fail(f"nothing stored under {opts.prefix!r}")
        print(rows[-1][1])
    else:
        for modified, key, size in storage_list(_storage(), opts.prefix):
            print(f"{modified[:19]}  {size:>12}  {key}")


# --------------------------------------------------------------------------- git deploys


def cmd_app(opts) -> None:
    data = load()
    apps = data.setdefault("apps", {})
    if opts.op == "add":
        name = check_name(opts.name, "app")
        if name in apps and not opts.force:
            raise Fail(f"app {name!r} exists (use --force to replace)")
        if not BRANCH_RE.match(opts.branch):
            raise Fail(f"{opts.branch!r} is not a valid branch name")
        path = os.path.abspath(opts.path)
        user = opts.user or ""
        if user:
            if not USER_RE.match(user):
                raise Fail(f"{user!r} is not a valid user name")
            if user == "root":
                warn("deploys will run as root; a dedicated deploy user is safer")
        if bool(opts.deploy) == bool(opts.dashboard_steps):
            raise Fail("choose one: --deploy SCRIPT (kept on this server) or --dashboard-steps")
        body: dict = {"repo": opts.repo, "branch": opts.branch, "path": path,
                      "timeout": opts.timeout}  # fmt: skip
        if user:
            body["user"] = user
        if opts.deploy:
            body["script"] = shlex.split(opts.deploy)
        else:
            body["dashboard_steps"] = True
            warn(f"dashboard Admins can now run any deploy steps in {path} as "
                 f"{user or AGENT_USER}")  # fmt: skip
        apps[name] = body
        save(data)
        ok(f"app {name} added; check repo access with: sudo smctl app test {name}")
    elif opts.op == "rm":
        if apps.pop(opts.name, None) is None:
            raise Fail(f"no app named {opts.name!r}")
        save(data)
        ok(f"app {opts.name} removed (its folder is left as it is)")
    elif opts.op == "test":
        app = apps.get(opts.name)
        if app is None:
            raise Fail(f"no app named {opts.name!r}")
        need_root()
        user = app.get("user") or AGENT_USER
        code, out = run(["git", "ls-remote", "--heads", app["repo"], app.get("branch", "main")],
                        timeout=60, user=user)  # fmt: skip
        if code == 0 and out.strip():
            ok(f"{user} can read {app['repo']} ({out.split()[0][:12]} on {app.get('branch')})")
        elif code == 0:
            bad(f"{app['repo']} has no branch {app.get('branch')!r}")
        else:
            bad(f"{user} can't read {app['repo']}: {out.splitlines()[-1] if out else code}")
            print(dim("  give that user a deploy key (ssh) or a token in the URL (https)"))


def _git(path: Path, *args: str, check: bool = True, capture: bool = False):
    argv = ["git", "-C", str(path), *args]
    if capture:
        p = subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        if check and p.returncode != 0:
            raise Fail(f"git {args[0]} failed: {(p.stderr or p.stdout).strip()}")
        return p
    _say(f"$ git {shlex.join(args)}")
    code = subprocess.run(argv, stdin=subprocess.DEVNULL).returncode
    if check and code != 0:
        raise Fail(f"git {args[0]} failed (exit {code})")
    return code


def deploy_run(name: str, request: dict, apps_dir: Path | None = None) -> int:
    """Check out a commit of app `name` and run its deploy. Runs as the app's user.
    Trusts APPS_DIR for repo, branch, folder and script; from the request only the commit
    (a full sha, which must be on the branch) and, if the app allows it, the steps."""
    spec_file = (apps_dir or APPS_DIR) / f"{name}.json"
    try:
        spec = json.loads(spec_file.read_text())
    except (OSError, ValueError):
        raise Fail(f"no app {name!r} here ({spec_file})") from None
    sha = str(request.get("sha") or "")
    steps = request.get("steps") or ""
    if sha and not SHA_RE.match(sha):
        raise Fail("the commit must be a full 40-character sha")
    if not isinstance(steps, str):
        raise Fail("steps must be text")
    if steps and not spec.get("dashboard_steps"):
        raise Fail(f"app {name} runs its own deploy script; steps from the dashboard are off")
    if spec.get("dashboard_steps") and not steps.strip():
        raise Fail("no deploy steps were sent")
    branch, path = spec["branch"], Path(spec["path"])
    os.environ["GIT_TERMINAL_PROMPT"] = "0"  # never hang asking for a password

    if not (path / ".git").exists():
        if path.exists() and any(path.iterdir()):
            raise Fail(f"{path} isn't a git checkout and isn't empty")
        _say(f"== First deploy: cloning {spec['repo']} ({branch})")
        _say(f"$ git clone --branch {branch} {spec['repo']} {path}")
        code = subprocess.run(["git", "clone", "--branch", branch, spec["repo"], str(path)],
                              stdin=subprocess.DEVNULL).returncode  # fmt: skip
        if code != 0:
            raise Fail(f"git clone failed (exit {code})")
    previous = _git(path, "rev-parse", "HEAD", check=False, capture=True).stdout.strip()

    _say(f"\n== Fetching {branch}")
    _git(path, "fetch", "--prune", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
    tip = _git(path, "rev-parse", f"refs/remotes/origin/{branch}", capture=True).stdout.strip()
    target = sha or tip
    if sha:
        if _git(path, "cat-file", "-e", f"{sha}^{{commit}}", check=False, capture=True).returncode:
            raise Fail(f"commit {sha[:12]} isn't in {spec['repo']}")
        on_branch = _git(path, "merge-base", "--is-ancestor", sha, tip, check=False, capture=True)
        if on_branch.returncode != 0:
            raise Fail(f"commit {sha[:12]} isn't on {branch}: only commits on the branch deploy")
    dirty = _git(path, "status", "--porcelain", "--untracked-files=no", capture=True).stdout
    if dirty.strip():
        raise Fail("files in the checkout were changed by hand; commit or undo them first:\n"
                   + dirty.rstrip())  # fmt: skip
    _say(f"\n== Checking out {target[:12]}" + (f" (was {previous[:12]})" if previous else ""))
    _git(path, "-c", "advice.detachedHead=false", "checkout", "--quiet", "--detach", target)
    summary = _git(path, "log", "-1", "--format=%h %s (%an)", target, capture=True).stdout
    _say(summary.strip())

    env = {**os.environ, "NEXGUARD_APP": name, "NEXGUARD_SHA": target,
           "NEXGUARD_PREVIOUS_SHA": previous, "NEXGUARD_BRANCH": branch}  # fmt: skip
    if steps:
        shell = shutil.which("bash")
        # -e: stop at the first failing step; pipefail: a failing pipe counts too.
        argv = [shell, "-eo", "pipefail", "-c", steps] if shell else ["/bin/sh", "-ec", steps]
        _say("\n== Deploy steps (from the dashboard)")
    else:
        argv = list(spec["script"])
        if not argv[0].startswith("/"):
            argv[0] = str(path / argv[0])
        _say(f"\n== {shlex.join(argv)}")
    code = subprocess.run(argv, cwd=path, env=env, stdin=subprocess.DEVNULL).returncode
    _say(f"\n{'Deployed' if code == 0 else 'Deploy failed'}: {target[:12]} (exit {code})")
    return code


def cmd_deploy_run(opts) -> None:
    raw = sys.stdin.read(64 * 1024)
    try:
        request = json.loads(raw or "{}")
    except ValueError:
        raise Fail("the deploy request isn't JSON") from None
    code = deploy_run(opts.name, request if isinstance(request, dict) else {})
    if code:
        raise SystemExit(code)


# --------------------------------------------------------------------------- detection

KNOWN_UNITS = re.compile(
    r"^(nginx|apache2|httpd|caddy|haproxy|traefik|postgresql(@[\w.-]+)?|mysql|mysqld|mariadb|"
    r"mongod|redis(-server)?|valkey(-server)?|memcached|rabbitmq-server|php[\d.]*-fpm|"
    r"gunicorn[\w@.-]*|uvicorn[\w@.-]*|daphne[\w@.-]*|celery[\w@.-]*|supervisor|"
    r"elasticsearch|opensearch|minio|docker|pm2-[\w.-]+)\.service$"
)
IGNORE_UNITS = re.compile(
    r"^(server-monitor-agent|ssh|sshd|cron|systemd-.*|getty@.*|user@.*)\.service$"
)
VERSION_COMMANDS = {
    "nginx": ["nginx", "-v"],
    "apache2": ["apache2", "-v"],
    "httpd": ["httpd", "-v"],
    "caddy": ["caddy", "version"],
    "haproxy": ["haproxy", "-v"],
    "postgresql": ["psql", "--version"],
    "mysql": ["mysql", "--version"],
    "mariadb": ["mariadb", "--version"],
    "redis-server": ["redis-server", "--version"],
    "redis": ["redis-server", "--version"],
    "mongod": ["mongod", "--version"],
    "docker": ["docker", "--version"],
    "memcached": ["memcached", "-V"],
}
LOG_CANDIDATES = [
    ("syslog", "/var/log/syslog"),
    ("messages", "/var/log/messages"),
    ("nginx_error", "/var/log/nginx/error.log"),
    ("nginx_access", "/var/log/nginx/access.log"),
    ("apache_error", "/var/log/apache2/error.log"),
    ("apache_access", "/var/log/apache2/access.log"),
    ("httpd_error", "/var/log/httpd/error_log"),
    ("mysql_error", "/var/log/mysql/error.log"),
    ("redis", "/var/log/redis/redis-server.log"),
    ("mongod", "/var/log/mongodb/mongod.log"),
]
SAFE_ACTIONS = {
    "disk_usage": {
        "description": "Filesystem usage (df -h)",
        "command": ["df", "-h"],
        "timeout": 30,
    },
    "top_processes": {
        "description": "Processes by CPU",
        "command": ["ps", "-eo", "pid,user,pcpu,pmem,etime,comm", "--sort=-pcpu"],
        "timeout": 30,
    },
}


@dataclass
class Found:
    section: str  # services | logs | actions
    name: str
    body: object
    note: str = ""


def _service_name(unit: str) -> str:
    base = unit.removesuffix(".service").replace("@", "-")
    return re.sub(r"[^A-Za-z0-9_.-]", "-", base)[:64]


def detect_systemd(runner=run) -> list[Found]:
    if not shutil.which("systemctl") and runner is run:
        return []
    code, out = runner(
        ["systemctl", "list-units", "--type=service", "--state=running", "--no-legend", "--plain"]
    )
    if code != 0:
        return []
    units = [ln.split()[0] for ln in out.splitlines() if ln.strip()]
    units = [u for u in units if u.endswith(".service") and not IGNORE_UNITS.match(u)]
    if not units:
        return []
    # Units an admin installed under /etc/systemd/system are almost always their own apps.
    code, out = runner(["systemctl", "show", "-p", "Id", "-p", "FragmentPath", *units])
    custom, current = set(), None
    for line in out.splitlines():
        key, _, value = line.partition("=")
        if key == "Id":
            current = value
        elif key == "FragmentPath" and value.startswith("/etc/systemd/system/") and current:
            custom.add(current)
    found = []
    for unit in units:
        if not (KNOWN_UNITS.match(unit) or unit in custom):
            continue
        if not UNIT_RE.match(unit.removesuffix(".service")):
            continue
        name = _service_name(unit)
        body: dict = {"kind": "systemd", "unit": unit.removesuffix(".service")}
        base = name.split("-")[0] if name.startswith("postgresql") else name
        if base in VERSION_COMMANDS:
            body["version_command"] = VERSION_COMMANDS[base]
        found.append(Found("services", name, body, "custom unit" if unit in custom else ""))
    return found


def _agent_in_group(group: str) -> bool:
    try:
        return AGENT_USER in grp.getgrnam(group).gr_mem
    except KeyError:
        return False


def detect_docker(runner=run) -> list[Found]:
    if not shutil.which("docker") and runner is run:
        return []
    code, out = runner(["docker", "ps", "--format", "{{.Names}}"])
    if code != 0:
        return []
    found = []
    for name in out.split():
        found.append(Found("services", _service_name(name), {"kind": "docker", "unit": name}))
    return found


def detect_logs(exists=os.path.isfile) -> list[Found]:
    found = [Found("logs", n, p) for n, p in LOG_CANDIDATES if exists(p)]
    pg = (
        sorted(Path("/var/log/postgresql").glob("postgresql-*-main.log"))
        if exists is os.path.isfile
        else []
    )
    if pg:
        found.append(Found("logs", "postgresql", str(pg[-1])))
    return found


def detect(runner=run) -> tuple[list[Found], list[str]]:
    notes = []
    found = detect_systemd(runner)
    docker = detect_docker(runner)
    if docker and not _agent_in_group("docker"):
        notes.append(
            f"{len(docker)} docker container(s) found. Monitoring them needs the agent in the "
            "`docker` group, which is root-equivalent. Opt in with: sudo smctl docker enable"
        )
    else:
        found += docker
    found += detect_logs()
    found += [Found("actions", n, dict(b), "safe, read-only") for n, b in SAFE_ACTIONS.items()]
    return found, notes


# --------------------------------------------------------------------------- commands


def cmd_detect(opts) -> None:
    found, notes = detect()
    data = load() if CONF.exists() else {}
    new = [f for f in found if f.name not in data.get(f.section, {})]
    head("Detected on this server")
    if not found:
        print(dim("  nothing recognised; add services by hand with `smctl service add`"))
    for f in found:
        mark = _c("2", "· have") if f not in new else _c("32", "+ new ")
        desc = (
            f.body
            if isinstance(f.body, str)
            else f.body.get("unit") or " ".join(f.body.get("command", []))
        )
        extra = f"  {dim(f.note)}" if f.note else ""
        print(f"  {mark}  {f.section[:-1]:<8} {f.name:<22} {dim(desc)}{extra}")
    for n in notes:
        warn(n)
    if not opts.apply:
        if new:
            print(dim("\n  Add them with: sudo smctl detect --apply"))
        return
    if not new:
        ok("nothing new to add")
        return
    for f in new:
        data.setdefault(f.section, {})[f.name] = f.body
    save(data, restart=not opts.no_restart)
    ok(f"added {len(new)} item(s)")
    print(
        dim(
            "  Make a service restartable from the dashboard: sudo smctl service restartable <name> on"
        )
    )


def relay_host(data: dict) -> str:
    return urllib.parse.urlsplit(data.get("main", {}).get("redis_url", "")).hostname or "?"


def cmd_list(opts) -> None:
    data = load()
    head(f"Reporting through relay {relay_host(data)}")
    head("\nServices")
    for name, s in data.get("services", {}).items():
        flags = " restartable" if s.get("restartable") else ""
        print(
            f"  {name:<22} {s.get('kind', 'systemd'):<8} {dim(s.get('unit') or s.get('url') or name)}{_c('36', flags)}"
        )
    if not data.get("services"):
        print(dim("  none: sudo smctl detect --apply, or sudo smctl service add <name>"))
    head("\nLogs")
    for name, path in data.get("logs", {}).items():
        print(f"  {name:<22} {dim(path)}")
    if not data.get("logs"):
        print(dim("  none: sudo smctl log add <name> <path>"))
    head("\nActions")
    for name, a in data.get("actions", {}).items():
        argv = a.get("command", [])
        sudo = _c("36", " (root)") if argv[:2] == ["sudo", "-n"] else ""
        print(f"  {name:<22} {dim(shlex.join(argv[2:] if sudo else argv))}{sudo}")
    if not data.get("actions"):
        print(dim("  none: sudo smctl action add deploy -- /opt/deploy/deploy.sh"))
    shell = data.get("shell", {}).get("enabled", False)
    print(_c("1", "\nFree-form shell: ") + ("on" if shell else "off"))
    head("\nApps (git deploys)")
    for name, a in data.get("apps", {}).items():
        how = "dashboard steps" if a.get("dashboard_steps") else shlex.join(a.get("script", []))
        print(f"  {name:<22} {dim(a.get('repo', ''))} {a.get('branch', 'main')} -> {a.get('path')}"
              f" {dim('as ' + (a.get('user') or AGENT_USER) + ', ' + how)}")  # fmt: skip
    if not data.get("apps"):
        print(dim("  none: sudo smctl app add <name> --repo URL --path DIR --dashboard-steps"))
    tasks = enabled_tasks(data)
    print(_c("1", "Server tasks: ") + (", ".join(tasks) if tasks else "off (sudo smctl tasks on)"))


def cmd_service(opts) -> None:
    data = load()
    services = data.setdefault("services", {})
    if opts.op == "add":
        name = check_name(opts.name, "service")
        if name in services and not opts.force:
            raise Fail(f"service {name!r} exists (use --force to replace)")
        if opts.kind not in SERVICE_KINDS:
            raise Fail(f"--kind must be one of {', '.join(SERVICE_KINDS)}")
        body: dict = {"kind": opts.kind, "unit": opts.unit or name}
        if opts.kind in ("systemd", "docker", "pm2") and not UNIT_RE.match(body["unit"]):
            raise Fail(f"unit {body['unit']!r}: use letters, digits and _ . : @ - only")
        if opts.kind == "http":
            body = {"kind": "http", "url": opts.unit or ""}
            if not body["url"].startswith(("http://", "https://")):
                raise Fail("http services need --unit http(s)://host/health")
        if opts.restartable:
            if opts.kind not in ("systemd", "docker", "pm2"):
                raise Fail(f"{opts.kind} services can't be restarted by the agent")
            body["restartable"] = True
        if opts.version_command:
            body["version_command"] = shlex.split(opts.version_command)
        if opts.version_file:
            body["version_file"] = opts.version_file
        services[name] = body
        save(data)
        ok(f"service {name} added")
    elif opts.op == "rm":
        if services.pop(opts.name, None) is None:
            raise Fail(f"no service named {opts.name!r}")
        save(data)
        ok(f"service {opts.name} removed")
    elif opts.op == "restartable":
        svc = services.get(opts.name)
        if svc is None:
            raise Fail(f"no service named {opts.name!r}")
        on = opts.state == "on"
        if on and svc.get("kind", "systemd") not in ("systemd", "docker", "pm2"):
            raise Fail(f"{svc.get('kind')} services can't be restarted by the agent")
        svc["restartable"] = on
        save(data)
        ok(f"{opts.name}: restart button {'enabled' if on else 'disabled'}")


def cmd_log(opts) -> None:
    data = load()
    logs = data.setdefault("logs", {})
    if opts.op == "add":
        name = check_name(opts.name, "log")
        path = os.path.abspath(opts.path)
        if not os.path.isfile(path):
            warn(f"{path} does not exist yet; adding anyway")
        else:
            code, _ = run(["test", "-r", path], user=AGENT_USER)
            if code != 0:
                warn(f"the agent user can't read {path}; tailing will fail until it can")
        logs[name] = path
        save(data)
        ok(f"log {name} → {path}")
    else:
        if logs.pop(opts.name, None) is None:
            raise Fail(f"no log named {opts.name!r}")
        save(data)
        ok(f"log {opts.name} removed")


def cmd_action(opts) -> None:
    data = load()
    actions = data.setdefault("actions", {})
    if opts.op == "add":
        name = check_name(opts.name, "action")
        if name in RESERVED:
            raise Fail(f"{name!r} is a built-in action name")
        if name in actions and not opts.force:
            raise Fail(f"action {name!r} exists (use --force to replace)")
        argv = list(opts.command)
        if not argv:
            raise Fail("give the command after --, e.g. smctl action add deploy -- /opt/deploy.sh")
        if opts.sudo:
            if not argv[0].startswith("/"):
                resolved = shutil.which(argv[0])
                if not resolved:
                    raise Fail(f"{argv[0]}: not found; use an absolute path with --sudo")
                argv[0] = resolved
            if any(_SUDO_UNSAFE.search(a) for a in argv):
                raise Fail(
                    "--sudo commands can't contain spaces, quotes or , : = \\ * ? in arguments; wrap them in a script"
                )
            argv = ["sudo", "-n", *argv]
        elif not shutil.which(argv[0]) and not os.path.exists(argv[0]):
            warn(f"{argv[0]} not found on this server yet")
        body: dict = {"command": argv, "timeout": opts.timeout}
        if opts.description:
            body["description"] = opts.description
        if opts.cwd:
            body["cwd"] = opts.cwd
        actions[name] = body
        save(data)
        ok(f"action {name} added{' (runs as root via sudo)' if opts.sudo else ''}")
    elif opts.op == "rm":
        if actions.pop(opts.name, None) is None:
            raise Fail(f"no action named {opts.name!r}")
        save(data)
        ok(f"action {opts.name} removed")
    elif opts.op == "test":
        act = actions.get(opts.name)
        if act is None:
            raise Fail(f"no action named {opts.name!r}")
        print(dim(f"$ {shlex.join(act['command'])}   (as {AGENT_USER})"))
        need_root()
        p = subprocess.run(
            ["runuser", "-u", AGENT_USER, "--", *act["command"]]
            if shutil.which("runuser")
            else act["command"],
            cwd=act.get("cwd"),
            timeout=act.get("timeout", 300),
        )
        (ok if p.returncode == 0 else bad)(f"exit {p.returncode}")


def cmd_shell(opts) -> None:
    data = load()
    data.setdefault("shell", {})["enabled"] = opts.state == "on"
    if opts.state == "on":
        warn("free-form shell lets dashboard Admins run any command as the agent user")
    save(data)
    ok(f"free-form shell {opts.state}")


def cmd_probes(opts) -> None:
    """Let the dashboard assign HTTP/TCP checks to run from this server."""
    data = load()
    data.setdefault("probes", {})["enabled"] = opts.state == "on"
    if opts.state == "on":
        warn(
            "dashboard Admins can now have this server fetch URLs and open TCP connections, "
            "including internal ones (cloud metadata addresses are always refused)"
        )
    save(data)
    ok(f"uptime probes {opts.state}")


def _docker_control(opts) -> None:
    if opts.value not in ("on", "off"):
        raise Fail("usage: smctl docker control on|off")
    data = load()
    if opts.value == "on":
        if not data.get("docker", {}).get("names"):
            raise Fail("let the agent see containers first: sudo smctl docker enable")
        warn("dashboard Operators can now read every container's log and restart containers")
    data.setdefault("docker", {})["control"] = opts.value == "on"
    save(data)
    ok(f"container logs and restart {opts.value}")


def cmd_docker(opts) -> None:
    need_root()
    if opts.state == "control":
        _docker_control(opts)
        return
    if opts.state == "enable":
        warn("the docker group is root-equivalent: dashboard actions could control the host")
        run(["usermod", "-aG", "docker", AGENT_USER])
        ok(f"{AGENT_USER} added to the docker group; now run: sudo smctl detect --apply")
    else:
        run(["gpasswd", "-d", AGENT_USER, "docker"])
        ok(f"{AGENT_USER} removed from the docker group")
    # Container names (and stopped containers) on the dashboard need `docker ps`.
    data = load()
    data.setdefault("docker", {})["names"] = opts.state == "enable"
    if opts.state == "disable":
        data["docker"]["control"] = False
    save(data, restart=False)
    restart_agent()


def _read_connection_string(opts) -> str:
    """Hidden prompt (or stdin): a connection string on the command line would sit in
    `ps` output and shell history, readable by other users of this server."""
    if opts.redis_url and opts.redis_url != "-":
        warn(
            "the connection string was passed as an argument, so it's in your shell history; "
            "next time run `sudo smctl connect` and paste it when asked"
        )
        return opts.redis_url.strip()
    if opts.redis_url == "-" or not sys.stdin.isatty():
        return sys.stdin.readline().strip()
    import getpass

    return getpass.getpass(
        "Paste the connection string from the dashboard (input hidden): "
    ).strip()


def cmd_connect(opts) -> None:
    url = _read_connection_string(opts)
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("rediss", "redis") or not parts.username or not parts.password:
        raise Fail(
            "expected the connection string from the dashboard: rediss://sm-<id>:<password>@host:6379/?key=..."
        )
    if "key=" not in parts.query:
        warn(
            "this connection string has no signing key: commands won't be verified. "
            "Rotate the server's credentials in the dashboard to get a signed one."
        )
    data = load()
    data.setdefault("main", {})["redis_url"] = url
    data["main"].pop("server_id", None)  # derived from the username
    save(data)
    ok(f"connected as {parts.username}; check with: sudo smctl doctor")


def _heartbeat() -> tuple[bool, str]:
    if not AGENT_PY.exists():
        return False, "agent not installed"
    python = str(AGENT_PYTHON) if AGENT_PYTHON.exists() else sys.executable
    code, out = run([python, str(AGENT_PY), "-c", str(CONF), "--once"], timeout=30, user=AGENT_USER)
    last = out.splitlines()[-1] if out else ""
    return code == 0, last


def _job_ping(name: str, status: str, exit_code: int | None = None) -> tuple[bool, str]:
    if not AGENT_PY.exists():
        return False, "agent not installed"
    python = str(AGENT_PYTHON) if AGENT_PYTHON.exists() else sys.executable
    argv = [python, str(AGENT_PY), "-c", str(CONF), "--job-ping", name, "--job-status", status]
    if exit_code is not None:
        argv += ["--job-exit-code", str(exit_code)]
    code, out = run(argv, timeout=30, user=AGENT_USER)
    return code == 0, out


def cmd_ping(opts) -> None:
    """Tell the dashboard a cron job ran (a Heartbeat monitor with the same name)."""
    # The agent's own user may too: scripts sent from the dashboard run as it.
    if pwd.getpwuid(os.geteuid()).pw_name != AGENT_USER:
        need_root()
    status = "fail" if opts.fail else "start" if opts.start else "ok"
    sent, out = _job_ping(opts.name, status, opts.exit_code)
    if not sent:
        raise Fail(f"ping not sent: {out}")
    if not opts.quiet:
        ok(f"{opts.name}: {status} sent")


def cmd_run(opts) -> None:
    """Run a command and report start, then success or failure with its exit code.
    Exits with the command's own exit code, so cron still sees failures."""
    need_root()
    if not opts.command:
        raise Fail("usage: smctl run NAME -- COMMAND [ARGS...]")
    _job_ping(opts.name, "start")
    try:
        code = subprocess.run(opts.command).returncode
    except FileNotFoundError:
        code = 127
        bad(f"{opts.command[0]}: not found")
    sent, out = _job_ping(opts.name, "ok" if code == 0 else "fail", None if code == 0 else code)
    if not sent:
        warn(f"the job finished (exit {code}) but the dashboard wasn't told: {out}")
    sys.exit(code)


def cmd_status(opts) -> None:
    data = load()
    code, state = run(["systemctl", "is-active", UNIT])
    _, since = run(["systemctl", "show", "-p", "ActiveEnterTimestamp", "--value", UNIT])
    head("Server Monitor agent")
    (ok if state == "active" else bad)(
        f"service {state}{dim('  since ' + since) if since and state == 'active' else ''}"
    )
    print(f"    relay      {relay_host(data)}")
    version = (
        next(
            (
                ln.split('"')[1]
                for ln in AGENT_PY.read_text().splitlines()
                if ln.startswith("VERSION")
            ),
            "?",
        )
        if AGENT_PY.exists()
        else "not installed"
    )
    print(f"    agent      {version}")
    print(f"    config     {CONF}")
    n = {k: len(data.get(k, {})) for k in ("services", "logs", "actions")}
    print(
        f"    allowlist  {n['services']} services · {n['logs']} logs · {n['actions']} actions"
        f" · shell {'on' if data.get('shell', {}).get('enabled') else 'off'}"
    )
    _, journal = run(["journalctl", "-u", UNIT, "-n", "30", "--no-pager", "-o", "cat"])
    errors = [ln for ln in journal.splitlines() if "ERROR" in ln or "WARNING" in ln]
    if errors:
        warn("recent problems in the agent log:")
        for ln in errors[-3:]:
            print(dim(f"      {ln[-140:]}"))
    if state != "active":
        print(dim("\n  Try: sudo smctl doctor"))


def cmd_doctor(opts) -> None:
    need_root()
    head("Checking the Server Monitor agent")
    problems = 0
    try:
        data = load()
        validate_text(CONF.read_text())
        ok("config is valid")
    except Fail as exc:
        bad(str(exc))
        return
    code, state = run(["systemctl", "is-active", UNIT])
    if state == "active":
        ok("agent service is running")
    else:
        problems += 1
        bad(f"agent service is {state}: sudo systemctl start {UNIT}; journalctl -u {UNIT}")
    python = str(AGENT_PYTHON) if AGENT_PYTHON.exists() else sys.executable
    code, out = run([python, str(AGENT_PY), "-c", str(CONF), "--ping"], timeout=30)
    if code == 0:
        ok(f"relay {relay_host(data)} reachable, credentials accepted")
    else:
        problems += 1
        hint = (
            " Rotate them in the dashboard, then: sudo smctl connect '<new string>'"
            if code == 3
            else " (DNS, outbound firewall on port 6379, or TLS?)"
        )
        bad((out.splitlines() or ["relay check failed"])[-1] + hint)
    sent, detail = _heartbeat()
    if sent:
        ok("heartbeat delivered to the dashboard's mailbox")
    else:
        problems += 1
        bad(f"heartbeat failed: {detail}")
    for name, path in data.get("logs", {}).items():
        if run(["test", "-r", path], user=AGENT_USER)[0] != 0:
            problems += 1
            bad(f"log {name}: {AGENT_USER} cannot read {path}")
    for name, svc in data.get("services", {}).items():
        if svc.get("kind", "systemd") == "systemd":
            c, _ = run(["systemctl", "cat", f"{svc.get('unit', name)}.service"])
            if c != 0:
                problems += 1
                bad(f"service {name}: systemd unit {svc.get('unit')} not found")
        if svc.get("restartable") and svc.get("kind") == "docker" and not _agent_in_group("docker"):
            problems += 1
            bad(f"service {name}: restart needs `sudo smctl docker enable`")
    if health_on(data) or security_on(data):
        try:
            age = time.time() - (HEALTH_DIR / "health.json").stat().st_mtime
        except OSError:
            age = None
        if age is None or age > 3 * 3600:
            problems += 1
            bad("health facts are out of date: systemctl status server-monitor-collect.timer")
        else:
            ok("health facts are collected every hour")
    rules = sudo_rules(data)
    if rules and (not SUDOERS.exists() or any(r not in SUDOERS.read_text() for r in rules)):
        problems += 1
        bad("sudo rules are out of date; fix with: sudo smctl sync")
    elif rules:
        ok(f"sudo rules in place for {len(rules)} command(s)")
    print()
    if problems:
        bad(f"{problems} problem(s) found")
        raise SystemExit(1)
    ok("everything looks good")


def cmd_sync(opts) -> None:
    need_root()
    data = load()
    sync_sudoers(data)
    restart_agent()


def cmd_edit(opts) -> None:
    need_root()
    editor = os.environ.get("EDITOR") or shutil.which("nano") or shutil.which("vi") or "vi"
    original = CONF.read_text()
    with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as fh:
        fh.write(original)
        tmp = fh.name
    try:
        while True:
            subprocess.run([*shlex.split(editor), tmp])
            text = Path(tmp).read_text()
            if text == original:
                print(dim("  no changes"))
                return
            try:
                validate_text(text)
                break
            except (Fail, tomllib.TOMLDecodeError) as exc:
                bad(str(exc))
                if input("  Edit again? [Y/n] ").strip().lower() == "n":
                    raise Fail("discarded; nothing changed") from None
        CONF.write_text(text)
        sync_sudoers(tomllib.loads(text))
        restart_agent()
    finally:
        os.unlink(tmp)


def cmd_logs(opts) -> None:
    os.execvp(
        "journalctl",
        [
            "journalctl",
            "-u",
            UNIT,
            "-n",
            str(opts.lines),
            "--no-pager",
            *(["-f"] if opts.follow else []),
        ],
    )


def cmd_restart(opts) -> None:
    need_root()
    restart_agent()


def _source() -> dict:
    """Where this agent was installed from (written by the installer, root-owned)."""
    source = {"SM_REPO": "sabbir-mahmud/servers-monitor", "SM_REF": "main"}
    try:
        for line in (PREFIX / "source").read_text().splitlines():
            key, _, value = line.partition("=")
            if key in source and value:
                source[key] = value
    except OSError:
        pass
    return source


def _upgrade(ref: str | None, sums: str | None, capture: bool = False) -> tuple[int, str]:
    """Run install.sh for `ref` from the recorded repository, verified against `sums`
    (None = unverified). Returns (exit code, output if captured)."""
    source = _source()
    if ref:
        source["SM_REF"] = ref
    url = (
        f"https://raw.githubusercontent.com/{source['SM_REPO']}/{source['SM_REF']}/agent/install.sh"
    )
    print(dim(f"  fetching installer from {url}"))
    try:
        script = urllib.request.urlopen(url, timeout=30).read()
    except OSError as exc:
        raise Fail(f"could not download the installer: {exc}") from None
    env = {**os.environ, **source}
    if sums:
        import hashlib

        parsed = dict(part.split("=", 1) for part in sums.split(",") if "=" in part)
        if hashlib.sha256(script).hexdigest() != parsed.get("install"):
            raise Fail(
                "install.sh from GitHub doesn't match the dashboard's checksum; refusing to run it"
            )
        env["SM_SUMS"] = sums
    else:
        env["SM_ALLOW_UNVERIFIED"] = "1"
    env["SM_UPGRADE"] = "1"  # keep the current login without asking
    if not capture:
        return subprocess.run(["bash", "-s"], input=script, env=env).returncode, ""
    try:
        p = subprocess.run(["bash", "-s"], input=script, env=env, capture_output=True, timeout=1100)
    except subprocess.TimeoutExpired:
        return 124, "the installer timed out\n"
    return p.returncode, (p.stdout + p.stderr).decode("utf-8", errors="replace")


def read_upgrade_request(path: Path | None = None) -> dict:
    """Read and delete the request the agent wrote. The agent user owns that directory, so
    the file is untrusted: never follow a link (it could point root at /etc/shadow), refuse
    anything but a small single-linked regular file, never echo its content, and validate
    every field."""
    path = path or UPGRADE_REQUEST
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise Fail("no upgrade request waiting") from None
    except OSError:
        path.unlink(missing_ok=True)
        raise Fail("the upgrade request is not a regular file; ignored") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > 4096:
            raise Fail("the upgrade request is not a small regular file; ignored")
        raw = os.read(fd, 4097)
    finally:
        os.close(fd)
        path.unlink(missing_ok=True)  # handled (or refused) once; the path unit re-arms
    try:
        req = json.loads(raw)
    except ValueError:
        raise Fail("the upgrade request is not valid JSON; ignored") from None
    if not isinstance(req, dict):
        raise Fail("the upgrade request is not a JSON object; ignored")
    cid, ref, sums = req.get("id"), req.get("ref"), req.get("sums")
    if not isinstance(cid, str) or not COMMAND_ID_RE.match(cid):
        raise Fail("the upgrade request has no valid command id; ignored")
    if not isinstance(ref, str) or not REF_RE.match(ref):
        raise Fail("upgrades from the dashboard must name a release tag like v2.3.0")
    if not isinstance(sums, dict) or set(sums) != set(UPGRADE_FILES):
        raise Fail(f"the upgrade request needs checksums for {', '.join(UPGRADE_FILES)}")
    if not all(isinstance(v, str) and SUM_RE.match(v) for v in sums.values()):
        raise Fail("the upgrade request's checksums are not SHA-256 digests")
    return {"id": cid, "ref": ref, "sums": sums}


def report_result(cid: str, code: int, output: str) -> bool:
    """Send the upgrade's outcome as the dashboard job's result, signed by the agent."""
    python = str(AGENT_PYTHON) if AGENT_PYTHON.exists() else sys.executable
    argv = [python, str(AGENT_PY), "-c", str(CONF), "--command-result", cid,
            "--result-status", "succeeded" if code == 0 else "failed",
            "--result-exit-code", str(code)]  # fmt: skip
    if os.geteuid() == 0 and shutil.which("runuser"):
        argv = ["runuser", "-u", AGENT_USER, "--", *argv]
    try:
        p = subprocess.run(argv, input=output.encode(), capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return p.returncode == 0


def upgrade_from_request() -> int:
    """The root side of a dashboard-requested upgrade (server-monitor-upgrade.service)."""
    need_root()
    req = read_upgrade_request()
    if not load().get("agent", {}).get("remote_upgrade", False):
        report_result(req["id"], 1, "rejected: remote upgrades are off on this server\n")
        raise Fail("remote upgrades are off (sudo smctl remote-upgrade on); request ignored")
    sums = ",".join(f"{k}={req['sums'][k]}" for k in UPGRADE_FILES)
    try:
        code, output = _upgrade(req["ref"], sums, capture=True)
    except Fail as exc:
        code, output = 1, f"{exc}\n"
    output = re.sub(r"\x1b\[[0-9;]*m", "", output)  # no colour codes in the job output
    if not report_result(req["id"], code, output):
        warn("upgrade finished but the dashboard could not be told; it will show the job as lost")
    return code


def cmd_upgrade(opts) -> None:
    """Re-run the installer from GitHub, verified against checksums from the dashboard
    (server page → Install / upgrade). Without them, refuse unless --unverified: an
    unverified upgrade runs whatever is on GitHub right now, as root."""
    need_root()
    if opts.from_request:
        raise SystemExit(upgrade_from_request())
    if not opts.sums and not opts.unverified:
        raise Fail(
            "copy the upgrade command from the server's page in the dashboard (it includes "
            "--sums), or pass --unverified to trust GitHub as-is"
        )
    raise SystemExit(_upgrade(opts.ref, opts.sums)[0])


def cmd_remote_upgrade(opts) -> None:
    """Opt in to (or out of) upgrades requested from the dashboard."""
    need_root()
    data = load()
    data.setdefault("agent", {})["remote_upgrade"] = opts.state == "on"
    if opts.state == "on":
        warn(
            "dashboard Admins can now install any release tag of "
            f"{_source()['SM_REPO']} here (verified against the dashboard's checksums)"
        )
    save(data, restart=False)
    if shutil.which("systemctl"):
        verb = ["enable", "--now"] if opts.state == "on" else ["disable", "--now"]
        code, out = run(["systemctl", *verb, UPGRADE_UNITS[0]])
        if code != 0:
            warn(f"could not {verb[0]} {UPGRADE_UNITS[0]}: {out} (upgrade the agent once first)")
    restart_agent()
    ok(f"remote upgrades {opts.state}")


def cmd_uninstall(opts) -> None:
    need_root()
    if (
        not opts.yes
        and input("Remove the Server Monitor agent from this server? [y/N] ").strip().lower() != "y"
    ):
        raise Fail("aborted")
    run(["systemctl", "disable", "--now", UNIT])
    run(["systemctl", "disable", "--now", UPGRADE_UNITS[0]])
    sync_collector({})
    for path in (
        Path(f"/etc/systemd/system/{UNIT}.service"),
        *(Path(f"/etc/systemd/system/{u}") for u in UPGRADE_UNITS),
        SUDOERS,
    ):
        path.unlink(missing_ok=True)
    run(["systemctl", "daemon-reload"])
    shutil.rmtree(PREFIX, ignore_errors=True)
    if opts.purge:
        shutil.rmtree(CONF.parent, ignore_errors=True)
        run(["userdel", AGENT_USER])
        ok("agent, config and user removed")
    else:
        ok(f"agent removed; config kept in {CONF.parent} (use --purge to delete it)")
    Path("/usr/local/bin/smctl").unlink(missing_ok=True)
    print(dim("  Also delete the server in the dashboard so its token is revoked."))


# --------------------------------------------------------------------------- cli


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="smctl",
        description="Manage the Server Monitor agent on this server.",
        epilog="Most commands need sudo. Every change is validated and applied immediately.",
    )
    sub = p.add_subparsers(dest="cmd", required=True, metavar="command")

    sub.add_parser("status", help="is the agent running and connected?").set_defaults(fn=cmd_status)
    sub.add_parser("doctor", help="check config, connectivity, token and permissions").set_defaults(
        fn=cmd_doctor
    )
    d = sub.add_parser("detect", help="find services and logs on this server")
    d.add_argument("--apply", action="store_true", help="add what was found")
    d.add_argument("--no-restart", action="store_true", help=argparse.SUPPRESS)
    d.set_defaults(fn=cmd_detect)
    sub.add_parser("list", help="show services, logs and actions").set_defaults(fn=cmd_list)

    s = sub.add_parser("service", help="add or remove a monitored service")
    ssub = s.add_subparsers(dest="op", required=True)
    sa = ssub.add_parser("add", help="monitor a service")
    sa.add_argument("name")
    sa.add_argument(
        "--kind", default="systemd", help=f"one of {', '.join(SERVICE_KINDS)} (default systemd)"
    )
    sa.add_argument(
        "--unit", help="systemd unit, container, pm2 app, process match or URL (default: name)"
    )
    sa.add_argument(
        "--restartable", action="store_true", help="show a Restart button in the dashboard"
    )
    sa.add_argument("--version-command", help='e.g. "node --version"')
    sa.add_argument("--version-file", help="file whose first line is the version")
    sa.add_argument("--force", action="store_true")
    ssub.add_parser("rm", help="stop monitoring a service").add_argument("name")
    sr = ssub.add_parser("restartable", help="turn the Restart button on or off")
    sr.add_argument("name")
    sr.add_argument("state", choices=["on", "off"])
    s.set_defaults(fn=cmd_service)

    lg = sub.add_parser("log", help="add or remove a tail-able log file")
    lsub = lg.add_subparsers(dest="op", required=True)
    la = lsub.add_parser("add")
    la.add_argument("name")
    la.add_argument("path")
    lsub.add_parser("rm").add_argument("name")
    lg.set_defaults(fn=cmd_log)

    a = sub.add_parser("action", help="add, remove or test a one-click action (deploy, update…)")
    asub = a.add_subparsers(dest="op", required=True)
    aa = asub.add_parser("add", usage="smctl action add NAME [options] -- COMMAND [ARGS...]")
    aa.add_argument("name")
    aa.add_argument("-d", "--description", default="")
    aa.add_argument("-t", "--timeout", type=int, default=600, help="seconds (default 600)")
    aa.add_argument("--cwd", help="working directory")
    aa.add_argument("--sudo", action="store_true", help="run as root (adds an exact sudo rule)")
    aa.add_argument("--force", action="store_true")
    asub.add_parser("rm").add_argument("name")
    asub.add_parser("test", help="run it here, as the agent user").add_argument("name")
    a.set_defaults(fn=cmd_action)

    sh = sub.add_parser("shell", help="allow or forbid free-form shell from the dashboard")
    sh.add_argument("state", choices=["on", "off"])
    sh.set_defaults(fn=cmd_shell)
    tk = sub.add_parser("tasks", help="one-click server tasks: updates, upgrade, cleanup, reboot")
    tk.add_argument("state", choices=["on", "off", "list"])
    tk.add_argument("names", nargs="*", metavar="TASK", help=f"default: all ({', '.join(TASKS)})")
    tk.set_defaults(fn=cmd_tasks)
    ap = sub.add_parser("app", help="git projects the dashboard can deploy")
    apsub = ap.add_subparsers(dest="op", required=True)
    apa = apsub.add_parser("add", help="deploy a git repo into a folder on this server")
    apa.add_argument("name")
    apa.add_argument("--repo", required=True, help="git URL this server can read")
    apa.add_argument("--branch", default="main")
    apa.add_argument("--path", required=True, help="the checkout (created on first deploy)")
    apa.add_argument("--user", help="run git and the deploy as this user (recommended)")
    how = apa.add_mutually_exclusive_group()
    how.add_argument("--deploy", metavar="SCRIPT", help="deploy script kept on this server")
    how.add_argument("--dashboard-steps", action="store_true",
                     help="run the deploy steps written in the dashboard")  # fmt: skip
    apa.add_argument("-t", "--timeout", type=int, default=1800, help="seconds (default 1800)")
    apa.add_argument("--force", action="store_true")
    apsub.add_parser("rm").add_argument("name")
    apsub.add_parser("test", help="can the app's user read the repo?").add_argument("name")
    ap.set_defaults(fn=cmd_app)
    dr = sub.add_parser("deploy-run", help=argparse.SUPPRESS)  # the agent, through sudo
    dr.add_argument("name")
    dr.set_defaults(fn=cmd_deploy_run)
    tr = sub.add_parser("task", help=argparse.SUPPRESS)  # run by the agent through sudo
    tr.add_argument("task", choices=list(TASKS))
    tr.set_defaults(fn=cmd_task)
    pr = sub.add_parser("probes", help="run uptime checks for the dashboard from this server")
    pr.add_argument("state", choices=["on", "off"])
    pr.set_defaults(fn=cmd_probes)
    dk = sub.add_parser("docker", help="let the agent see docker containers (root-equivalent)")
    dk.add_argument("state", choices=["enable", "disable", "control"])
    dk.add_argument("value", nargs="?", metavar="on|off", help="for control: logs and restart")
    dk.set_defaults(fn=cmd_docker)
    he = sub.add_parser("health", help="disk health and fresh update counts (hourly, as root)")
    he.add_argument("state", choices=["on", "off"])
    he.set_defaults(fn=cmd_health)
    se = sub.add_parser("security", help="open ports, SSH sign-ins and firewall (hourly, as root)")
    se.add_argument("state", choices=["on", "off"])
    se.set_defaults(fn=cmd_security)
    co = sub.add_parser("collect", help=argparse.SUPPRESS)  # the timer, and the agent
    co.add_argument("--print", dest="print_only", action="store_true")
    co.set_defaults(fn=cmd_collect)
    st = sub.add_parser("storage", help="S3-compatible storage for backups")
    stsub = st.add_subparsers(dest="op", required=True)
    sts = stsub.add_parser("set", help="where to keep backups (asks for the keys)")
    for flag in ("--endpoint", "--bucket", "--region", "--access-key"):
        sts.add_argument(flag)
    sts.add_argument("--allow-http", action="store_true", help="for storage on a private network")
    stsub.add_parser("test", help="write and read a small file")
    stsub.add_parser("off", help="forget the storage and its keys")
    stp = stsub.add_parser("put", help="upload a file (up to 5 GB)")
    stp.add_argument("file")
    stp.add_argument("key", help="its name in the storage")
    stg = stsub.add_parser("get", help="download a file and verify it")
    stg.add_argument("key")
    stg.add_argument("file")
    stg.add_argument("--force", action="store_true")
    stsub.add_parser("list").add_argument("prefix", nargs="?", default="")
    stsub.add_parser("latest", help="name of the newest file").add_argument("prefix")
    st.set_defaults(fn=cmd_storage)
    t = sub.add_parser("connect", help="install new relay credentials (after rotating them)")
    t.add_argument(
        "redis_url",
        metavar="CONNECTION_STRING",
        nargs="?",
        help="omit to paste it at a hidden prompt (recommended); '-' reads stdin",
    )
    t.set_defaults(fn=cmd_connect)

    sub.add_parser("edit", help="edit agent.toml in $EDITOR, validated before saving").set_defaults(
        fn=cmd_edit
    )
    sub.add_parser("sync", help="rewrite sudo rules from the config and restart").set_defaults(
        fn=cmd_sync
    )
    sub.add_parser("restart", help="restart the agent").set_defaults(fn=cmd_restart)
    lo = sub.add_parser("logs", help="show the agent's own log")
    lo.add_argument("-f", "--follow", action="store_true")
    lo.add_argument("-n", "--lines", type=int, default=50)
    lo.set_defaults(fn=cmd_logs)
    pg = sub.add_parser("ping", help="report that a cron job ran (Heartbeat monitors)")
    pg.add_argument("name")
    pg_state = pg.add_mutually_exclusive_group()
    pg_state.add_argument("--fail", action="store_true", help="the job failed")
    pg_state.add_argument(
        "--start", action="store_true", help="the job is starting (measures runtime)"
    )
    pg.add_argument("--exit-code", type=int, help="the job's exit code (with --fail)")
    pg.add_argument("-q", "--quiet", action="store_true")
    pg.set_defaults(fn=cmd_ping)
    rn = sub.add_parser(
        "run",
        help="run a job and report it (Heartbeat monitors)",
        usage="smctl run NAME -- COMMAND [ARGS...]",
    )
    rn.add_argument("name")
    rn.set_defaults(fn=cmd_run)
    up = sub.add_parser("upgrade", help="install the latest agent from GitHub")
    up.add_argument("--ref", help="branch or tag to install (default: the one installed from)")
    up.add_argument("--sums", help="checksums from the dashboard's upgrade command")
    up.add_argument("--unverified", action="store_true", help="skip checksum verification")
    up.add_argument("--from-request", action="store_true", help=argparse.SUPPRESS)
    up.set_defaults(fn=cmd_upgrade)
    ru = sub.add_parser("remote-upgrade", help="allow upgrades requested from the dashboard")
    ru.add_argument("state", choices=["on", "off"])
    ru.set_defaults(fn=cmd_remote_upgrade)
    u = sub.add_parser("uninstall", help="remove the agent from this server")
    u.add_argument("--purge", action="store_true", help="also delete config and the agent user")
    u.add_argument("-y", "--yes", action="store_true")
    u.set_defaults(fn=cmd_uninstall)
    return p


def main(argv: list[str] | None = None) -> int:
    # Everything after `--` is the action's command, verbatim. Split it off before argparse,
    # whose REMAINDER would otherwise swallow options like --sudo given after the name.
    argv = list(sys.argv[1:] if argv is None else argv)
    command = []
    if "--" in argv:
        i = argv.index("--")
        argv, command = argv[:i], argv[i + 1 :]
    opts = build_parser().parse_args(argv)
    opts.command = command
    try:
        opts.fn(opts)
    except Fail as exc:
        bad(str(exc))
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
