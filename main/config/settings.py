"""
Settings for the NexGuard control plane ("main").

Environment-driven (12-factor): copy `.env.example` to `.env` and override per
environment. Nothing in this file should need editing between local, staging
and production.
"""

import sys
from pathlib import Path

from decouple import Csv, config
from django.core.exceptions import ImproperlyConfigured
from django.utils.csp import CSP

BASE_DIR = Path(__file__).resolve().parent.parent

# One version for the dashboard and the agent: the repo's VERSION file. A test keeps agent/server_monitor_agent.py's VERSION in step.
try:
    APP_VERSION = (BASE_DIR.parent / "VERSION").read_text().strip()
except OSError:
    APP_VERSION = "dev"

# ---------------------------------------------------------------------------#
# Core
# ---------------------------------------------------------------------------#

SECRET_KEY = config("SECRET_KEY")  # no default: fail loudly
SECRET_KEY_FALLBACKS = config("SECRET_KEY_FALLBACKS", default="", cast=Csv())
DEBUG = config("DEBUG", default=False, cast=bool)
ALLOWED_HOSTS = config("ALLOWED_HOSTS", default="localhost,127.0.0.1,[::1]", cast=Csv())
CSRF_TRUSTED_ORIGINS = config("CSRF_TRUSTED_ORIGINS", default="", cast=Csv())

AUTH_USER_MODEL = "users.User"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    # Lets WhiteNoise serve static files under runserver too. Django's own handler sends no
    # Cache-Control, so browsers kept using an old app.css until a hard reload.
    "whitenoise.runserver_nostatic",
    "django.contrib.staticfiles",
    "apps.core",
    "apps.tenants",
    "apps.devices",
    "apps.users",
    "apps.audit",
    "apps.fleet",
    "apps.operations",
    "apps.automations",
    "apps.alerts",
    "apps.monitors",
    "apps.agent_api",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # WhiteNoise must sit directly below SecurityMiddleware.
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    # request.account + the user's permissions in it; before anything checks permissions.
    "apps.tenants.middleware.CurrentAccountMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "django.middleware.csp.ContentSecurityPolicyMiddleware",
    "apps.core.middleware.HtmxMiddleware",
    "apps.users.middleware.Require2FAMiddleware",
]

ROOT_URLCONF = "config.urls"
ADMIN_URL = config("ADMIN_URL", default="admin/")

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.template.context_processors.csp",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "apps.core.context_processors.site",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# ---------------------------------------------------------------------------#
# Database
# ---------------------------------------------------------------------------#

# SQLite in WAL mode: readers never block the one writer, and the web and relay processes
# share the file safely. IMMEDIATE transactions take the write lock up front, so two writers
# queue on busy_timeout instead of failing with "database is locked" halfway through.
SQLITE_PATH = Path(config("SQLITE_PATH", default=str(BASE_DIR / "db.sqlite3")))
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": SQLITE_PATH,
        "OPTIONS": {
            "transaction_mode": "IMMEDIATE",
            "timeout": 20,
            "init_command": (
                "PRAGMA journal_mode=WAL;"
                "PRAGMA synchronous=NORMAL;"
                "PRAGMA busy_timeout=20000;"
                "PRAGMA foreign_keys=ON;"
                "PRAGMA temp_store=MEMORY;"
                "PRAGMA cache_size=-20000;"
            ),
        },
        "CONN_MAX_AGE": config("DB_CONN_MAX_AGE", default=600, cast=int),
        "CONN_HEALTH_CHECKS": True,
    }
}

# The test runner cannot DROP the test DB while a persistent connection is attached.
if "test" in sys.argv or "pytest" in sys.modules:
    DATABASES["default"]["CONN_MAX_AGE"] = 0

# ---------------------------------------------------------------------------#
# Authentication
# ---------------------------------------------------------------------------#

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 10},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
# Sign in with a username or an email address.
AUTHENTICATION_BACKENDS = ["apps.users.backends.UsernameOrEmailBackend"]

