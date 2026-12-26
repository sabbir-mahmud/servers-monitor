"""Children's (and staff) devices: adding, pairing with a code, checking in."""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.agent_api.bridge import handle_device
from apps.audit.models import AuditLog
from apps.devices import services
from apps.devices.models import Device, DeviceLocation
from apps.tenants.models import Person

from .computers import ask, pair_computer
from .conftest import add_member, make_account
from .phones import pair_phone, sign

pytestmark = pytest.mark.django_db


@pytest.fixture
def family():
    return make_account("The Rahmans", kind="family")


@pytest.fixture
def parent(django_user_model, family):
    user = django_user_model.objects.create_user("mum", "mum@example.com", "pw-x-1234567")
    add_member(user, "owner", family)
    return user


@pytest.fixture
def sara(family):
    return Person.objects.create(account=family, kind="child", name="Sara")


def add_device(client, person, platform="android", name="Sara's phone", with_page=False):
    """As the parent: add the device and read the code off the pairing page."""
    resp = client.post(
        reverse("devices:create"), {"platform": platform, "name": name, "person": person.pk}
    )
    device = Device.objects.get(name=name)
    assert resp["Location"] == reverse("devices:pair", args=[device.pk])
    page = client.get(resp["Location"]).content.decode()
    return (device, code_on(page), page) if with_page else (device, code_on(page))


def code_on(page: str) -> str:
    """The pairing code on the pair page: shown for phones, inside the link for computers."""
    if 'id="pair-code">' in page:
        return page.split('id="pair-code">')[1].split("<")[0]
    return page.split('id="connect-link">')[1].split("<")[0].rsplit("/d/", 1)[1]


# --------------------------------------------------------------------------- adding


def test_parent_adds_a_phone_and_sees_the_code_once(client, parent, sara):
    client.force_login(parent)
    page = client.get(reverse("tenants:person_detail", args=[sara.pk])).content.decode()
    for label in ("Windows", "Mac", "Linux", "Android", "iPhone or iPad"):
        assert label in page
    device, code, first = add_device(client, sara, with_page=True)
    assert len(code) == 7 and code.replace(" ", "").isdigit()  # "482 913", typed in the app
    assert "Open NexGuard and enter this code" in first
    assert device.account == sara.account and device.person == sara and not device.is_paired
    assert code.replace("-", "") not in device.pairing_code_hash  # stored hashed
    again = client.get(reverse("devices:pair", args=[device.pk])).content.decode()
    assert code not in again and "already shown" in again
    assert AuditLog.objects.filter(action="device.create", target="Sara's phone").exists()


def test_child_card_lists_devices_with_their_state(client, parent, sara):
    client.force_login(parent)
    device, code = add_device(client, sara)
    page = client.get(reverse("tenants:people")).content.decode()
    assert "Sara&#x27;s phone" in page and "Waiting to pair" in page
    pair_phone(device, code)
    page = client.get(reverse("tenants:people")).content.decode()
    assert "</span>Online</span>" in page and "Waiting to pair" not in page


def test_device_names_are_unique_per_account(client, parent, sara):
    client.force_login(parent)
    add_device(client, sara)
    resp = client.post(reverse("devices:create"),
                       {"platform": "ios", "name": "sara's PHONE", "person": sara.pk})  # fmt: skip
    assert "has that name" in resp.content.decode()


# --------------------------------------------------------------------------- pairing
#
# Computers, through the relay as the agent does (tests/computers.py). Phones pair through
# the relay too (test_phone_relay.py).


def test_pairing_gives_a_relay_login_and_uses_up_the_code(client, parent, sara):
    client.force_login(parent)
    device, code = add_device(client, sara, platform="windows", name="Sara's PC")
    client.logout()  # the device has no session
    preview = ask(code, {"platform": "windows"}, preview=True)
    assert preview["state"] == "preview" and "The Rahmans will see" in preview["disclosure"]
    assert not Device.objects.get(pk=device.pk).is_paired  # a preview stores nothing
    pc = pair_computer(device, code.lower().replace("-", " "))  # however typed
    assert pc.state["device"]["person"] == "Sara" and pc.state["checkin_seconds"] == 300
    assert pc.login["url"].startswith("rediss://sm-d-") and pc.login["inbox"].endswith(":in")
    assert "The Rahmans will see" in pc.state["disclosure"]
    device.refresh_from_db()
    assert device.is_paired and device.model == "Dell XPS 13" and device.pairing_code_hash == ""
    assert pc.can_connect() and pc.settings()["checkin_seconds"] == 300  # waiting for it
    again = ask(code, {"platform": "windows"})
    assert again["state"] == "error" and "isn't valid" in again["message"]  # single use
    assert AuditLog.objects.filter(action="device.pair", account=device.account).exists()


