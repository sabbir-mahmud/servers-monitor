"""Accounts: sign-in by username or email, invitations, sign-up with approval, password
reset (email and admin link), user management guards, and the security properties."""

from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditLog
from apps.tenants.models import Membership
from apps.users import accounts
from apps.users.models import Invitation

from .conftest import acme, add_member, make_account, make_server

pytestmark = pytest.mark.django_db
User = get_user_model()
GOOD_PASSWORD = "correct-horse-battery-9"


@pytest.fixture(autouse=True)
def sync_mail(monkeypatch):
    """Send mail inline so the test can read mail.outbox right away."""
    monkeypatch.setattr(accounts, "send_async", accounts._send)


@pytest.fixture
def email_on(settings):
    settings.EMAIL_ENABLED = True


def make_user(username, role="Viewer", password=GOOD_PASSWORD, **kw):
    user = User.objects.create_user(username, password=password, **kw)
    if role:
        add_member(user, role)
    return user


def login(client, username, password=GOOD_PASSWORD):
    return client.post(reverse("login"), {"username": username, "password": password})


# ---------------------------------------------------------------- sign in


def test_sign_in_with_username_or_email_case_insensitive(client, roles):
    make_user("sabbir", email="Sabbir@Example.com")
    assert login(client, "SABBIR")["Location"] == reverse("home")
    client.logout()
    assert login(client, "sabbir@example.com").status_code == 302


def test_pending_account_explained_only_with_right_password(client, roles):
    make_user("newbie", role=None, is_active=False, pending_approval=True)
    assert b"waiting for an administrator" in login(client, "newbie").content
    assert b"waiting for an administrator" not in login(client, "newbie", "wrong-pass-123").content


def test_emails_are_unique_case_insensitively(roles):
    make_user("a", email="ops@example.com")
    with pytest.raises(IntegrityError):
        make_user("b", email="OPS@example.com")


# ---------------------------------------------------------------- forgot password


def _normalised(response, email) -> list[str]:
    """Page lines with the per-request noise removed: the submitted address, CSRF tokens
    and CSP nonces. What's left must not depend on whether the account exists."""
    import re

    text = response.content.decode().replace(email, "EMAIL")
    text = re.sub(
        r'(csrfmiddlewaretoken" value=|X-CSRFToken": |nonce=)"?[^"\s>]+', r"\1TOKEN", text
    )
    return text.splitlines()


def test_forgot_password_sends_link_and_never_reveals_accounts(client, roles, email_on, mailoutbox):
    make_user("sabbir", email="sabbir@example.com")
    known = client.post(reverse("password_forgot"), {"email": "sabbir@example.com"})
    unknown = client.post(reverse("password_forgot"), {"email": "nobody@example.com"})
    assert known.status_code == unknown.status_code == 200
    assert _normalised(known, "sabbir@example.com") == _normalised(unknown, "nobody@example.com")
    (message,) = mailoutbox
    assert message.to == ["sabbir@example.com"] and "/password/reset/" in message.body
    assert AuditLog.objects.filter(action="auth.password_reset_requested").count() == 2


def test_forgot_password_skips_inactive_accounts_and_rate_limits(
    client, roles, email_on, mailoutbox
):
    make_user("gone", email="gone@example.com", is_active=False)
    client.post(reverse("password_forgot"), {"email": "gone@example.com"})
    assert mailoutbox == []
    for _ in range(3):
        client.post(reverse("password_forgot"), {"email": "x@example.com"})
    assert (
        b"Too many reset requests"
        in client.post(reverse("password_forgot"), {"email": "x@example.com"}).content
    )


def test_without_email_the_page_points_to_an_admin(client, roles, settings):
    settings.EMAIL_ENABLED = False
    page = client.get(reverse("password_forgot")).content.decode()
    assert "an administrator resets passwords" in page and 'name="email"' not in page


def _reset_via(client, link, password="brand-new-password-42"):
    path = link.split("testserver")[-1]
    landing = client.get(path)
    assert landing.status_code == 302  # Django hides the token from the address bar
    return client.post(landing["Location"], {"new_password1": password, "new_password2": password})


def test_reset_link_works_once(client, rf, roles):
    user = make_user("sabbir", email="s@example.com")
    request = rf.get("/")
    link = accounts.reset_link(request, user)
    assert _reset_via(client, link)["Location"] == reverse("login")
    assert login(client, "sabbir", "brand-new-password-42").status_code == 302
    client.logout()
    reused = client.get(link.split("testserver")[-1], follow=True)
    assert (
        b"doesn&#x27;t work any more" in reused.content
        or b"doesn't work any more" in reused.content
    )
    assert AuditLog.objects.filter(action="auth.password_reset", target="sabbir").exists()