# Single sign-on with an OpenID Connect provider (docs/configuration.md#single-sign-on).
# On when OIDC_RP_CLIENT_ID is set. Local accounts keep working (superusers only ever sign
# in locally: they're the break-glass accounts).
OIDC_RP_CLIENT_ID = config("OIDC_RP_CLIENT_ID", default="")
OIDC_ENABLED = bool(OIDC_RP_CLIENT_ID)
OIDC_RP_CLIENT_SECRET = config("OIDC_RP_CLIENT_SECRET", default="")
OIDC_OP_AUTHORIZATION_ENDPOINT = config("OIDC_OP_AUTHORIZATION_ENDPOINT", default="")
OIDC_OP_TOKEN_ENDPOINT = config("OIDC_OP_TOKEN_ENDPOINT", default="")
OIDC_OP_USER_ENDPOINT = config("OIDC_OP_USER_ENDPOINT", default="")
OIDC_OP_JWKS_ENDPOINT = config("OIDC_OP_JWKS_ENDPOINT", default="")
OIDC_RP_SIGN_ALGO = config("OIDC_RP_SIGN_ALGO", default="RS256")
OIDC_RP_SCOPES = config("OIDC_RP_SCOPES", default="openid email profile")
OIDC_PROVIDER_NAME = config("OIDC_PROVIDER_NAME", default="single sign-on")
OIDC_GROUPS_CLAIM = config("OIDC_GROUPS_CLAIM", default="groups")
OIDC_ADMIN_GROUPS = config("OIDC_ADMIN_GROUPS", default="", cast=Csv())
OIDC_OPERATOR_GROUPS = config("OIDC_OPERATOR_GROUPS", default="", cast=Csv())
OIDC_VIEWER_GROUPS = config("OIDC_VIEWER_GROUPS", default="", cast=Csv())
OIDC_DEFAULT_ROLE = config("OIDC_DEFAULT_ROLE", default="")  # for people in no mapped group
OIDC_CREATE_USERS = config("OIDC_CREATE_USERS", default=True, cast=bool)  # no invitation needed
# The account SSO users join (its slug); default: the oldest company account.
OIDC_ACCOUNT = config("OIDC_ACCOUNT", default="")
OIDC_ALLOW_UNVERIFIED_EMAIL = config("OIDC_ALLOW_UNVERIFIED_EMAIL", default=False, cast=bool)
OIDC_USE_PKCE = True
OIDC_USERNAME_ALGO = "apps.users.sso.username_for"
LOGIN_REDIRECT_URL_FAILURE = "/login/?sso=failed"
if OIDC_ENABLED:
    AUTHENTICATION_BACKENDS.append("apps.users.sso.SSOBackend")
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "home"
LOGOUT_REDIRECT_URL = "login"

SESSION_COOKIE_AGE = config("SESSION_COOKIE_AGE", default=60 * 60 * 12, cast=int)
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = CSRF_COOKIE_SAMESITE = "Lax"

# Accounts: invitations (the default way in), password resets, optional self sign-up.
INVITATION_DAYS = config("INVITATION_DAYS", default=7, cast=int)
PASSWORD_RESET_TIMEOUT = config("PASSWORD_RESET_TIMEOUT", default=2 * 60 * 60, cast=int)
# Public sign-up (off by default). When on, anyone can create a Parent, Solo developer or
# Company account; it starts empty and sees nothing of any other account.
ALLOW_SIGNUP = config("ALLOW_SIGNUP", default=False, cast=bool)
# Admins must sign in with a second factor (authenticator app); everyone else may opt in.
REQUIRE_2FA_FOR_ADMINS = config("REQUIRE_2FA_FOR_ADMINS", default=True, cast=bool)