def test_the_code_is_for_one_kind_of_device(client, parent, sara):
    client.force_login(parent)
    device, code = add_device(client, sara, platform="macos", name="iMac")
    wrong = ask(code, {"platform": "windows"})
    assert wrong["state"] == "error" and "Mac" in wrong["message"]
    pair_computer(device, code)  # not used up


def test_computer_codes_do_not_expire(client, parent, sara):
    client.force_login(parent)
    device, code = add_device(client, sara, platform="linux", name="Sara's laptop")
    Device.objects.filter(pk=device.pk).update(created_at=timezone.now() - timedelta(days=400))
    pair_computer(device, code)


def test_bad_codes_and_guessing(db):
    assert "8-character code" in ask("short", {})["message"]
    for _ in range(20):
        assert "isn't valid" in ask("AAAA-BBBB", {})["message"]
    assert "Too many wrong codes" in ask("AAAA-BBBB", {})["message"]


def test_a_reset_device_is_paired_again_and_the_old_login_dies(client, parent, sara):
    client.force_login(parent)
    device, code = add_device(client, sara, platform="windows", name="Sara's PC")
    old = pair_computer(device, code)
    assert old.checkin({"battery": {"percent": 50}}).battery_percent == 50
    # Computer was reset: parent makes a new code. The old pairing keeps working meanwhile.
    resp = client.post(reverse("devices:pair", args=[device.pk]), {"action": "new_code"})
    page = client.get(resp["Location"]).content.decode()
    assert "Pair Sara&#x27;s PC again" in page
    new_code = code_on(page)
    assert old.can_connect()
    new = pair_computer(device, new_code)
    assert not old.can_connect() and new.can_connect()
    assert old.checkin({"battery": {"percent": 10}}).battery_percent == 50  # old key: refused
    assert new.checkin({"battery": {"percent": 60}}).battery_percent == 60
    assert Device.objects.count() == 1  # same entry, history kept


def test_a_new_code_cancels_the_previous_one(client, parent, sara):
    client.force_login(parent)
    device, first = add_device(client, sara, platform="windows", name="Sara's PC")
    resp = client.post(reverse("devices:pair", args=[device.pk]), {"action": "new_code"})
    client.get(resp["Location"])
    assert "isn't valid" in ask(first, {"platform": "windows"})["message"]


def test_there_is_no_device_api(client):
    for path in ("/device/v1/pair", "/device/v1/checkin", "/device/v1/blocklist"):
        assert client.post(path, "{}", content_type="application/json").status_code == 404


# --------------------------------------------------------------------------- check-ins


@pytest.fixture
def paired(client, parent, sara):
    """A phone, paired and checking in through the relay (tests/phones.py)."""
    client.force_login(parent)
    device, code = add_device(client, sara)
    phone = pair_phone(device, code)
    return phone.device, phone


@pytest.fixture
def computer(client, parent, sara):
    """A computer agent, paired and checking in through the relay (tests/computers.py)."""
    client.force_login(parent)
    device, code = add_device(client, sara, platform="windows", name="Sara's PC")
    pc = pair_computer(device, code)
    return pc.device, pc


def test_checkin_records_battery_storage_network_and_location(client, paired):
    device, phone = paired
    phone.checkin({
        "battery": {"percent": 42, "charging": False},
        "storage": {"free": 20 * 2**30, "total": 128 * 2**30},
        "network": {"type": "wifi", "name": "Home"},
        "location": {"lat": 23.810331, "lon": 90.412521, "accuracy": 12, "source": "gps"},
        "os_version": "Android 16.1",
    })  # fmt: skip
    device.refresh_from_db()
    assert (device.battery_percent, device.charging, device.network) == (42, False, "wifi")
    assert device.storage_used_percent == 84 and device.os_version == "Android 16.1"
    assert float(device.latitude) == pytest.approx(23.810331) and device.location_accuracy_m == 12
    assert DeviceLocation.objects.filter(device=device).count() == 1
    assert device.state == "online"
    page = client.get(reverse("devices:detail", args=[device.pk])).content.decode()
    assert "42%" in page and "23.81033, 90.41252" in page and "openstreetmap.org" in page
    assert "within 12 m" in page and "Home" in page


