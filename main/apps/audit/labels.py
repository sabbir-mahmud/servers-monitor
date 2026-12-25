"""Audit entries in plain words, for families. Other accounts see the raw action names, which
are what they search and filter by."""

LABELS = {
    "account.create": "Created the account",
    "account.leave": "Left the account",
    "account.update": "Changed account settings",
    "activity.view": "Looked at location or activity",
    "alert.acknowledge": "Acknowledged an alert",
    "channel.create": "Added a notification channel",
    "channel.delete": "Removed a notification channel",
    "channel.update": "Changed a notification channel",
    "device.beep": "Made a phone ring",
    "device.code_cancel": "Cancelled a pairing code",
    "device.controls": "Changed device controls",
    "device.create": "Added a device",
    "device.delete": "Removed a device",
    "device.new_code": "Made a new pairing code",
    "device.pair": "Device paired",
    "device.update": "Changed a device",
    "person.create": "Added a person",
    "person.delete": "Removed a person",
    "person.update": "Changed a person",
    # Places were removed; entries from before stay readable.
    "place.create": "Added a place",
    "place.delete": "Removed a place",
    "place.update": "Changed a place",
    "user.invite": "Invited a member",
    "user.invite_accepted": "Joined the account",
    "user.invite_revoked": "Cancelled an invitation",
    "user.remove": "Removed a member",
    "user.role": "Changed a member's role",
    "user.update": "Changed a member's details",
}


NAMES = {"fields": "Changed", "kind": "Type"}


def label(action: str) -> str:
    return LABELS.get(action) or action.replace(".", " ").replace("_", " ").capitalize()


def details(data: dict) -> str:
    """{"fields": ["name", "age"]} -> "Changed: name, age". Ids mean nothing to a reader."""
    parts = []
    for key, value in (data or {}).items():
        if key == "subject" or value in ("", None, [], {}):
            continue
        if isinstance(value, bool):
            value = "yes" if value else "no"
        elif isinstance(value, list | tuple):
            value = ", ".join(str(v).replace("_", " ") for v in value)
        name = NAMES.get(key) or key.replace("_", " ").capitalize()
        parts.append(f"{name}: {value}")
    return "; ".join(parts)