def test_reset_rejects_weak_password(client, rf, roles):
    user = make_user("sabbir")
    resp = _reset_via(client, accounts.reset_link(rf.get("/"), user), password="123456789")
    assert resp.status_code == 200
    user.refresh_from_db()
    assert user.check_password(GOOD_PASSWORD)


# ---------------------------------------------------------------- invitations


def test_invite_accept_creates_account_with_role(client, admin_user):
    client.force_login(admin_user)
    page = client.post(reverse("users:invite"), {"email": "dev@example.com", "role": "operator"})
    link = page.content.decode().split('id="invite-link" class="text-break">')[1].split("<")[0]
    client.logout()
    path = link.split("testserver")[-1]
    assert b"dev@example.com" in client.get(path).content
    resp = client.post(path, {"username": "dev", "first_name": "Dev", "last_name": "One",
                              "password1": GOOD_PASSWORD, "password2": GOOD_PASSWORD})  # fmt: skip
    assert resp["Location"] == reverse("home")
    user = User.objects.get(username="dev")
    assert user.email == "dev@example.com" and accounts.role_of(user, acme()) == "operator"
    assert (
        client.get(reverse("fleet:dashboard"), {"kind": "server"}).status_code == 200
    )  # signed in
    client.logout()
    assert client.get(path).status_code == 404  # single use


def test_invitations_expire_and_can_be_revoked(client, admin_user):
    expired, raw1 = Invitation.issue(acme(), "a@example.com", "Viewer", admin_user)
    Invitation.objects.filter(pk=expired.pk).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    assert client.get(reverse("accept_invite", args=[raw1])).status_code == 404
    live, raw2 = Invitation.issue(acme(), "b@example.com", "Viewer", admin_user)
    client.force_login(admin_user)
    client.post(reverse("users:invite_revoke", args=[live.pk]))
    client.logout()
    assert client.get(reverse("accept_invite", args=[raw2])).status_code == 404
    assert client.get(reverse("accept_invite", args=["not-a-real-token"])).status_code == 404


def test_members_page_is_one_table_with_open_invitations(client, admin_user):
    client.force_login(admin_user)
    url = reverse("users:list")
    page = client.get(url).content.decode()
    assert page.count("<table") == 1 and "(you)" in page and "Invitations" not in page
    assert page.count(reverse("users:invite")) == 1  # one Invite button
    invite, _ = Invitation.issue(acme(), "a@example.com", "viewer", admin_user)
    page = client.get(url).content.decode()
    assert page.count("<table") == 1 and "a@example.com" in page and "Expires " in page
    assert reverse("users:invite_revoke", args=[invite.pk]) in page


def test_member_page_offers_only_what_applies(client, admin_user, roles):
    other = make_user("ops", role="viewer")
    client.force_login(admin_user)
    page = client.get(reverse("users:detail", args=[other.pk])).content.decode()
    for action in ("role", "save", "reset_link", "deactivate", "remove"):
        assert page.count(f'name="action" value="{action}"') == 1, action
    assert 'value="reset_2fa"' not in page  # they have no authenticator
    mine = client.get(reverse("users:detail", args=[admin_user.pk])).content.decode()
    assert 'name="action"' not in mine and reverse("settings") in mine


def test_reinviting_replaces_the_old_link(client, admin_user):
    client.force_login(admin_user)
    client.post(reverse("users:invite"), {"email": "dev@example.com", "role": "viewer"})
    client.post(reverse("users:invite"), {"email": "DEV@example.com", "role": "admin"})
    states = sorted(i.state for i in Invitation.objects.all())
    assert states == ["pending", "revoked"]


def test_cannot_invite_a_current_member(client, admin_user):
    make_user("taken", email="taken@example.com")
    client.force_login(admin_user)
    resp = client.post(reverse("users:invite"), {"email": "Taken@example.com", "role": "viewer"})
    assert b"already a member of Acme" in resp.content and not Invitation.objects.exists()


