"""Who may see where people are and what they do, and what a co-parent may reach."""

from datetime import timedelta

import pytest
from django.contrib.admin.sites import site as admin_site
from django.urls import reverse
from django.utils import timezone

from apps.alerts.models import Alert, AlertKind, Severity
from apps.audit.models import AuditLog
from apps.devices.models import (
    Device,
    DeviceControls,
    DeviceLocation,
    DevicePlace,
    Place,
    ScreenTime,
    WebActivity,
)
from apps.tenants.models import Person
from apps.tenants.roles import GUARDIAN_PERMS, ROLE_PERMS, Kind, Role, permissions_for

from .conftest import acme, add_member, make_account

pytestmark = pytest.mark.django_db

LAT, LON, SITE, APP = "23.78120", "90.40740", "secret-site.test", "SecretApp"
WIFI, ADDRESS = "HomeWifi-5G", "203.0.113.77"


def give_device(account, kind="staff"):
    """A paired computer with a location, screen time, a website and two alerts."""
    person = Person.objects.create(account=account, kind=kind, name="Jordan Lee")
    now = timezone.now()
    device = Device.objects.create(
        account=account, person=person, platform="windows", name="jordan-pc", token_hash="t" * 64,
        paired_at=now, last_seen_at=now, app_version="nexguard-agent 0.3.0", agent_mode="system",
        latitude=LAT, longitude=LON, location_accuracy_m=30, location_at=now,
        network="wifi", network_name=WIFI, last_ip=ADDRESS,
    )  # fmt: skip
    DeviceControls.objects.create(device=device, screen_time=True, web_activity=True)
    DeviceLocation.objects.create(device=device, recorded_at=now, latitude=LAT, longitude=LON)
    today = timezone.localdate()
    ScreenTime.objects.create(device=device, day=today, os_user="j", app=APP, seconds=600)
    WebActivity.objects.create(device=device, day=today, os_user="j", browser="Chrome",
                               domain=SITE, visits=3, seconds=60)  # fmt: skip
    place = Place.objects.create(account=account, name="Clinic", latitude=LAT, longitude=LON)
    DevicePlace.objects.create(device=device, place=place, inside=True, changed_at=now)
    alert = {"account": account, "device": device, "severity": Severity.CRITICAL}
    arrived = Alert.objects.create(
        kind=AlertKind.PLACE, subject="a", message="Jordan Lee arrived at Clinic", **alert
    )
    sos = Alert.objects.create(
        kind=AlertKind.SOS, message=f"SOS from Jordan Lee at {LAT}, {LON}", **alert
    )
    return person, device, arrived, sos


def pages(person, device):
    return [
        reverse("devices:detail", args=[device.pk]),
        reverse("tenants:person_detail", args=[person.pk]),
        reverse("tenants:people"),
        reverse("alerts:list") + "?state=all",
        reverse("alerts:list") + f"?state=all&q={LAT}",
    ]


SECRETS = (LAT, LAT[:7], SITE, APP, WIFI, ADDRESS, "Clinic", "openstreetmap")


@pytest.mark.parametrize("role", ["operator", "viewer"])
@pytest.mark.parametrize("htmx", [False, True])
def test_operators_and_viewers_see_health_but_no_private_activity(
    client, django_user_model, role, htmx
):
    person, device, arrived, sos = give_device(acme())
    user = django_user_model.objects.create_user("onlooker", password="x")
    add_member(user, role)
    client.force_login(user)
    headers = {"HX-Request": "true"} if htmx else {}
    for url in pages(person, device):
        response = client.get(url, headers=headers)
        assert response.status_code == 200, url
        # The search box repeats what the person typed themselves; look at the rest.
        html = response.content.decode().replace(f"q={LAT}", "")
        assert [s for s in SECRETS if s in html] == [], url
    assert client.get(reverse("devices:places")).status_code == 403
    page = client.get(pages(person, device)[0]).content.decode()
    assert "jordan-pc" in page and "are private" in page
    # The emergency itself is still shown; the arrival can't be reached by its id.
    assert "SOS from Jordan Lee" in client.get(reverse("alerts:list")).content.decode()
    if role == "operator":
        ack = client.post(reverse("alerts:acknowledge", args=[arrived.pk]))
        assert ack.status_code == 404
    assert not AuditLog.objects.filter(action="activity.view").exists()  # they saw nothing