# Email (password resets, invitations). Without EMAIL_HOST nothing is sent: Admins hand
# out reset and invitation links themselves, which works fully offline. Django 6.1's MAILERS
# replaces the deprecated EMAIL_* settings; the .env names stay the familiar ones.
_SMTP_HOST = config("EMAIL_HOST", default="")
EMAIL_ENABLED = bool(_SMTP_HOST)
MAILERS = {
    "default": (
        {
            "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
            "OPTIONS": {
                "host": _SMTP_HOST,
                "port": config("EMAIL_PORT", default=587, cast=int),
                "username": config("EMAIL_HOST_USER", default=""),
                "password": config("EMAIL_HOST_PASSWORD", default=""),
                "use_tls": config("EMAIL_USE_TLS", default=True, cast=bool),
                "use_ssl": config("EMAIL_USE_SSL", default=False, cast=bool),
                "timeout": 15,
            },
        }
        if EMAIL_ENABLED
        # Development prints mail to the console; production without SMTP is deliberately
        # mail-free and says so if anything ever tries to send.
        else {"BACKEND": "django.core.mail.backends.console.EmailBackend"}
        if DEBUG
        else {"BACKEND": "apps.core.mail.DisabledEmailBackend"}
    )
}
DEFAULT_FROM_EMAIL = config("DEFAULT_FROM_EMAIL", default="NexGuard <noreply@localhost>")
SERVER_EMAIL = DEFAULT_FROM_EMAIL

LOGIN_FAILURE_LIMIT = config("LOGIN_FAILURE_LIMIT", default=6, cast=int)
LOGIN_ACCOUNT_FAILURE_LIMIT = config("LOGIN_ACCOUNT_FAILURE_LIMIT", default=20, cast=int)
LOGIN_IP_FAILURE_LIMIT = config("LOGIN_IP_FAILURE_LIMIT", default=50, cast=int)
LOGIN_FAILURE_TIMEOUT = config("LOGIN_FAILURE_TIMEOUT", default=900, cast=int)
# Only honour X-Forwarded-For when a trusted proxy overwrites it.
TRUST_PROXY_HEADERS = config("TRUST_PROXY_HEADERS", default=False, cast=bool)

# ---------------------------------------------------------------------------#
# I18N, static
# ---------------------------------------------------------------------------#

LANGUAGE_CODE = "en-us"
TIME_ZONE = config("TIME_ZONE", default="UTC")
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": (
            "whitenoise.storage.CompressedManifestStaticFilesStorage"
            if not DEBUG
            else "django.contrib.staticfiles.storage.StaticFilesStorage"
        ),
    },
}

# ---------------------------------------------------------------------------#
# Cache & relay
# ---------------------------------------------------------------------------#

# Run the web app as ONE Gunicorn worker (with threads), so this per-process cache is the
# whole cache: the login throttle needs no Redis round trips.
CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}

# The relay: agents and this dashboard both dial out to Redis over TLS (e.g. Upstash).
# Admin credentials: they create one ACL user per server and never leave this machine.
REDIS_URL = config("REDIS_URL", default="")
if REDIS_URL.startswith("redis://") and ".upstash.io" in REDIS_URL:
    REDIS_URL = "rediss://" + REDIS_URL.removeprefix("redis://")  # Upstash is TLS-only
if not REDIS_URL and not DEBUG and "test" not in sys.argv and "pytest" not in sys.modules:
    raise ImproperlyConfigured("REDIS_URL is required: agents reach the dashboard through it")
RELAY_KEY_PREFIX = config("RELAY_KEY_PREFIX", default="sm")
# Host agents should use if it differs from REDIS_URL's (rare: a different DNS name).
RELAY_PUBLIC_HOST = config("RELAY_PUBLIC_HOST", default="")
# Phones reach the relay over Upstash's HTTPS REST API: https://<the Upstash host> unless
# set here. Without Upstash, phones can't be paired.
RELAY_REST_URL = config("RELAY_REST_URL", default="")
# How long the bridge blocks waiting for agent messages per Redis command. Longer = fewer
# billed commands when idle; new servers are noticed within this many seconds.
RELAY_BLOCK_SECONDS = config("RELAY_BLOCK_SECONDS", default=60, cast=int)

# Redis usage meter on the System page (defaults: Upstash pay-as-you-go).
RELAY_FREE_COMMANDS = config("RELAY_FREE_COMMANDS", default=500_000, cast=int)
RELAY_PRICE_PER_100K = config("RELAY_PRICE_PER_100K", default=0.2, cast=float)