def test_existing_login_joins_a_second_account(client, admin_user):
    """A parent who is also a developer: one login, two accounts, a role in each."""
    family = make_account("The Rahmans", kind="family")
    parent = make_user("parent", role=None, email="parent@example.com")
    add_member(parent, "owner", family)
    _, raw = Invitation.issue(acme(), "parent@example.com", "operator", admin_user)
    path = reverse("accept_invite", args=[raw])
    assert b"Sign in to join" in client.get(path).content  # not signed in: no new login
    client.force_login(parent)
    assert b"Join as parent" in client.get(path).content
    assert client.post(path)["Location"] == reverse("home")
    assert accounts.role_of(parent, acme()) == "operator"
    assert accounts.role_of(parent, family) == "owner"  # untouched
    assert User.objects.filter(email__iexact="parent@example.com").count() == 1


def test_invitation_token_stored_hashed(admin_user):
    invite, raw = Invitation.issue(acme(), "x@example.com", "Viewer", admin_user)
    assert raw not in invite.token_hash and Invitation.find(raw) == invite


def test_invite_email_sent_when_configured(client, admin_user, email_on, mailoutbox):
    client.force_login(admin_user)
    client.post(reverse("users:invite"), {"email": "dev@example.com", "role": "viewer"})
    (message,) = mailoutbox
    assert message.to == ["dev@example.com"] and "/invite/" in message.body


# ---------------------------------------------------------------- sign-up


def test_signup_off_by_default(client):
    assert client.get(reverse("signup")).status_code == 404


@pytest.mark.parametrize("kind", ["family", "solo", "company"])
def test_signup_creates_an_account_of_the_chosen_kind(client, admin_user, settings, kind):
    settings.ALLOW_SIGNUP = True
    server = make_server("acme-db")[0]
    resp = client.post(reverse("signup"), {
        "kind": kind, "account_name": "Mine", "email": "new@example.com", "username": "newbie",
        "first_name": "New", "last_name": "", "password1": GOOD_PASSWORD, "password2": GOOD_PASSWORD,
    })  # fmt: skip
    assert resp["Location"] == reverse("home")
    user = User.objects.get(username="newbie")
    (membership,) = Membership.objects.filter(user=user)
    assert user.is_active and membership.role == "owner" and membership.account.kind == kind
    assert membership.account.name == "Mine"
    # Signed in, in the new account, and Acme's server is nowhere to be seen.
    assert client.get(reverse("fleet:server_detail", args=[server.pk])).status_code in (403, 404)
    if kind != "family":
        assert b"acme-db" not in client.get(reverse("fleet:dashboard"), {"kind": "server"}).content


# ---------------------------------------------------------------- management guards


def test_owner_cannot_lock_themselves_out(client, roles):
    owner = make_user("boss", role="owner")
    client.force_login(owner)
    client.post(reverse("users:detail", args=[owner.pk]), {"action": "deactivate"})
    client.post(reverse("users:detail", args=[owner.pk]), {"action": "remove"})
    owner.refresh_from_db()
    assert owner.is_active and accounts.role_of(owner, acme()) == "owner"
    with pytest.raises(accounts.AccountError, match="only owner"):
        accounts.set_role(Membership.objects.get(user=owner), "viewer")


def test_role_change_and_deactivation_sign_out(client, admin_user, roles):
    victim = make_user("ops", role="Operator", email="ops@example.com")
    other = client.__class__()
    other.force_login(victim)
    assert other.get(reverse("fleet:dashboard"), {"kind": "server"}).status_code == 200
    client.force_login(admin_user)
    client.post(reverse("users:detail", args=[victim.pk]), {"action": "role", "role": "viewer"})
    assert accounts.role_of(victim, acme()) == "viewer"
    client.post(reverse("users:detail", args=[victim.pk]), {"action": "deactivate"})
    assert (
        other.get(reverse("fleet:dashboard"), {"kind": "server"}).status_code == 302
    )  # session dead
    assert AuditLog.objects.filter(action="user.deactivate", target="ops").exists()


def test_two_owners_can_demote_each_other_but_not_the_last(roles):
    first, second = make_user("one", role="owner"), make_user("two", role="owner")
    accounts.set_role(Membership.objects.get(user=second), "admin", actor=first)
    with pytest.raises(accounts.AccountError):
        accounts.set_role(Membership.objects.get(user=first), "admin", actor=second)


def test_admins_cannot_touch_owners(admin_user, roles):
    owner = make_user("boss", role="owner")
    with pytest.raises(accounts.AccountError, match="Only an owner"):
        accounts.set_role(Membership.objects.get(user=owner), "viewer", actor=admin_user)
    viewer = make_user("v", role="viewer")
    with pytest.raises(accounts.AccountError, match="Only an owner"):
        accounts.set_role(Membership.objects.get(user=viewer), "owner", actor=admin_user)


