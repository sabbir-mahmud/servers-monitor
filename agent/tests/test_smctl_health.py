"""smctl 2.5: update counts, disk health, the security view and off-site storage."""

import json
import re
import sys
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server_monitor_agent as sma  # noqa: E402
import smctl  # noqa: E402
from test_smctl import env, read  # noqa: E402, F401


@pytest.fixture
def host(env, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(smctl, "HEALTH_DIR", tmp_path / "health")
    monkeypatch.setattr(smctl, "SYSTEMD_DIR", tmp_path / "systemd")
    monkeypatch.setattr(smctl, "STORAGE_FILE", tmp_path / "storage.json")
    (tmp_path / "systemd").mkdir()
    ran = []
    monkeypatch.setattr(smctl, "run", lambda argv, **kw: (ran.append(argv), (0, ""))[1])
    monkeypatch.setattr(smctl, "validate_text", lambda text: None)
    monkeypatch.setattr(smctl, "_quiet", None)  # nothing may run for real
    return ran


# ------------------------------------------------------------------ parsing

APT = """Listing...
libc6/noble-updates,noble-security 2.39-0ubuntu8.4 amd64 [upgradable from: 2.39-0ubuntu8.3]
curl/noble-updates 8.5.0-2ubuntu10.6 amd64 [upgradable from: 8.5.0-2ubuntu10.5]
"""
DNF = """
kernel.x86_64                 5.14.0-503.el9        baseos
openssl-libs.x86_64           1:3.2.2-6.el9_5       baseos
Obsoleting Packages
old.noarch                    1-1                   baseos
"""
ZYPPER = """S | Repository | Name | Current Version | Available Version | Arch
--+------------+------+-----------------+-------------------+-------
v | Main       | vim  | 9.0             | 9.1               | x86_64
"""


def test_update_lists():
    assert smctl.parse_updates("apt", APT) == (["curl", "libc6"], ["libc6"])
    assert smctl.parse_updates("dnf", DNF) == (["kernel", "openssl-libs"], None)
    assert smctl.parse_updates("zypper", ZYPPER) == (["vim"], None)
    assert smctl.parse_updates("apk", "Installed:   Available:\nmusl-1.2.4-r1   < 1.2.5-r0\n")[
        0
    ] == ["musl"]
    assert smctl.parse_updates("pacman", "linux 6.9 -> 6.10\n")[0] == ["linux"]


def only(*names):
    return lambda name: f"/usr/bin/{name}" if name in names else None


def test_an_ordinary_user_never_refreshes_or_downloads(host):
    ran = []

    def runner(argv, timeout):
        ran.append(argv)
        return 0, APT

    got = smctl.collect_updates(root=False, runner=runner, which=only("apt-get"))
    assert got == {"count": 2, "security": 1, "names": ["libc6", "curl"]}  # security first
    assert ran == [["apt", "list", "--upgradable"]]
    assert smctl.collect_updates(root=False, runner=runner, which=only("dnf")) is None
    assert len(ran) == 1


def test_root_refreshes_twice_a_day_and_asks_dnf_for_security(host):
    smctl.HEALTH_DIR.mkdir()
    ran = []

    def apt(argv, timeout):
        ran.append(argv[-1])
        return 0, APT

    for _ in range(2):
        smctl.collect_updates(root=True, runner=apt, which=only("apt-get"))
    assert ran == ["update", "--upgradable", "--upgradable"]

    def dnf(argv, timeout):
        return 100, "openssl.x86_64 3.2 baseos\n" if "--security" in argv else DNF

    got = smctl.collect_updates(root=True, runner=dnf, which=only("dnf"))
    assert (got["count"], got["security"], got["names"][0]) == (2, 1, "openssl")
    assert smctl.collect_updates(root=True, runner=lambda a, t: (1, ""), which=only("dnf")) is None


def test_a_sleeping_disk_is_left_asleep(host):
    row = {"device": "/dev/sda", "ok": False}
    smctl.HEALTH_DIR.mkdir()
    (smctl.HEALTH_DIR / "health.json").write_text(json.dumps({"smart": {"disks": [row]}}))

    def runner(argv, timeout):
        if "--scan" in argv:
            return 0, json.dumps({"devices": [{"name": "/dev/sda"}, {"name": "/dev/sdb"}]})
        assert argv[2:4] == ["-n", "standby"]
        return 2, '{"smartctl": {"messages": [{"string": "Device is in STANDBY mode, exit(2)"}]}}'

    assert smctl.collect_smart(runner, only("smartctl"))["disks"] == [row]  # still failing


def test_disk_health_is_never_guessed(host):
    assert smctl.parse_smart({"model_name": "QEMU HARDDISK"}, "/dev/vda") is None
    ata = {"model_name": "WD Red", "smart_status": {"passed": True}, "temperature": {"current": 34},
           "ata_smart_attributes": {"table": [{"id": 5, "raw": {"value": 12}}, {"id": 9, "raw": {"value": 9}}]}}  # fmt: skip
    assert smctl.parse_smart(ata, "/dev/sda") == {
        "device": "/dev/sda", "model": "WD Red", "ok": True, "notes": "12 reallocated sectors", "temp": 34}  # fmt: skip
    nvme = {"smart_status": {"passed": True},
            "nvme_smart_health_information_log": {"critical_warning": 4, "percentage_used": 103}}  # fmt: skip
    assert smctl.parse_smart(nvme, "/dev/nvme0")["ok"] is False

    def runner(argv, timeout):
        if "--scan" in argv:
            return 0, json.dumps(
                {"devices": [{"name": "/dev/sda", "type": "sat"}, {"name": "/dev/vda"}]}
            )
        return 8, json.dumps(ata if argv[-1] == "/dev/sda" else {})  # a bit mask, not a failure

    got = smctl.collect_smart(runner, only("smartctl"))
    assert got["state"] == "ok" and [d["device"] for d in got["disks"]] == ["/dev/sda"]
    assert smctl.collect_smart(runner, only())["state"] == "missing"
    assert smctl.collect_smart(lambda a, t: (1, ""), only("smartctl"))["state"] == "none"


SS = """tcp   LISTEN 0 4096   127.0.0.1:5432  0.0.0.0:* users:(("postgres",pid=1,fd=6))
tcp   LISTEN 0 128    0.0.0.0:22      0.0.0.0:* users:(("sshd",pid=2,fd=3))
tcp   LISTEN 0 128    [::]:22         [::]:*    users:(("sshd",pid=2,fd=4))
udp   UNCONN 0 0      127.0.0.53%lo:53 0.0.0.0:* users:(("systemd-resolve",pid=3,fd=1))
tcp   LISTEN 0 4096   [::1]:631       [::]:*
tcp   LISTEN 0 4096   *:8080          *:*       users:(("node",pid=9,fd=1))
"""


def test_open_ports():
    rows = {(r["proto"], r["port"]): (r["process"], r["public"]) for r in smctl.parse_ports(SS)}
    assert rows == {("tcp", 22): ("sshd", True), ("tcp", 8080): ("node", True), ("udp", 53): ("systemd-resolve", False),
                    ("tcp", 631): ("", False), ("tcp", 5432): ("postgres", False)}  # fmt: skip


def journal(*messages):
    return "\n".join(json.dumps({"MESSAGE": m, "_PID": pid, "__REALTIME_TIMESTAMP": "1766000000000000"})
                     for pid, m in messages)  # fmt: skip


def test_ssh_sign_ins():
    text = journal(
        ("1", "Accepted publickey for deploy from 203.0.113.9 port 50000 ssh2: ED25519 SHA256:abc"),
        ("2", "Invalid user admin from 198.51.100.1 port 4"),
        ("2", "Connection closed by invalid user admin 198.51.100.1 port 4 [preauth]"),
        ("3", "Failed password for root from 198.51.100.2 port 5 ssh2"),
        ("4", "Server listening on 0.0.0.0 port 22."),
    )
    logins, failed = smctl.parse_logins(text + "\nnot json\n")
    assert logins == [
        {"at": 1766000000, "method": "publickey", "user": "deploy", "address": "203.0.113.9"}
    ]
    assert failed == 2  # two attempts, three lines


def test_firewall():
    def says(text, code=0):
        return lambda argv, timeout: (code, text)

    assert smctl.collect_firewall(says("Status: active\n"), only("ufw")) == {
        "name": "ufw",
        "on": True,
    }
    assert smctl.collect_firewall(says("Status: inactive\n"), only("ufw"))["on"] is False
    docker = "table ip filter {\n\tchain FORWARD {\n\t\ttype filter hook forward priority 0; policy drop;\n\t}\n}"
    assert smctl.collect_firewall(says(docker), only("nft"))["on"] is False
    rules = docker.replace("hook forward", "hook input")
    assert smctl.collect_firewall(says(rules), only("nft"))["on"] is True
    assert smctl.collect_firewall(says(""), only())["on"] is None


# ------------------------------------------------------------------ switches


def test_health_writes_a_timer_and_a_file_the_agent_reads(host, monkeypatch, tmp_path):
    monkeypatch.setattr(smctl, "write_facts", lambda data: host.append(["facts"]))
    assert smctl.main(["health", "on"]) == 0
    unit = (tmp_path / "systemd" / "server-monitor-collect.service").read_text()
    assert f"ExecStart=/usr/bin/env python3 {smctl.SMCTL_BIN} collect\n" in unit
    assert ["systemctl", "enable", "--now", "server-monitor-collect.timer"] in host and [
        "facts"
    ] in host
    assert read(smctl.CONF)["health"] == {"enabled": True}
    assert sma.load_config(smctl.CONF).health
    smctl.main(["security", "on"])
    smctl.main(["health", "off"])
    assert list((tmp_path / "systemd").iterdir())  # security still needs it
    smctl.HEALTH_DIR.mkdir()
    smctl.main(["security", "off"])
    assert not list((tmp_path / "systemd").iterdir()) and not smctl.HEALTH_DIR.exists()


def test_facts_hold_only_what_was_opted_in_to(host, monkeypatch):
    monkeypatch.setattr(smctl, "collect_updates", lambda root, runner: {"refreshed": root})
    monkeypatch.setattr(smctl, "collect_smart", lambda runner: "smart")
    monkeypatch.setattr(smctl, "collect_security", lambda runner: "security")

    def facts(**on):
        smctl.write_facts({k: {"enabled": v} for k, v in on.items()})
        return json.loads((smctl.HEALTH_DIR / "health.json").read_text())

    assert facts(security=True) == {"updates": {"refreshed": False}, "security": "security"}
    assert facts(health=True) == {"updates": {"refreshed": True}, "smart": "smart"}
    assert (smctl.HEALTH_DIR / "health.json").stat().st_mode & 0o777 == 0o640
    assert smctl.main(["collect"]) == 1  # both off: does nothing as root


def test_container_control_needs_docker_first(host):
    assert smctl.main(["docker", "control", "on"]) == 1
    assert smctl.main(["docker", "enable"]) == 0
    assert "control" not in read(smctl.CONF)["docker"]  # seeing isn't controlling
    assert smctl.main(["docker", "control", "on"]) == 0
    assert sma.load_config(smctl.CONF).docker_control
    assert smctl.main(["docker", "disable"]) == 0
    assert not sma.load_config(smctl.CONF).docker_control


# ------------------------------------------------------------------ storage

AWS = {"endpoint": "https://examplebucket.s3.amazonaws.com", "bucket": "", "region": "us-east-1",
       "access_key": "AKIAIOSFODNN7EXAMPLE", "secret_key": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"}  # fmt: skip


@pytest.mark.parametrize("path,query,extra,signature", [
    ("/test.txt", {}, {"Range": "bytes=0-9"}, "f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"),
    ("/", {"max-keys": "2", "prefix": "J"}, {}, "34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7"),
])  # fmt: skip
def test_signatures_match_amazons_published_examples(path, query, extra, signature):
    now = datetime(2013, 5, 24, tzinfo=UTC)
    _, headers = smctl.sign_s3(AWS, "GET", path, query, smctl.EMPTY_SHA, now=now, extra=extra)
    assert headers["authorization"].endswith(f"Signature={signature}")


class FakeS3(BaseHTTPRequestHandler):
    """Enough of S3: checks the signature the way Amazon does, keeps files in memory."""

    files: dict = {}
    cfg: dict = {}
    page = 2

    def log_message(self, *args):
        pass

    def _allowed(self):
        parts, auth = urlsplit(self.path), self.headers.get("authorization", "")
        signed = re.search(r"SignedHeaders=([^,]+)", auth).group(1).split(";")
        own = {"host", "x-amz-content-sha256", "x-amz-date"}
        now = datetime.strptime(self.headers["x-amz-date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        query = {k: v[0] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
        _, want = smctl.sign_s3(self.cfg, self.command, parts.path, query, self.headers["x-amz-content-sha256"],
                                now=now, extra={h: self.headers[h] for h in signed if h not in own})  # fmt: skip
        if auth == want["authorization"]:
            return parts.path.removeprefix("/backups").lstrip("/"), query
        self._reply(403, b"<Error><Code>SignatureDoesNotMatch</Code><Message>No.</Message></Error>")
        return None, None

    def _reply(self, status, body=b"", headers=()):
        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_PUT(self):
        body = self.rfile.read(int(self.headers["content-length"]))
        key, _ = self._allowed()
        if key:
            self.files[key] = (body, self.headers["x-amz-meta-sha256"], len(self.files))
            self._reply(200)

    def do_GET(self):
        key, query = self._allowed()
        if key:
            if key not in self.files:
                return self._reply(404, b"<Error><Code>NoSuchKey</Code></Error>")
            body, sha, _ = self.files[key]
            return self._reply(200, body, [("x-amz-meta-sha256", sha)])
        if query is None:
            return None
        rows = [(k, v) for k, v in self.files.items() if k.startswith(query["prefix"])]
        start = int(query.get("continuation-token", 0))
        items = "".join(f"<Contents><Key>{k}</Key><LastModified>2026-12-{10 + v[2]}T00:00:00Z</LastModified>"
                        f"<Size>{len(v[0])}</Size></Contents>" for k, v in rows[start:start + self.page])  # fmt: skip
        more = start + self.page
        token = f"<NextContinuationToken>{more}</NextContinuationToken>" if more < len(rows) else ""
        ns = 'xmlns="http://s3.amazonaws.com/doc/2006-03-01/"'
        return self._reply(
            200, f"<ListBucketResult {ns}>{items}{token}</ListBucketResult>".encode()
        )


@pytest.fixture
def s3(host):
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeS3)
    cfg = {"endpoint": f"http://127.0.0.1:{server.server_port}", "bucket": "backups", "region": "auto",
           "access_key": "key", "secret_key": "secret"}  # fmt: skip
    FakeS3.files, FakeS3.cfg = {}, cfg
    threading.Thread(target=server.serve_forever, daemon=True).start()
    smctl.STORAGE_FILE.write_text(json.dumps(cfg))
    yield cfg
    server.shutdown()
    server.server_close()


def test_a_backup_goes_out_and_comes_back(s3, tmp_path, capsys):
    dump = tmp_path / "app-1.sql.gz"
    dump.write_bytes(b"\x1f\x8b" + bytes(range(256)) * 9000)
    for n in range(1, 6):
        assert smctl.main(["storage", "put", str(dump), f"pg/web-01/app-{n}.sql.gz"]) == 0
    capsys.readouterr()
    assert smctl.main(["storage", "latest", "pg/web-01/app-"]) == 0  # over three pages
    assert capsys.readouterr().out.strip() == "pg/web-01/app-5.sql.gz"
    back = tmp_path / "back.gz"
    assert smctl.main(["storage", "get", "pg/web-01/app-5.sql.gz", str(back)]) == 0
    assert back.read_bytes() == dump.read_bytes()
    assert (
        smctl.main(["storage", "get", "pg/web-01/app-5.sql.gz", str(back)]) == 1
    )  # never over a file
    assert smctl.main(["storage", "test"]) == 0


def test_damage_wrong_keys_and_bad_names_fail(s3, tmp_path, capsys):
    dump = tmp_path / "a.gz"
    dump.write_bytes(b"data")
    smctl.main(["storage", "put", str(dump), "a.gz"])
    body, sha, n = FakeS3.files["a.gz"]
    FakeS3.files["a.gz"] = (b"dat4", sha, n)
    assert smctl.main(["storage", "get", "a.gz", str(tmp_path / "b")]) == 1
    assert "damaged" in capsys.readouterr().out and not list(tmp_path.glob("b*"))
    assert smctl.main(["storage", "put", str(dump), "../a"]) == 1
    assert smctl.main(["storage", "latest", "none/"]) == 1
    smctl.STORAGE_FILE.write_text(json.dumps({**s3, "secret_key": "wrong"}))
    assert smctl.main(["storage", "put", str(dump), "a.gz"]) == 1
    assert "SignatureDoesNotMatch" in capsys.readouterr().out


def test_storage_is_tested_before_its_saved(s3, monkeypatch, capsys):
    smctl.STORAGE_FILE.unlink()
    flags = [
        "--endpoint",
        s3["endpoint"],
        "--bucket",
        "backups",
        "--region",
        "auto",
        "--access-key",
        "key",
    ]
    monkeypatch.setattr(
        "sys.stdin", type("In", (), {"isatty": lambda s: False, "readline": lambda s: "secret\n"})()
    )
    assert smctl.main(["storage", "set", *flags]) == 1  # http needs saying so
    assert smctl.main(["storage", "set", *flags, "--allow-http"]) == 0
    assert json.loads(smctl.STORAGE_FILE.read_text()) == s3
    assert smctl.STORAGE_FILE.stat().st_mode & 0o777 == 0o640
    assert "secret" not in capsys.readouterr().out.replace("secret key", "")