# Who watches the watcher: the relay process pings this URL every minute (create a check at
# healthchecks.io or similar). If pings stop, that service alerts you that monitoring is down.
WATCHDOG_URL = config("WATCHDOG_URL", default="")
# Daily database snapshots by the relay process (empty = a "backups" folder next to the db).
BACKUP_DIR = config("BACKUP_DIR", default="")
BACKUP_KEEP = config("BACKUP_KEEP", default=14, cast=int)
# Browser push: the contact push services see (mailto: or https:). Default: DEFAULT_FROM_EMAIL.
WEBPUSH_CONTACT = config("WEBPUSH_CONTACT", default="")

# Agents install from GitHub, not from this dashboard (which isn't reachable from servers).
AGENT_REPO = config("AGENT_REPO", default="sabbir-mahmud/servers-monitor")
AGENT_REF = config("AGENT_REF", default="main")  # pin to a release tag in production
AGENT_INSTALL_URL = f"https://raw.githubusercontent.com/{AGENT_REPO}/{AGENT_REF}/agent/install.sh"
# The agent files this dashboard ships with: their checksums go into every install and
# upgrade command, so servers only run code matching this deployment (see agentdist.py).
AGENT_DIST_DIR = Path(config("AGENT_DIST_DIR", default=str(BASE_DIR.parent / "agent")))

# ---------------------------------------------------------------------------#
# Monitoring behaviour
# ---------------------------------------------------------------------------#

SITE_NAME = config("SITE_NAME", default="NexGuard")
# A server is "late" after this many missed intervals and "offline" after OFFLINE many.
MONITOR_LATE_AFTER_INTERVALS = config("MONITOR_LATE_AFTER_INTERVALS", default=2, cast=int)
# 0: automatic, 3 missed intervals but at least 3 minutes, and never more than 6 intervals.
MONITOR_OFFLINE_AFTER_INTERVALS = config("MONITOR_OFFLINE_AFTER_INTERVALS", default=0, cast=int)
# Network jitter allowance added on top of the interval maths.
MONITOR_GRACE_SECONDS = config("MONITOR_GRACE_SECONDS", default=10, cast=int)
MONITOR_METRIC_RETENTION_DAYS = config("MONITOR_METRIC_RETENTION_DAYS", default=14, cast=int)
# Hourly server rollups and daily monitor uptime outlive raw samples: long charts, forecasts
# and 90-day uptime (~24 rows per server per day).
ROLLUP_RETENTION_DAYS = config("ROLLUP_RETENTION_DAYS", default=400, cast=int)
# Children's / staff devices: how long location history is kept.
DEVICE_LOCATION_DAYS = config("DEVICE_LOCATION_DAYS", default=30, cast=int)
# ...and how long their health history (CPU, memory, GPU, battery, disk) is kept.
DEVICE_METRICS_DAYS = config("DEVICE_METRICS_DAYS", default=30, cast=int)
# Screen time and websites (children's and staff computers with the agent): days kept.
DEVICE_ACTIVITY_DAYS = config("DEVICE_ACTIVITY_DAYS", default=30, cast=int)
# Adult-site list the agents' hosts-file blocking uses (hosts format; "" turns it off).
# Fetched at most daily by the relay process; the last good copy is kept if a fetch fails.
ADULT_BLOCKLIST_URL = config(
    "ADULT_BLOCKLIST_URL",
    default="https://raw.githubusercontent.com/StevenBlack/hosts/master/alternates/porn-only/hosts",
)
# Free city-level IP database ({month} = 2026-11) for computers that can't report a precise
# location. Fetched about monthly by the relay, looked up locally. "" turns it off.
DEVICE_GEOIP_URL = config(
    "DEVICE_GEOIP_URL",
    default="https://download.db-ip.com/free/dbip-city-lite-{month}.mmdb.gz",
)
# The device agent builds (device-agent/build.sh) the connect command installs: without
# them it can't connect a computer. When they're the ones next to the agent's source and Go
# is installed, they're rebuilt whenever the source is newer (apps/devices/agentbuild.py).
DEVICE_AGENT_SOURCE = BASE_DIR.parent / "device-agent"
DEVICE_AGENT_DIR = Path(config("DEVICE_AGENT_DIR", default=str(DEVICE_AGENT_SOURCE / "dist")))
DEVICE_AGENT_AUTOBUILD = config("DEVICE_AGENT_AUTOBUILD", default=True, cast=bool)
# The NexGuard phone app's Android build (an EAS .apk; `make phone-app-apk` puts it here).
# The phone pair page offers it as a direct download, newest file first.
PHONE_APP_DIR = Path(config("PHONE_APP_DIR", default=str(BASE_DIR.parent / "phone-app" / "dist")))
# iPhones can't install from a download: the TestFlight public link or the App Store page
# for NexGuard. Empty: the iPhone pair page has no install link.
IOS_APP_URL = config("IOS_APP_URL", default="")
# Map tiles for device locations ({z}/{x}/{y}). Empty: no maps, just coordinates and links.
MAP_TILE_URL = config("MAP_TILE_URL", default="https://tile.openstreetmap.org/{z}/{x}/{y}.png")
MAP_ATTRIBUTION = config("MAP_ATTRIBUTION", default="© OpenStreetMap contributors")
# Pending commands no agent picked up within this window expire instead of firing late —
# a deploy that runs an hour after someone clicked it is worse than one that never ran.
MONITOR_COMMAND_DELIVERY_SECONDS = config("MONITOR_COMMAND_DELIVERY_SECONDS", default=300, cast=int)
MONITOR_COMMAND_OUTPUT_LIMIT = config("MONITOR_COMMAND_OUTPUT_LIMIT", default=256 * 1024, cast=int)
# Health checks and webhooks may not reach private/loopback addresses unless you allow it
# (e.g. to monitor services on your LAN). Cloud metadata (link-local) is always blocked.
MONITOR_ALLOW_PRIVATE_TARGETS = config("MONITOR_ALLOW_PRIVATE_TARGETS", default=False, cast=bool)

