"""The parent's side: family members with an age, shared devices, and alerts, notifications
and the audit log in words that fit a family."""

from datetime import date

import pytest
from django.urls import reverse

from apps.alerts.models import Alert, Channel, Delivery
from apps.audit.models import AuditLog
from apps.devices.models import Device
from apps.tenants import models as tenants
from apps.tenants.models import Person

from .conftest import add_member, make_account

pytestmark = pytest.mark.django_db


@pytest.fixture
def family():
    return make_account("The Rahmans", kind="family")


@pytest.fixture
def parent(client, django_user_model, family):
    user = django_user_model.objects.create_user("mum", "mum@example.com", "pw-x-1234567")
    add_member(user, "owner", family)
    client.force_login(user)
    return user


def add(client, **data):
    return client.post(reverse("tenants:person_create"), {"kind": "child", "age": 9, **data})


def on(monkeypatch, day):
    monkeypatch.setattr(tenants.timezone, "localdate", lambda *a: day)


@pytest.mark.parametrize("kind", ["child", "wife", "husband", "mother", "father", "relative"])
def test_every_family_member_can_be_added_with_an_age(client, parent, kind):
    add(client, kind=kind, name="Noor", age=41)
    person = Person.objects.get()
    assert (person.kind, person.age) == (kind, 41)
    page = client.get(reverse("tenants:person_detail", args=[person.pk])).content.decode()
    assert f"{person.get_kind_display()}, 41" in page and "Add device" in page


@pytest.mark.parametrize("age", ["", "-1", "121", "nine"])
def test_a_sensible_age_is_required(client, parent, age):
    resp = add(client, name="Sara", age=age)
    assert resp.status_code == 200 and resp.context["form"].errors["age"]
    assert not Person.objects.exists()


def test_age_goes_up_by_itself_and_an_unrelated_edit_keeps_the_date(client, parent, monkeypatch):
    on(monkeypatch, date(2024, 2, 29))  # nine years earlier there was no 29 February
    add(client, name="Sara", age=9)
    sara = Person.objects.get()
    assert sara.age == 9
    on(monkeypatch, date(2025, 2, 27))
    assert sara.age == 9
    on(monkeypatch, date(2025, 3, 1))
    assert sara.age == 10

    url = reverse("tenants:person_update", args=[sara.pk])
    assert 'value="10"' in client.get(url).content.decode()
    before = sara.born_about
    client.post(url, {"kind": "child", "name": "Sara R", "age": 10})
    sara.refresh_from_db()
    assert sara.name == "Sara R" and sara.born_about == before
    client.post(url, {"kind": "child", "name": "Sara R", "age": 12})
    sara.refresh_from_db()
    assert sara.age == 12


def test_staff_have_no_age(client, admin_user):
    client.force_login(admin_user)
    assert 'name="age"' not in client.get(reverse("tenants:person_create")).content.decode()
    client.post(reverse("tenants:person_create"), {"name": "Karim"})
    assert Person.objects.get().age is None


def test_one_child_has_several_devices(client, parent, family):
    add(client, name="Sara")
    sara = Person.objects.get()
    for platform, name in (("android", "Sara's phone"), ("windows", "Sara's PC")):
        client.post(
            reverse("devices:create"), {"platform": platform, "name": name, "person": sara.pk}
        )
    assert sara.devices.count() == 2


def test_shared_devices_show_even_before_anyone_is_added(client, parent):
    people = reverse("tenants:people")
    assert "Add shared device" in client.get(people).content.decode()
    client.post(
        reverse("devices:create"), {"platform": "android", "name": "Family tablet", "person": ""}
    )
    assert Device.objects.get().person is None
    assert "Family tablet" in client.get(people).content.decode()