def test_nonsense_is_ignored_not_fatal(client, paired, computer):
    device, phone = paired
    phone.checkin({
        "battery": {"percent": 250, "charging": "yes"},
        "storage": {"free": 10, "total": 5},
        "network": {"type": "carrier-pigeon"},
        "location": {"lat": 123, "lon": 10},
        "model": {"not": "a string"},
    })  # fmt: skip
    device.refresh_from_db()
    assert device.battery_percent is None and device.charging is None
    assert device.storage_total is None and device.network == "" and device.latitude is None
    assert device.model == "" and not DeviceLocation.objects.exists()
    pc_device, pc = computer
    body = "[1,2]"
    handle_device(pc_device, {"t": "ci", "body": body, "sig": sign(pc.key, body)})
    handle_device(pc_device, {"t": "ci", "body": "{}", "sig": "forged"})
    assert Device.objects.get(pk=pc_device.pk).last_seen_at == pc_device.last_seen_at


def test_old_or_future_fixes_are_clamped_to_now(client, paired):
    device, phone = paired
    future = (timezone.now() + timedelta(days=1)).isoformat()
    phone.checkin({"location": {"lat": 1, "lon": 2, "at": future}})
    loc = DeviceLocation.objects.get()
    assert abs((loc.recorded_at - timezone.now()).total_seconds()) < 60


def test_removed_device_is_told_to_pair_again(client, paired, computer, parent):
    device, phone = paired
    client.force_login(parent)
    phone.checkin({"location": {"lat": 1, "lon": 2}})
    client.post(reverse("devices:delete", args=[device.pk]))
    assert not DeviceLocation.objects.exists()
    pc_device, pc = computer
    client.post(reverse("devices:delete", args=[pc_device.pk]))
    assert not Device.objects.exists()
    # Its relay login is gone: the agent's next push is refused, and it forgets the pairing.
    assert not pc.can_connect() and pc.settings() is None


def test_goes_offline_after_missed_checkins(paired):
    device, _ = paired
    Device.objects.filter(pk=device.pk).update(last_seen_at=timezone.now() - timedelta(minutes=40))
    device.refresh_from_db()
    assert device.state == "offline"
    laptop = Device(platform="windows", token_hash="x", last_seen_at=timezone.now()
                    - timedelta(minutes=13))  # fmt: skip
    assert laptop.checkin_seconds == 300 and laptop.state == "offline"


def test_location_history_is_pruned(paired, settings):
    device, _ = paired
    settings.DEVICE_LOCATION_DAYS = 30
    now = timezone.now()
    for days in (1, 31, 60):
        DeviceLocation.objects.create(device=device, recorded_at=now - timedelta(days=days),
                                      latitude=1, longitude=2)  # fmt: skip
    assert services.prune_locations() == 2 and DeviceLocation.objects.count() == 1


# --------------------------------------------------------------------------- who may do what


def test_family_viewer_sees_but_cannot_add_or_remove(client, django_user_model, family, paired):
    device, _ = paired
    grandma = django_user_model.objects.create_user("gran", "g@example.com", "pw-x-1234567")
    add_member(grandma, "viewer", family)
    client.force_login(grandma)
    assert client.get(reverse("devices:detail", args=[device.pk])).status_code == 200
    for name in ("devices:pair", "devices:update", "devices:delete"):
        assert client.get(reverse(name, args=[device.pk])).status_code == 403
    assert client.get(reverse("devices:create")).status_code == 403
    assert "Add device" not in client.get(reverse("tenants:people")).content.decode()


def test_guardian_manages_devices(client, django_user_model, family, sara):
    dad = django_user_model.objects.create_user("dad", "d@example.com", "pw-x-1234567")
    add_member(dad, "guardian", family)
    client.force_login(dad)
    add_device(client, sara, platform="macos", name="Sara's MacBook")