# Browser SSH terminal (apps/operations/ssh.py). Private and loopback addresses only when
# allowed (SSH to your own LAN); cloud metadata never.
SSH_ALLOW_PRIVATE_TARGETS = config("SSH_ALLOW_PRIVATE_TARGETS", default=False, cast=bool)
SSH_IDLE_MINUTES = config("SSH_IDLE_MINUTES", default=30, cast=int)
SSH_MAX_SESSIONS = config("SSH_MAX_SESSIONS", default=6, cast=int)  # each holds a web thread
SSH_MAX_SESSIONS_PER_USER = 3
# Application health checks run concurrently from the relay process.
MONITOR_CHECK_WORKERS = config("MONITOR_CHECK_WORKERS", default=8, cast=int)
MONITOR_SWEEP_SECONDS = 15  # offline detection + command expiry, run by the relay bridge

ALERT_CPU_PERCENT = config("ALERT_CPU_PERCENT", default=90, cast=float)
ALERT_MEMORY_PERCENT = config("ALERT_MEMORY_PERCENT", default=90, cast=float)
ALERT_DISK_PERCENT = config("ALERT_DISK_PERCENT", default=90, cast=float)
# Security updates may wait this long before they alert.
ALERT_SECURITY_UPDATE_DAYS = config("ALERT_SECURITY_UPDATE_DAYS", default=7, cast=int)
# SSH sign-ins of servers that report them (`smctl security on`): days kept.
SERVER_LOGIN_DAYS = config("SERVER_LOGIN_DAYS", default=30, cast=int)
# Resolve only once the value drops this far below the threshold, so a value hovering at
# the line doesn't open and close an alert every heartbeat.
ALERT_HYSTERESIS_PERCENT = 5.0
# A paired device silent this long opens a "not reporting" alert (phones may legitimately
# go quiet for a while when the system saves battery, so not minutes).
DEVICE_OFFLINE_ALERT_HOURS = config("DEVICE_OFFLINE_ALERT_HOURS", default=4, cast=float)
# Computers and phones have their own marks: a laptop running flat out for a while, or with
# its memory well used, is normal. CPU and memory (computers only) count as an average over
# half an hour. Over 100 switches one off.
DEVICE_ALERT_CPU_PERCENT = config("DEVICE_ALERT_CPU_PERCENT", default=90, cast=float)
DEVICE_ALERT_MEMORY_PERCENT = config("DEVICE_ALERT_MEMORY_PERCENT", default=95, cast=float)
DEVICE_ALERT_STORAGE_PERCENT = config("DEVICE_ALERT_STORAGE_PERCENT", default=90, cast=float)
# CPU and memory alert on the average of the last N samples: one spike is not an incident.
ALERT_CPU_SAMPLES = 3
# Notifications are configured in the dashboard (Incidents → Notifications). If set, this
# base URL turns alert messages into links back here (e.g. your Tailscale or LAN address).
DASHBOARD_URL = config("DASHBOARD_URL", default="")