def test_admin_reset_link_shown_once(client, admin_user, roles):
    victim = make_user("ops")
    client.force_login(admin_user)
    page = client.post(reverse("users:detail", args=[victim.pk]), {"action": "reset_link"}).content
    assert b"/password/reset/" in page
    assert b"/password/reset/" not in client.get(reverse("users:detail", args=[victim.pk])).content


def test_only_admins_manage_users(client, operator):
    client.force_login(operator)
    assert client.get(reverse("users:list")).status_code == 403
    assert client.get(reverse("users:invite")).status_code == 403


# ---------------------------------------------------------------- own account


def test_change_own_password_keeps_this_session_only(client, roles):
    user = make_user("me")
    elsewhere = client.__class__()
    elsewhere.force_login(user)
    client.force_login(user)
    resp = client.post(reverse("settings"), {"action": "password", "old_password": GOOD_PASSWORD,
                                            "new_password1": "another-good-pass-7", "new_password2": "another-good-pass-7"})  # fmt: skip
    assert resp.status_code == 302
    assert client.get(reverse("settings")).status_code == 200
    assert elsewhere.get(reverse("fleet:dashboard"), {"kind": "server"}).status_code == 302


def test_profile_email_must_be_unique(client, roles):
    make_user("a", email="a@example.com")
    me = make_user("me")
    client.force_login(me)
    resp = client.post(
        reverse("settings"),
        {"action": "profile", "first_name": "", "last_name": "", "email": "A@example.com"},
    )
    assert b"Another account already uses this email" in resp.content


def test_invite_page_while_signed_in_uses_auth_layout(client, admin_user):
    _, raw = Invitation.issue(acme(), "x@example.com", "Viewer", admin_user)
    client.force_login(admin_user)
    page = client.get(reverse("accept_invite", args=[raw])).content.decode()
    assert "Join Acme" in page and "Sign out" in page and 'id="sidebar"' not in page


# ---------------------------------------------------------------- settings


def test_one_settings_page_for_the_login_and_the_account(client, admin_user):
    admin_user.memberships.update(role="owner")
    client.force_login(admin_user)
    url = reverse("settings")
    for old in ("/account/", "/settings/account/"):
        assert client.get(old)["Location"] == url
    page = client.get(url).content.decode()
    for action in ("profile", "password", "account"):
        assert page.count(f'name="action" value="{action}"') == 1, action
    assert 'value="leave"' not in page  # the only owner has nothing to press
    assert '<details class="set-more">' in page
    bad = client.post(url, {"action": "password", "old_password": "nope"}).content.decode()
    assert '<details class="set-more" open>' in bad
    client.post(url, {"action": "account", "name": "Acme Two"})
    assert acme().__class__.objects.filter(name="Acme Two").exists()
    assert client.post(url, {"action": "nonsense"}).status_code == 404


def test_settings_actions_respect_the_role(client, admin_user, roles):
    viewer = make_user("eve", role="viewer")
    client.force_login(viewer)
    url, account = reverse("settings"), viewer.memberships.get().account
    assert 'value="account"' not in client.get(url).content.decode()
    assert client.post(url, {"action": "account", "name": "Mine"}).status_code == 404
    account.refresh_from_db()
    assert account.name != "Mine"
    client.post(url, {"action": "leave"})
    assert not viewer.memberships.exists()


def test_the_only_owner_cannot_leave(client, django_user_model):
    from tests.conftest import add_member, make_account

    boss = django_user_model.objects.create_user("solo-boss", "sb@example.com", GOOD_PASSWORD)
    add_member(boss, "owner", make_account("Lone", "family"))
    client.force_login(boss)
    client.post(reverse("settings"), {"action": "leave"})
    assert boss.memberships.count() == 1


def test_settings_without_an_account_has_only_the_login_half(client, django_user_model):
    client.force_login(
        django_user_model.objects.create_user("lost", "l@example.com", GOOD_PASSWORD)
    )
    page = client.get(reverse("settings")).content.decode()
    assert 'value="profile"' in page and 'value="leave"' not in page
    assert client.post(reverse("settings"), {"action": "leave"}).status_code == 404


def test_sign_in_page_is_one_short_form(client, roles):
    make_user("me")
    page = client.get(reverse("login")).content.decode()
    assert page.count("<form") == 1 and reverse("password_forgot") in page
    assert reverse("signup") not in page  # sign-up is off by default
    bad = client.post(reverse("login"), {"username": "me", "password": "nope"}).content.decode()
    assert "Wrong username, email or password." in bad and 'value="me"' in bad