@pytest.fixture
def solo_dev(client, django_user_model):
    me = django_user_model.objects.create_user("dev", "dev@example.com", "pw-x-1234567")
    add_member(me, "owner", make_account("Me", kind="solo"))
    client.force_login(me)
    return me


def test_solo_devices_page_offers_a_server_or_a_computer_or_phone(client, solo_dev):
    servers = client.get(reverse("fleet:dashboard"), {"kind": "server"}).content.decode()
    assert "No servers yet" in servers and reverse("fleet:server_create") in servers
    devices = client.get(reverse("fleet:dashboard"), {"kind": "device"}).content.decode()
    assert "No computers or phones yet" in devices and reverse("devices:create") in devices


def test_solo_developer_connects_their_own_laptop(client, solo_dev):
    form = client.get(reverse("devices:create")).content.decode()
    assert "Belongs to" not in form and "Add device" in form
    resp = client.post(reverse("devices:create"), {"platform": "macos", "name": "My Mac"})
    device = Device.objects.get(name="My Mac")
    assert device.person is None and device.account.kind == "solo"
    code = code_on(client.get(resp["Location"]).content.decode())
    pair_computer(device, code).checkin({"battery": {"percent": 80}})

    page = client.get(reverse("fleet:dashboard"), {"kind": "device"}).content.decode()
    assert ">My Mac</a>" in page and "80%" in page
    devices_url = reverse("fleet:dashboard") + "?kind=device"
    detail = client.get(reverse("devices:detail", args=[device.pk])).content.decode()
    assert f'href="{devices_url}"' in detail and "Belongs to" not in detail
    resp = client.post(reverse("devices:delete", args=[device.pk]))
    assert resp["Location"] == devices_url


def test_a_company_lists_devices_and_who_has_them(client, django_user_model):
    company = make_account("Acme", kind="company")
    boss = django_user_model.objects.create_user("boss", "boss@example.com", "pw-x-1234567")
    add_member(boss, "owner", company)
    client.force_login(boss)
    karim = Person.objects.create(account=company, kind="staff", name="Karim")
    devices_url = reverse("fleet:dashboard") + "?kind=device"

    form = client.get(reverse("devices:create")).content.decode()
    assert "Assigned to" in form and ">Karim</option>" in form and f'href="{devices_url}"' in form
    for name, person in (("Work laptop", karim.pk), ("Meeting room PC", "")):
        client.post(
            reverse("devices:create"), {"platform": "windows", "name": name, "person": person}
        )
    laptop = Device.objects.get(name="Work laptop")
    assert laptop.person == karim

    page = client.get(devices_url).content.decode()
    assert f'href="{reverse("tenants:person_detail", args=[karim.pk])}">Karim</a>' in page
    assert ">Meeting room PC</a>" in page and ">Shared</td>" in page
    staff = client.get(reverse("tenants:people")).content.decode()
    assert ">Work laptop</a>" in staff and "Meeting room PC" not in staff  # shared: Devices only
    found = client.get(devices_url + "&q=karim").content.decode()
    assert "Work laptop" in found and "Meeting room PC" not in found
    assert (
        f'href="{devices_url}"'
        in client.get(reverse("devices:detail", args=[laptop.pk])).content.decode()
    )
    resp = client.post(reverse("devices:delete", args=[laptop.pk]))
    assert resp["Location"] == devices_url


@pytest.mark.parametrize("role,can_add", [("admin", True), ("operator", False), ("viewer", False)])
def test_who_can_add_company_devices(client, django_user_model, role, can_add):
    me = django_user_model.objects.create_user("me", "me@example.com", "pw-x-1234567")
    add_member(me, role, make_account("Acme", kind="company"))
    client.force_login(me)
    page = client.get(reverse("fleet:dashboard"), {"kind": "device"}).content.decode()
    assert (f'href="{reverse("devices:create")}"' in page) is can_add
    assert client.get(reverse("devices:create")).status_code == (200 if can_add else 403)


def test_a_family_has_no_devices_page(client, parent, family):
    client.force_login(parent)
    assert client.get(reverse("fleet:dashboard"), {"kind": "device"}).status_code in (403, 404)


