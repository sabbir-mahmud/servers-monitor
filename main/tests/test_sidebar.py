"""The sidebar (apps/core/nav.py): what each account type and role is offered, and that every
page highlights exactly one link."""

import re

import pytest
from django.urls import reverse

from apps.core.nav import Item

from .conftest import add_member, make_account

pytestmark = pytest.mark.django_db


def sign_in(client, django_user_model, kind, role="owner", **user):
    account = make_account(f"My {kind}", kind=kind)
    who = django_user_model.objects.create_user("me", "me@example.com", "pw-x-1234567", **user)
    add_member(who, role, account)
    client.force_login(who)
    return who


def sections(resp):
    return {s.label: [i.label for i in s.items] for s in resp.context["SIDEBAR"]}


FAMILY = {
    "Family": ["People"],
    "Alerting": ["Alerts", "Notifications"],
    "Account": ["Members", "Audit log", "Settings"],
}
SOLO = {
    "Infrastructure": ["Servers", "Devices", "Applications", "Automations"],
    "Alerting": ["Alerts", "Maintenance", "Notifications"],
    "Account": ["Audit log", "Settings"],
}
COMPANY = {
    "Infrastructure": ["Servers", "Devices", "Applications", "Automations"],
    "Alerting": ["Alerts", "Maintenance", "Notifications"],
    "Team": ["Members", "Staff"],
    "Account": ["Audit log", "Settings"],
}


@pytest.mark.parametrize(
    "kind,expected", [("family", FAMILY), ("solo", SOLO), ("company", COMPANY)]
)
@pytest.mark.parametrize("superuser", [False, True])
def test_each_account_type_gets_its_own_links(client, django_user_model, kind, expected, superuser):
    sign_in(client, django_user_model, kind, is_superuser=superuser)
    if superuser:  # runs the installation, but the account still only has its own features
        expected = {**expected, "Account": [*expected["Account"], "System"]}
    assert sections(client.get(reverse("settings"))) == expected


@pytest.mark.parametrize("kind,role", [("family", "guardian"), ("family", "viewer"),
                                       ("company", "operator"), ("company", "viewer"),
                                       ("solo", "owner"), ("company", "owner")])  # fmt: skip
def test_every_link_opens_and_highlights_only_itself(client, django_user_model, kind, role):
    sign_in(client, django_user_model, kind, role)
    start = client.get(reverse("settings")).context["SIDEBAR"]
    for item in [i for s in start for i in s.items]:
        resp = client.get(item.url)
        assert resp.status_code == 200, item.label
        active = [i.label for s in resp.context["SIDEBAR"] for i in s.items if i.active]
        assert active == [item.label]
        assert resp.content.decode().count('class="side-link active"') == 1


@pytest.mark.parametrize("kind,page,label", [
    ("family", "tenants:person_create", "People"), ("family", "devices:create", "People"),
    ("family", "alerts:channel_create", "Notifications"),
    ("solo", "devices:create", "Devices"), ("solo", "fleet:server_create", "Servers"),
    ("company", "devices:create", "Devices"),
    ("company", "alerts:maintenance_create", "Maintenance"), ("company", "users:invite", "Members"),
    ("company", "operations:job_list", "Automations"),
    ("company", "operations:ssh", "Servers"), ("solo", "operations:ssh", "Servers"),
])  # fmt: skip
def test_inner_pages_highlight_their_section(client, django_user_model, kind, page, label):
    sign_in(client, django_user_model, kind)
    ctx = client.get(reverse(page)).context["SIDEBAR"]
    assert [i.label for s in ctx for i in s.items if i.active] == [label]


def test_the_menu_switches_accounts_only_when_there_are_several(client, django_user_model):
    me = sign_in(client, django_user_model, "family")
    page = client.get(reverse("tenants:people")).content.decode()
    assert "Switch account" not in page and "Log out" in page
    add_member(me, "viewer", make_account("Globex"))
    page = client.get(reverse("tenants:people")).content.decode()
    assert "Switch account" in page and "Globex" in page and "Company · Viewer" in page
    assert len(re.findall(r"<button[^>]*disabled aria-current", page)) == 1  # where you are


def test_a_login_without_an_account_still_gets_the_shell(client, django_user_model):
    client.force_login(
        django_user_model.objects.create_user("lost", "l@example.com", "pw-x-1234567")
    )
    page = client.get(reverse("settings")).content.decode()
    assert "No account" in page and "Log out" in page and "side-link" not in page


def test_big_counts_stay_short():
    assert Item("Alerts", "bell", "/", count=100).shown_count == "99+"
    assert Item("Alerts", "bell", "/", count=99).shown_count == "99"


@pytest.mark.parametrize("role,offered", [("owner", True), ("admin", True), ("operator", False)])
def test_companies_open_the_terminal_from_servers(client, django_user_model, role, offered):
    sign_in(client, django_user_model, "company", role)
    page = client.get(reverse("fleet:dashboard"), {"kind": "server"}).content.decode()
    assert page.count(f'href="{reverse("operations:ssh")}"') == int(offered)


def test_developers_see_that_name_and_open_the_terminal_from_servers(client, django_user_model):
    sign_in(client, django_user_model, "solo")
    page = client.get(reverse("fleet:dashboard"), {"kind": "server"}).content.decode()
    assert '<span class="sidebar-brand-sub">Developers</span>' in page
    assert page.count(f'href="{reverse("operations:ssh")}"') == 1
    page = client.get(reverse("fleet:dashboard"), {"kind": "device"}).content.decode()
    assert f'href="{reverse("operations:ssh")}"' not in page