def test_alerts_filter_by_person_and_shared(client, parent, family):
    devices = {}
    for name in ("Sara", "Abir"):
        person = Person.objects.create(account=family, kind="child", name=name)
        devices[name] = Device.objects.create(
            account=family, person=person, platform="android", name=f"{name} phone"
        )
    devices["tablet"] = Device.objects.create(account=family, platform="android", name="Tablet")
    for who, device in devices.items():
        Alert.objects.create(
            account=family, device=device, kind="battery", severity="warning", message=f"low-{who}"
        )
    url = reverse("alerts:list")

    def shown(person):
        page = client.get(url, {"person": person}).content.decode()
        return {who for who in devices if f"low-{who}" in page}

    assert shown(devices["Sara"].person_id) == {"Sara"}
    assert shown("shared") == {"tablet"}
    assert shown("") == set(devices)
    # The select shows the current choice, and picking someone keeps open/resolved/all.
    page = client.get(url, {"person": "shared", "state": "all"}).content.decode()
    assert '<option value="shared" selected>' in page and page.count(" selected>") == 1
    assert '<input type="hidden" name="state" value="all">' in page
    # One table: what and whose in the first column, which opens the device.
    device = devices["Sara"]
    assert f'class="ft-link" href="{reverse("devices:detail", args=[device.pk])}">low-Sara</a>' in (
        page := client.get(url).content.decode()
    )
    assert "Sara phone, Sara<" in page and "Tablet, shared<" in page
    assert page.count(">Acknowledge</button>") == 3
    assert "No alerts." in client.get(url, {"state": "resolved"}).content.decode()
    # Unknown ids, and another family's person, are ignored rather than an error.
    other = Person.objects.create(account=make_account("B", kind="family"), kind="child", name="X")
    assert shown("not-an-id") == shown(other.pk) == set(devices)


def test_notification_form_has_no_server_choices(client, parent, family):
    url = reverse("alerts:channel_create") + "?kind=telegram"
    page = client.get(url).content.decode()
    for name in ("include_servers", "include_apps", "environments"):
        assert name not in page
    client.post(url, {"kind": "telegram", "name": "Mum", "telegram_token": "1:a",
                      "telegram_chat_id": "5", "min_severity": "warning", "repeat_minutes": "0",
                      "is_enabled": "on"})  # fmt: skip
    channel = Channel.objects.get()
    assert channel.include_devices
    page = client.get(reverse("alerts:channels")).content.decode()
    assert "All alerts" in page and "ervers and" not in page  # a family only has devices
    channel.repeat_minutes, channel.weekly_report, channel.notify_resolved = 60, True, False
    channel.save()
    page = client.get(reverse("alerts:channels")).content.decode()
    assert ">Reminders every 1h, weekly report<" in page
    for _ in range(9):
        Delivery.objects.create(channel=channel, event="test", ok=False, error="Bad token")
    page = client.get(reverse("alerts:channels")).content.decode()
    assert "Show older" in page and page.count("Bad token") == 9
    assert page.count("<tbody") == page.count("</tbody>")


def test_editing_a_family_channel_turns_device_alerts_back_on(client, parent, family):
    channel = Channel.objects.create(account=family, name="Mum", kind="telegram",
                                     telegram_token="1:a", telegram_chat_id="5",
                                     include_devices=False)  # fmt: skip
    client.post(reverse("alerts:channel_update", args=[channel.pk]),
                {"name": "Mum", "telegram_chat_id": "5", "min_severity": "warning",
                 "repeat_minutes": "0", "is_enabled": "on"})  # fmt: skip
    channel.refresh_from_db()
    assert channel.include_devices


def test_audit_log_reads_in_plain_words(client, parent, family):
    add(client, name="Sara")
    sara = Person.objects.get()
    client.post(
        reverse("tenants:person_update", args=[sara.pk]),
        {"kind": "child", "name": "Sara", "age": 10},
    )
    AuditLog.objects.create(account=family, action="activity.view", data={"subject": "some-uuid"})
    url = reverse("audit:list")
    page = client.get(url).content.decode()
    assert "Added a person" in page and "Changed: age" in page
    assert "Looked at location or activity" in page
    assert "some-uuid" not in page and ">Server</th>" not in page
    assert '<option value="person.create">Added a person</option>' in page
    page = client.get(url, {"action": "person.create"}).content.decode()
    assert (
        '<option value="person.create" selected>' in page
        and "Added a person" in page
        and "Changed: age" not in page
    )


def test_company_audit_log_keeps_the_raw_names(client, admin_user, account):
    AuditLog.objects.create(account=account, action="server.update", data={"fields": ["name"]})
    client.force_login(admin_user)
    page = client.get(reverse("audit:list")).content.decode()
    assert ">server.update</span>" in page and ">Server</th>" in page