def test_another_familys_device_is_invisible(client, django_user_model, paired):
    device, _ = paired
    other = django_user_model.objects.create_user("other", "o@example.com", "pw-x-1234567")
    add_member(other, "owner", make_account("Neighbours", kind="family"))
    client.force_login(other)
    for name in ("devices:detail", "devices:pair", "devices:update", "devices:delete"):
        assert client.get(reverse(name, args=[device.pk])).status_code == 404
    assert client.post(reverse("devices:pair", args=[device.pk])).status_code == 404
    assert "Sara" not in client.get(reverse("tenants:people")).content.decode()
    # Can't assign a device to someone else's child either.
    resp = client.post(reverse("devices:create"),
                       {"platform": "android", "name": "x", "person": device.person_id})  # fmt: skip
    assert resp.status_code == 200 and not Device.objects.filter(name="x").exists()


# --------------------------------------------------------------------------- the parents' page


def test_people_page_sums_up_each_child(client, parent, family, sara):
    now = timezone.now()
    Device.objects.create(account=family, person=sara, platform="ios", name="Sara's iPhone",
                          token_hash="t1", last_seen_at=now, battery_percent=9, charging=False,
                          latitude=23.78, longitude=90.40, location_at=now)  # fmt: skip
    Device.objects.create(account=family, person=sara, platform="windows", name="Family PC",
                          token_hash="t2", last_seen_at=now - timedelta(hours=5))  # fmt: skip
    Person.objects.create(account=family, kind="child", name="Zayn")
    client.force_login(parent)
    page = client.get(reverse("tenants:people")).content.decode()
    assert "2 need a look" in page
    assert ">Location<" in page and "openstreetmap.org/?mlat=23.780000" in page
    assert ">Family PC</a>" in page and ">Sara&#x27;s iPhone</a>" in page  # which ones, by name
    # A child with nothing yet gets a one-click "Add device" for them.
    assert f"?person={Person.objects.get(name='Zayn').pk}" in page


def test_people_page_is_one_table_with_each_status(client, parent, family, sara):
    client.force_login(parent)
    now, url = timezone.now(), reverse("tenants:people")

    def page():
        return client.get(url).content.decode()

    phone = Device.objects.create(account=family, person=sara, platform="android", name="Pixel")
    Device.objects.create(account=family, platform="ios", name="Family iPad")
    html = page()
    assert "Waiting to pair" in html
    assert html.index(">Pixel<") < html.index("Shared devices") < html.index(">Family iPad<")
    assert html.count(reverse("tenants:person_create")) == 1  # one Add person button
    Device.objects.filter(pk=phone.pk).update(token_hash="t1", last_seen_at=now, battery_percent=7)
    assert "Battery low" in page()
    Device.objects.filter(pk=phone.pk).update(last_seen_at=now - timedelta(days=3))
    html = page()  # said in the row, not in an alert above the table
    assert "</span>Offline</span>" in html and "alert-line" not in html
    Device.objects.create(account=family, person=sara, platform="macos", name="Sara's Mac",
                          token_hash="t9", last_seen_at=now)  # fmt: skip
    assert "1 of 2 online" in page()  # not "Offline": her other device is on


def test_parents_are_not_told_about_the_server_relay(client, parent, viewer, monkeypatch):
    """The relay only matters for servers; a parent has none."""
    # A relay really running on this machine must not decide the test.
    monkeypatch.setattr("apps.agent_api.relay.is_alive", lambda: False)
    client.force_login(parent)
    assert "relay process" not in client.get(reverse("tenants:people")).content.decode()
    client.force_login(viewer)  # a company member who can see servers still is
    assert (
        "relay process"
        in client.get(reverse("fleet:dashboard"), {"kind": "server"}).content.decode()
    )


# --------------------------------------------------------------------------- maps and the redesigned pages