# ---------------------------------------------------------------------------#
# Security
# ---------------------------------------------------------------------------#


def _tile_origin(url: str) -> list[str]:
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    return [f"{parts.scheme}://{parts.netloc}"] if parts.netloc else []


# All JS/CSS is vendored under static/, so scripts need nothing beyond 'self'.
# Map tiles (MAP_TILE_URL) are the only outside images.
# Inline style attributes are allowed for meter widths; inline scripts are not.
SECURE_CSP = {
    "default-src": [CSP.SELF],
    "script-src": [CSP.SELF, CSP.NONCE],
    "style-src": [CSP.SELF, CSP.UNSAFE_INLINE],
    "img-src": [CSP.SELF, "data:", *_tile_origin(MAP_TILE_URL)],
    "connect-src": [CSP.SELF],
    "frame-ancestors": [CSP.NONE],
    "form-action": [CSP.SELF],
    "base-uri": [CSP.SELF],
}

# Secure by default: in production (DEBUG=False) cookies are HTTPS-only, HSTS is on and
# plain HTTP redirects to HTTPS. Serving over plain HTTP (a laptop, a trusted LAN) is an
# explicit choice: HTTPS=False. Then session cookies cross the network unencrypted, and
# Admins see a warning whenever the dashboard is opened from another machine that way.
HTTPS = config("HTTPS", default=not DEBUG, cast=bool)
X_FRAME_OPTIONS = "DENY"
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"
SECURE_CROSS_ORIGIN_OPENER_POLICY = "same-origin"
if HTTPS and not DEBUG:
    SECURE_SSL_REDIRECT = config("SECURE_SSL_REDIRECT", default=True, cast=bool)
    if TRUST_PROXY_HEADERS:
        # Only behind a proxy that OVERWRITES X-Forwarded-Proto; without one, any client
        # could claim "this is HTTPS" with a header.
        SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_HSTS_SECONDS = config("SECURE_HSTS_SECONDS", default=31536000, cast=int)
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    # Preload is a months-long, browser-shipped commitment for EVERY subdomain: opt in
    # deliberately via env. Silenced so `check --deploy` stays a hard gate for the rest.
    SECURE_HSTS_PRELOAD = config("SECURE_HSTS_PRELOAD", default=False, cast=bool)
    if not SECURE_HSTS_PRELOAD:
        SILENCED_SYSTEM_CHECKS = ["security.W021"]
    SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = True


# ---------------------------------------------------------------------------#
# Logging
# ---------------------------------------------------------------------------#

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"verbose": {"format": "{levelname} {asctime} {name} {message}", "style": "{"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "verbose"}},
    "loggers": {
        "django.security": {"handlers": ["console"], "level": "INFO", "propagate": False},
        **{
            n: {"handlers": ["console"], "level": "WARNING", "propagate": False}
            for n in ("urllib3",)
        },
    },
    "root": {"handlers": ["console"], "level": config("LOG_LEVEL", default="INFO")},
}
