import re

import pytest
from django.urls import reverse

from apps.audit.models import AuditLog
from apps.fleet.models import Server
from apps.fleet.tokens import hash_token

from .conftest import acme, make_server

pytestmark = pytest.mark.django_db


def test_anonymous_redirected_to_login(client):
    resp = client.get(reverse("fleet:dashboard"), {"kind": "server"})
    assert resp.status_code == 302 and "/login/" in resp["Location"]


def test_htmx_poll_with_expired_session_redirects_window(client):
    resp = client.get(reverse("fleet:dashboard"), {"kind": "server"}, HTTP_HX_REQUEST="true")
    assert resp.status_code == 204 and resp["HX-Redirect"] == "/login/"


@pytest.mark.parametrize(
    "url_name,role,expected",
    [
        ("fleet:dashboard", "viewer", 200),
        ("fleet:server_create", "viewer", 403),
        ("fleet:server_create", "operator", 403),
        ("fleet:server_create", "admin_user", 200),
        ("operations:job_create", "viewer", 403),
        ("operations:job_create", "operator", 200),
        ("audit:list", "operator", 403),
        ("audit:list", "admin_user", 200),
        ("alerts:list", "viewer", 200),
    ],
)
def test_role_matrix(client, request, url_name, role, expected):
    client.force_login(request.getfixturevalue(role))
    query = {"kind": "server"} if url_name == "fleet:dashboard" else {}
    assert client.get(reverse(url_name), query).status_code == expected


def test_dashboard_query_budget(client, viewer, django_assert_max_num_queries):
    for i in range(20):
        make_server(f"s{i:02}")
    client.force_login(viewer)
    # Constant regardless of server count: session/user + membership + servers + groups
    # prefetch + groups + alerts.
    with django_assert_max_num_queries(9):
        resp = client.get(reverse("fleet:dashboard"), {"kind": "server"}, HTTP_HX_REQUEST="true")
    assert resp.status_code == 200 and b"s19" in resp.content
    assert b"<html" not in resp.content  # partial only


def test_create_server_shows_credentials_once_and_stores_hash(client, admin_user, fake_relay):
    client.force_login(admin_user)
    resp = client.post(
        reverse("fleet:server_create"),
        {
            "name": "api-01",
            "environment": "production",
            "report_interval": 120,
            "is_enabled": "on",
            "new_groups": "api, Workers",
        },
    )
    server = Server.objects.get(name="api-01")
    assert resp["Location"] == reverse("fleet:server_enroll", args=[server.pk])
    page = client.get(resp["Location"]).content.decode()
    agent_url = page.split('id="token" class="fs-6 text-break">')[1].split("<")[0]
    password = agent_url.split(":")[2].split("@")[0]
    assert agent_url.startswith(f"rediss://sm-{server.pk}:") and "raw.githubusercontent.com" in page
    assert server.token_hash == hash_token(password) and password not in server.token_hash
    assert f"sm-{server.pk}" in fake_relay.users
    assert sorted(server.groups.values_list("name", flat=True)) == ["api", "workers"]
    assert (
        password
        not in client.get(reverse("fleet:server_enroll", args=[server.pk])).content.decode()
    )
    assert AuditLog.objects.filter(action="server.create", server=server).exists()


def test_rotate_credentials_replaces_relay_password(
    client, admin_user, server_and_token, fake_relay
):
    from apps.agent_api import relay

    server, _ = server_and_token
    relay.provision(server)
    old_rules = fake_relay.users[f"sm-{server.pk}"]
    client.force_login(admin_user)
    resp = client.post(reverse("fleet:server_rotate_token", args=[server.pk]))
    assert resp["Location"] == reverse("fleet:server_enroll", args=[server.pk])
    new_rules = fake_relay.users[f"sm-{server.pk}"]
    # `reset` first: the old password is dropped, only the new one is accepted.
    assert new_rules[0] == "reset" and new_rules != old_rules
    assert AuditLog.objects.filter(action="server.rotate_token", server=server).exists()


def test_server_detail_renders_with_data(client, operator, agent, server_and_token):
    agent.heartbeat()
    client.force_login(operator)
    resp = client.get(reverse("fleet:server_detail", args=[server_and_token[0].pk]))
    html = resp.content.decode()
    assert resp.status_code == 200
    assert "deploy_api" in html and "nginx_error" in html and 'class="spark"' in html
    part = client.get(
        reverse("fleet:server_detail", args=[server_and_token[0].pk]) + "?part=live",
        HTTP_HX_REQUEST="true",
    )
    assert b'id="live"' in part.content and b"<html" not in part.content


def test_inline_action_returns_command_partial(client, operator, agent, server_and_token):
    agent.heartbeat()
    client.force_login(operator)
    resp = client.post(
        reverse("operations:job_create"),
        {"action": "deploy_api", "servers": [server_and_token[0].pk]},
        HTTP_HX_REQUEST="true",
    )
    assert resp.status_code == 200 and b"Queued" in resp.content


def test_bulk_job_redirects_to_detail(client, operator, agent, server_and_token):
    agent.heartbeat()
    client.force_login(operator)
    resp = client.post(
        reverse("operations:job_create"),
        {"action": "deploy_api", "servers": [server_and_token[0].pk]},
    )
    assert resp.status_code == 302
    assert client.get(resp["Location"]).status_code == 200


def test_login_throttle(client, viewer, settings):
    settings.LOGIN_FAILURE_LIMIT = 2
    for _ in range(2):
        client.post(reverse("login"), {"username": "viewer", "password": "wrong"})
    resp = client.post(reverse("login"), {"username": "viewer", "password": "pw-not-used-1!"})
    assert b"Too many failed attempts" in resp.content