def test_static_map_centres_the_pin_and_draws_the_trail(settings):
    from apps.devices import maps

    settings.MAP_TILE_URL = "https://tiles.test/{z}/{x}/{y}.png"
    m = maps.static_map(
        23.7812, 90.4074, accuracy_m=36, trail=[(23.7806, 90.4071), (23.7812, 90.4074)]
    )
    assert m["zoom"] == 16 and len(m["tiles"]) == 15
    assert all(t["url"].startswith("https://tiles.test/16/") for t in m["tiles"])
    # The pin sits inside the middle tile of the 5 × 3 grid.
    assert 512 <= m["pin_x"] < 768 and 256 <= m["pin_y"] < 512
    assert m["trail"].count(",") == 2 and m["radius"] is not None
    assert maps.zoom_for(5000) == 11  # a vague fix zooms out so the circle fits
    settings.MAP_TILE_URL = ""
    assert maps.static_map(1, 2) is None


def test_tile_server_is_allowed_by_the_csp(client, parent):
    client.force_login(parent)
    csp = client.get(reverse("tenants:people"))["Content-Security-Policy"]
    assert "https://tile.openstreetmap.org" in csp


def test_child_page_shows_map_recent_places_and_devices(client, parent, paired, sara):
    device, phone = paired
    phone.checkin({"location": {"lat": 23.7812, "lon": 90.4074, "accuracy": 20},
                   "battery": {"percent": 9, "charging": False}})  # fmt: skip
    page = client.get(reverse("tenants:person_detail", args=[sara.pk])).content.decode()
    assert 'id="where-title">Location</h2>' in page and 'class="map-tile"' in page
    assert "23.7812, 90.4074" in page  # recent places
    assert "</span>Battery low</span>" in page and "9%" in page  # in the device's row
    assert "Add another" not in page and "Full history" in page  # adding is in the header menu
    assert "alert-line" not in page and "statbar" not in page  # just the tables


def test_device_page_shows_timeline_and_vitals(client, paired):
    device, phone = paired
    for lat in (23.780, 23.781):  # ~110 m apart: both on the street-level map
        phone.checkin({"location": {"lat": lat, "lon": 90.4}, "battery": {"percent": 9}})
    page = client.get(reverse("devices:detail", args=[device.pk])).content.decode()
    assert "Today" in page and page.count('class="loc-row"') == 2
    assert 'class="map-trail"' in page and '<td class="text-critical">9%</td>' in page
    assert "alert-line" not in page and "statbar" not in page and "Show older" not in page
    for n in range(6):
        DeviceLocation.objects.create(device=device, recorded_at=timezone.now() - timedelta(days=1),
                                      latitude=23.7 + n / 100, longitude=90.4)  # fmt: skip
    page = client.get(reverse("devices:detail", args=[device.pk])).content.decode()
    assert page.count('class="loc-row"') == 8 and "Show older" in page
    assert page.count("<tbody") == page.count("</tbody>")


def test_maps_can_be_turned_off(client, paired, settings):
    device, phone = paired
    settings.MAP_TILE_URL = ""
    phone.checkin({"location": {"lat": 23.78, "lon": 90.4}})
    page = client.get(reverse("devices:detail", args=[device.pk])).content.decode()
    assert "map-tile" not in page and "23.780000, 90.400000" in page and "Open map" in page


def test_computers_without_location_skip_the_history_card(client, parent, sara):
    client.force_login(parent)
    device, code = add_device(client, sara, platform="windows", name="Family PC")
    pair_computer(device, code).checkin({})
    page = client.get(reverse("devices:detail", args=[device.pk])).content.decode()
    # No location section at all for a computer: nothing to show and nothing to do.
    assert "where-title" not in page and "Not shared yet" not in page
    assert "About this device" in page and "Remove device" in page


# --------------------------------------------------------------------------- the people list


def test_people_list_searches_and_puts_problems_first(client, parent, family, paired):
    device, phone = paired
    phone.checkin({"battery": {"percent": 5, "charging": False}})  # Sara: low
    Person.objects.create(account=family, kind="child", name="Abir")
    Person.objects.create(account=family, kind="child", name="Zayn")
    url = reverse("tenants:people")

    page = client.get(url).content.decode()
    # Sara needs a look, so she leads, ahead of alphabetical order.
    assert page.index(">Sara</a>") < page.index(">Abir</a>") < page.index(">Zayn</a>")
    assert 'title="1 need a look"' in page  # the red count on the sidebar link
    assert "plist-filter" not in page  # no filter tabs, just search

    page = client.get(url, {"q": "zay"}).content.decode()
    assert ">Zayn</a>" in page and ">Abir</a>" not in page and "1 of 3" in page
    page = client.get(url, {"q": "nobody"}).content.decode()
    assert "Nobody matches" in page