def test_a_superuser_with_a_viewer_role_sees_no_private_activity(client, django_user_model):
    person, device, _, _ = give_device(acme())
    root = django_user_model.objects.create_superuser("ops", "ops@example.com", "x")
    add_member(root, "viewer")
    client.force_login(root)
    for url in pages(person, device):
        html = client.get(url).content.decode().replace(f"q={LAT}", "")
        assert [s for s in SECRETS if s in html] == [], url
    assert client.get(reverse("devices:places")).status_code == 403
    listed = admin_site.get_model_admin(Alert).get_queryset(type("R", (), {"user": root})())
    assert not listed.exists()  # Django's admin lists no device alerts of any account


def test_managers_see_activity_and_looking_is_audited_once_a_day(client, admin_user):
    person, device, _, _ = give_device(acme())
    client.force_login(admin_user)
    url = pages(person, device)[0]
    html = client.get(url).content.decode()
    assert SITE in html and APP in html and WIFI in html
    client.get(url)
    client.get(url, headers={"HX-Request": "true"})
    client.get(reverse("tenants:person_detail", args=[person.pk]))
    rows = AuditLog.objects.filter(action="activity.view")
    assert [(r.actor, r.target, r.account) for r in rows] == [(admin_user, "Jordan Lee", acme())]
    rows.update(created_at=timezone.now() - timedelta(days=1))
    client.get(url)
    assert rows.count() == 2  # a new day, a new entry
    client.get(reverse("tenants:people"))
    client.get(reverse("devices:places"))
    assert set(rows.values_list("target", flat=True)) == {
        "Jordan Lee", "Everyone (People)", "Everyone (Places)",
    }  # fmt: skip


def test_a_solo_developers_own_device_is_not_audited(client, django_user_model):
    solo = make_account("Me", kind="solo")
    me = django_user_model.objects.create_user("me", password="x")
    add_member(me, "owner", solo)
    _, device, _, _ = give_device(solo)
    Device.objects.filter(pk=device.pk).update(person=None)
    client.force_login(me)
    assert SITE in client.get(reverse("devices:detail", args=[device.pk])).content.decode()
    assert not AuditLog.objects.filter(action="activity.view").exists()


@pytest.mark.parametrize("kind", ["family", "solo", "company"])
def test_controls_are_never_allowed_on_a_partners_or_relatives_device(kind):
    account = make_account(kind, kind=kind)
    for relation, allowed in (
        ("child", True), ("staff", True), ("partner", False), ("relative", False),
    ):  # fmt: skip
        person = Person.objects.create(account=account, kind=relation, name=relation)
        device = Device(account=account, person=person, platform="macos", name=relation,
                        app_version="nexguard-agent 0.3.0")  # fmt: skip
        assert device.controls_allowed is allowed, relation
    own = Device(account=account, platform="macos", name="own", app_version="nexguard-agent 0.3.0")
    assert own.controls_allowed is (kind == "solo")


def test_a_guardian_never_holds_a_server_permission():
    """Checked on the raw set, before the account type trims it: developer accounts will
    have Guardians next to servers."""
    held = set(ROLE_PERMS[Role.GUARDIAN])
    apps = {p.split(".")[0] for p in held}
    assert apps == {"alerts", "audit", "users", "tenants", "devices"}
    assert not {p for p in held if "shell" in p or "maintenance" in p}
    assert set(GUARDIAN_PERMS) <= held


def test_a_guardian_keeps_everything_a_family_had():
    """The split must not cost a co-parent anything: same as the owner, bar the account."""
    owner = permissions_for(Kind.FAMILY, Role.OWNER)
    assert owner - permissions_for(Kind.FAMILY, Role.GUARDIAN) == {"tenants.change_account"}


def test_the_rest_api_is_gone(client, admin_user):
    client.force_login(admin_user)
    for path in ("/api/v1/servers/", "/api/v1/jobs/", "/metrics", "/account/tokens/"):
        assert client.get(path).status_code == 404, path
    assert client.get(reverse("account")).status_code == 200