def test_no_agent_facing_http_endpoints(client):
    """Agents talk only to the relay: the dashboard exposes nothing for them."""
    assert client.get("/agent/files/install.sh").status_code == 404
    assert (
        client.post("/api/agent/v1/heartbeat/", "{}", content_type="application/json").status_code
        == 404
    )


def test_banner_warns_when_relay_process_is_not_running(client, viewer, settings, tmp_path):
    from apps.agent_api import relay

    settings.SQLITE_PATH = tmp_path / "db.sqlite3"
    client.force_login(viewer)
    assert (
        b"relay process isn" in client.get(reverse("fleet:dashboard"), {"kind": "server"}).content
    )
    relay.mark_alive()
    assert (
        b"relay process isn"
        not in client.get(reverse("fleet:dashboard"), {"kind": "server"}).content
    )


def test_sidebar_has_no_collapsible_groups_and_shows_problem_badges(client, admin_user, viewer):
    from apps.fleet.models import Health
    from apps.monitors.models import Monitor, MonitorStatus

    server, _ = make_server("web-09")
    Server.objects.filter(pk=server.pk).update(last_health=Health.OFFLINE)
    Monitor.objects.create(
        account=acme(), name="shop", url="https://shop.test/", status=MonitorStatus.DOWN
    )
    client.force_login(admin_user)
    page = client.get(reverse("fleet:dashboard"), {"kind": "server"}).content.decode()
    assert "nav-group" not in page  # no collapsible categories any more
    for label in ("Servers", "Applications", "Automations", "Alerts", "Members", "Settings"):
        assert f'<span class="side-text">{label}</span>' in page
    for gone in ("Jobs", "Scripts", "Schedules", "Deploys"):  # all inside Automations now
        assert f'<span class="side-text">{gone}</span>' not in page
    assert page.count('class="nav-badge is-critical"') == 2  # 1 server offline, 1 app down
    # Viewers don't see links to pages they can't open.
    client.force_login(viewer)
    page = client.get(reverse("fleet:dashboard"), {"kind": "server"}).content.decode()
    assert '<span class="side-text">Servers</span>' in page
    assert reverse("users:list") not in page and reverse("audit:list") not in page


def test_dashboard_and_agent_versions_agree(settings):
    from pathlib import Path

    agent = (Path(__file__).resolve().parents[2] / "agent" / "server_monitor_agent.py").read_text()
    agent_version = next(ln.split('"')[1] for ln in agent.splitlines() if ln.startswith("VERSION"))
    assert settings.APP_VERSION == agent_version  # bump both (VERSION file + agent) together


def test_old_server_urls_redirect_to_their_new_home(client, admin_user):
    server, _ = make_server("web-01")
    client.force_login(admin_user)
    assert reverse("fleet:dashboard") == "/devices/"
    assert reverse("fleet:server_detail", args=[server.pk]) == f"/devices/servers/{server.pk}/"
    resp = client.get("/servers/?health=offline")
    assert resp.status_code == 301 and resp["Location"] == "/devices/?kind=server&health=offline"
    resp = client.get(f"/servers/{server.pk}/edit/")
    assert resp["Location"] == f"/devices/servers/{server.pk}/edit/"
    assert client.get(resp["Location"]).status_code == 200


def test_trendline_draws_the_last_hour():
    from apps.core.templatetags.monitor import trendline

    svg = str(trendline([[100, 10.0], [160, 55.5], [220, 90.0]], 100, 300))
    assert 'class="trend"' in svg and "0.0,40" in svg and "120.0,40" in svg
    assert "trend-empty" in str(trendline([[100, 10.0]], 100, 300))


def test_server_page_sections_and_live_refresh(client, operator, agent, server_and_token):
    agent.heartbeat()
    agent.heartbeat()
    client.force_login(operator)
    url = reverse("fleet:server_detail", args=[server_and_token[0].pk])
    html = client.get(url).content.decode()
    # One column: every section is on the page, not behind a tab.
    for section in (
        "overview",
        "charts",
        "services",
        "disks",
        "processes",
        "operate",
        "activity",
        "about",
    ):
        assert f'id="{section}"' in html and f'href="#{section}"' in html
    live = client.get(url + "?part=live", HTTP_HX_REQUEST="true").content.decode()
    # One poll refreshes every live region: tiles in place, the rest out of band.
    for region in ("hero-seen", "services", "disks", "live-workloads"):
        assert re.search(rf'id="{region}"[^>]*hx-swap-oob="true"', live), region


def test_history_defaults_to_a_day_and_says_when_recording_began(
    client, operator, agent, server_and_token
):
    agent.heartbeat()
    client.force_login(operator)
    url = reverse("fleet:server_detail", args=[server_and_token[0].pk])
    html = client.get(url).content.decode()
    pressed = re.findall(r'aria-pressed="true"\s+hx-get="[^"]*range=(\w+)"', html)
    assert pressed == ["24h"]
    # A server enrolled minutes ago has no older data: say so instead of a blank chart.
    assert "Recording since" in html


def test_devices_list_needs_a_kind(client, admin_user, django_user_model):
    client.force_login(admin_user)  # a company: servers only
    url = reverse("fleet:dashboard")
    assert client.get(url).status_code == 404
    assert client.get(url, {"kind": "nope"}).status_code == 404
    assert client.get(url, {"kind": "device"}).status_code == 404
    assert client.get(url, {"kind": "server"}).status_code == 200