def test_child_with_only_a_computer_has_no_location_section(client, parent, sara):
    client.force_login(parent)
    device, code = add_device(client, sara, platform="macos", name="Sara's Mac")
    pair_computer(device, code).checkin({"battery": {"percent": 70}})
    page = client.get(reverse("tenants:person_detail", args=[sara.pk])).content.decode()
    assert "map-tile" not in page and "where-title" not in page
    assert f"?person={sara.pk}&amp;platform=ios" in page  # offer to add a phone
    assert "70%" in page and "alert-line" not in page


def test_a_family_can_add_a_wife_but_not_staff(client, parent, family):
    client.force_login(parent)
    page = client.get(reverse("tenants:person_create")).content.decode()
    assert "Wife" in page and "Staff member" not in page
    client.post(reverse("tenants:person_create"), {"kind": "wife", "name": "Nadia", "age": 34})
    assert Person.objects.get(name="Nadia").kind == "wife"
    resp = client.post(
        reverse("tenants:person_create"), {"kind": "staff", "name": "Bob", "age": 40}
    )
    assert resp.status_code == 200 and not Person.objects.filter(name="Bob").exists()
    page = client.get(reverse("tenants:people")).content.decode()
    assert '<h1 class="page-title">People</h1>' in page and "Wife, 34" in page


def test_add_device_form_offers_people_and_groups_platforms(client, parent, sara):
    client.force_login(parent)
    page = client.get(reverse("devices:create"), {"person": sara.pk}).content.decode()
    assert "Select an option" not in page and "---------" not in page
    assert (
        f'<option value="{sara.pk}" selected>Sara</option>' in page and ">Shared</option>" in page
    )
    assert 'optgroup label="Computers"' in page
    resp = client.post(reverse("devices:create"), {"platform": "", "name": "x", "person": ""})
    assert resp.status_code == 200 and not Device.objects.exists()  # the type must be chosen


def test_adding_or_editing_a_person_lands_on_their_page(client, parent):
    client.force_login(parent)
    resp = client.post(
        reverse("tenants:person_create"), {"kind": "child", "name": "Mira", "age": 7}
    )
    mira = Person.objects.get(name="Mira")
    assert resp["Location"] == reverse("tenants:person_detail", args=[mira.pk])
    resp = client.post(reverse("tenants:person_update", args=[mira.pk]),
                       {"kind": "child", "name": "Mira K", "age": 7})  # fmt: skip
    assert resp["Location"] == reverse("tenants:person_detail", args=[mira.pk])


def test_android_pair_page_offers_the_app_from_this_dashboard(
    client, parent, sara, settings, tmp_path
):
    settings.PHONE_APP_DIR = tmp_path
    client.force_login(parent)
    page = add_device(client, sara, with_page=True)[2]
    assert "no Android build of NexGuard yet" in page and "/d/app/NexGuard.apk" not in page
    (tmp_path / "NexGuard-1.0.0-3.apk").write_bytes(b"apk")
    page = add_device(client, sara, name="Sara's tablet", with_page=True)[2]
    assert 'href="http://testserver/d/app/NexGuard.apk"' in page and "own camera" in page
    client.logout()  # no sign-in: the phone opens the link
    resp = client.get("/d/app/NexGuard.apk")
    assert resp.status_code == 200 and b"".join(resp.streaming_content) == b"apk"
    assert resp["Content-Type"] == "application/vnd.android.package-archive"
    assert resp["Content-Disposition"] == 'attachment; filename="NexGuard.apk"'


def test_iphone_pair_page_links_to_testflight_when_set(client, parent, sara, settings):
    client.force_login(parent)
    page = add_device(client, sara, platform="ios", name="Sara's iPhone", with_page=True)[2]
    assert "Set <code>IOS_APP_URL</code>" in page
    settings.IOS_APP_URL = "https://testflight.apple.com/join/AbCd1234"
    page = add_device(client, sara, platform="ios", name="Sara's iPad", with_page=True)[2]
    assert 'href="https://testflight.apple.com/join/AbCd1234"' in page and "TestFlight" in page
