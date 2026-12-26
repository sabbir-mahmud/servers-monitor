"""Accounts: the unit of ownership. Every server, monitor, channel, job, schedule, status
page, alert and audit row belongs to exactly one account, and people only
ever see the accounts they're members of.

- Account    a family, a solo developer or a company
- Membership a user's role in one account (a user can belong to several)
- Person     someone whose devices the account looks after: a child in a family, a
             staff member in a company. Optional login (`user`).
"""

import uuid
from datetime import date

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone
from django.utils.text import slugify

from .roles import Kind, Role, has_feature, permissions_for, roles_for


class AccountQuerySet(models.QuerySet):
    def for_user(self, user):
        return self.filter(memberships__user=user)


class Account(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid7, editable=False)
    name = models.CharField(max_length=100)
    # Stable handle for settings (OIDC_ACCOUNT) and, later, URLs. Never shown as a secret.
    slug = models.SlugField(max_length=60, unique=True)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    objects = AccountQuerySet.as_manager()

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = unique_slug(self.name)
        super().save(*args, **kwargs)

    def has(self, feature: str) -> bool:
        return has_feature(self.kind, feature)

    @property
    def roles(self) -> list[Role]:
        return roles_for(self.kind)

    @property
    def people_label(self) -> str:
        return "People" if self.kind == Kind.FAMILY else "Staff"

    @property
    def lists_devices(self) -> bool:
        """Has a Devices page next to Servers. A family sees its devices under People."""
        return self.has("devices") and self.has("servers")

    @property
    def machine_label(self) -> str:
        """What the agent's machines are called: a solo developer's laptop and VPS are
        "devices"; a company runs "servers"."""
        return "device" if self.kind == Kind.SOLO else "server"

    @property
    def person_label(self) -> str:
        return "person" if self.kind == Kind.FAMILY else "staff member"


def unique_slug(name: str) -> str:
    base = slugify(name)[:50] or "account"
    slug, n = base, 1
    while Account.objects.filter(slug=slug).exists():
        n += 1
        slug = f"{base}-{n}"
    return slug


class Membership(models.Model):
    account = models.ForeignKey(Account, on_delete=models.CASCADE, related_name="memberships")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="memberships"
    )
    role = models.CharField(max_length=10, choices=Role.choices)
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(fields=["account", "user"], name="membership_one_per_user"),
        ]

    def __str__(self):
        return f"{self.user} · {self.role} in {self.account}"

    @property
    def permissions(self) -> frozenset[str]:
        return permissions_for(self.account.kind, self.role)

    @property
    def role_label(self) -> str:
        return Role(self.role).label

    @property
    def is_owner(self) -> bool:
        return self.role == Role.OWNER


class PersonKind(models.TextChoices):
    CHILD = "child", "Child"
    WIFE = "wife", "Wife"
    HUSBAND = "husband", "Husband"
    MOTHER = "mother", "Mother"
    FATHER = "father", "Father"
    PARTNER = "partner", "Partner"
    RELATIVE = "relative", "Other family"
    STAFF = "staff", "Staff member"


# Who a family account can add; a company only adds staff.
FAMILY_KINDS = tuple(k for k in PersonKind if k != PersonKind.STAFF)

MAX_AGE = 120


def years_before(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year - years)
    except ValueError:  # 29 February
        return day.replace(year=day.year - years, day=28)


class Person(models.Model):
    """Whose devices these are. Devices point here (phase 2); alerts and the parent home
    page are grouped by person."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid7, editable=False)
    account = models.ForeignKey(Account, on_delete=models.CASCADE, related_name="people")
    kind = models.CharField(max_length=10, choices=PersonKind.choices)
    name = models.CharField(max_length=100)
    # Parents type an age, not a birthday. Kept as the day they'd have turned it (the day it
    # was typed, that many years back), so it goes up by itself. Empty for staff.
    born_about = models.DateField(null=True, blank=True, editable=False)
    email = models.EmailField(blank=True, help_text="Optional. Staff: their work address.")
    notes = models.CharField(max_length=200, blank=True)
    # A staff member who also signs in (to see their own devices). Never required.
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                "account",
                Lower("name"),
                name="person_name_unique_per_account",
                violation_error_message="Someone in this account already has that name.",
            ),
            models.CheckConstraint(
                condition=Q(
                    kind__in=[
                        "child",
                        "wife",
                        "husband",
                        "mother",
                        "father",
                        "partner",
                        "relative",
                        "staff",
                    ]
                ),  # fmt: skip
                name="person_kind_valid",
            ),
        ]

    def __str__(self):
        return self.name

    @property
    def age(self) -> int | None:
        if self.born_about is None:
            return None
        today, born = timezone.localdate(), self.born_about
        return today.year - born.year - ((today.month, today.day) < (born.month, born.day))

    @age.setter
    def age(self, years: int | None) -> None:
        self.born_about = None if years is None else years_before(timezone.localdate(), years)

    @property
    def initials(self) -> str:
        parts = self.name.split()
        return "".join(p[0] for p in parts[:2]).upper() or "?"
