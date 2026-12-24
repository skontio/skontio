"""Django settings for Skontio.

Every value can be overridden with a ``SKONTIO_*`` environment variable so the
same image runs unchanged on a laptop, in CI and on TrueNAS.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from django.utils.csp import CSP

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("SKONTIO_DATA_DIR", BASE_DIR.parent.parent / "var" / "data"))


def env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_list(name: str, default: str = "") -> list[str]:
    return [item.strip() for item in os.environ.get(name, default).split(",") if item.strip()]


def read_secret(name: str, default: str | None = None) -> str | None:
    """Read ``NAME`` or the file referenced by ``NAME_FILE`` (Docker secrets)."""
    file_path = os.environ.get(f"{name}_FILE")
    if file_path:
        return Path(file_path).read_text(encoding="utf-8").strip()
    return os.environ.get(name, default)


def database_from_url(url: str) -> dict:
    """Translate ``sqlite:///path`` or ``postgres://user:pw@host:port/db`` into Django settings."""
    parsed = urlparse(url)
    if parsed.scheme == "sqlite":
        path = unquote(parsed.path)
        if url.startswith("sqlite:////"):
            name = path
        else:
            name = str(DATA_DIR / path.lstrip("/")) if path.strip("/") else str(DATA_DIR / "skontio.sqlite3")
        Path(name).parent.mkdir(parents=True, exist_ok=True)
        return {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": name,
            "OPTIONS": {
                # BEGIN IMMEDIATE serialises writers; required for gap-free numbering.
                "transaction_mode": "IMMEDIATE",
                "timeout": 30,
                "init_command": (
                    "PRAGMA journal_mode=WAL;"
                    "PRAGMA synchronous=NORMAL;"
                    "PRAGMA foreign_keys=ON;"
                    "PRAGMA busy_timeout=30000;"
                ),
            },
            # File-based test DB: in-memory shared cache uses table locks that ignore busy_timeout.
            "TEST": {
                "NAME": os.environ.get("SKONTIO_TEST_SQLITE_NAME")
                or str(Path(tempfile.gettempdir()) / f"skontio-test-{os.getpid()}.sqlite3")
            },
        }
    if parsed.scheme in {"postgres", "postgresql"}:
        query = parse_qs(parsed.query)
        return {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": unquote(parsed.path.lstrip("/")),
            "USER": unquote(parsed.username or ""),
            "PASSWORD": unquote(parsed.password or ""),
            "HOST": parsed.hostname or "",
            "PORT": str(parsed.port or ""),
            "CONN_MAX_AGE": 60,
            # ?sslmode=require etc.; also passed to pg_dump/psql for backups
            "OPTIONS": {"sslmode": query["sslmode"][0]} if "sslmode" in query else {},
        }
    raise ValueError(f"Unsupported database URL scheme: {parsed.scheme!r}")


DEBUG = env_bool("SKONTIO_DEBUG", False)
_DEV_OR_TEST = DEBUG or bool(os.environ.get("PYTEST_VERSION"))
SECRET_KEY = read_secret("SKONTIO_SECRET_KEY") or ("insecure-dev-key" if _DEV_OR_TEST else None)
if not SECRET_KEY:
    raise RuntimeError("SKONTIO_SECRET_KEY (or SKONTIO_SECRET_KEY_FILE) must be set")

PUBLIC_URL = os.environ.get("SKONTIO_PUBLIC_URL", "http://localhost:8000").rstrip("/")
ALLOWED_HOSTS = env_list("SKONTIO_ALLOWED_HOSTS", urlparse(PUBLIC_URL).hostname or "localhost")
CSRF_TRUSTED_ORIGINS = [PUBLIC_URL]
TRUSTED_PROXIES = env_list("SKONTIO_TRUSTED_PROXIES")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "oauth2_provider",
    "skontio.core",
    "skontio.numbering",
    "skontio.archive",
    "skontio.documents",
    "skontio.taxstatus",
    "skontio.catalog",
    "skontio.crm",
    "skontio.payments",
    "skontio.accounts",
    "skontio.web",
    "skontio.mail",
    "skontio.inbox",
    "skontio.audit",
    "skontio.mcp",
    "skontio.attachments",
    "skontio.expenses",
    "skontio.dunning",
    "skontio.recurring",
    "skontio.banking",
    "skontio.accounting",
    "skontio.assistant",
    "skontio.timetracking",
]

MIDDLEWARE = [
    "skontio.core.health.HealthCheckMiddleware",  # first: answers before the ALLOWED_HOSTS check
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "skontio.core.nulbytes.NulByteMiddleware",  # PostgreSQL rejects U+0000 in text
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "django.middleware.csp.ContentSecurityPolicyMiddleware",
]

ROOT_URLCONF = "skontio.urls"
ASGI_APPLICATION = "skontio.asgi.application"

# Own look (docs/betrieb.md): theme.css and template overrides from this directory
THEME_DIR = Path(os.environ["SKONTIO_THEME_DIR"]) if os.environ.get("SKONTIO_THEME_DIR") else None

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [
            *([THEME_DIR / "templates"] if THEME_DIR and (THEME_DIR / "templates").is_dir() else []),
            BASE_DIR / "templates",
        ],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "skontio.web.support.roles",
            ],
        },
    },
]

DATABASES = {"default": database_from_url(os.environ.get("SKONTIO_DATABASE_URL", "sqlite:///skontio.sqlite3"))}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
# login and MCP rate limits must count across all web processes, not once per worker
CACHES = {
    "default": {
        "BACKEND": "skontio.core.cache.CounterFileCache",
        "LOCATION": str(DATA_DIR / "cache"),
        "OPTIONS": {"MAX_ENTRIES": 10_000},
    }
}

LANGUAGE_CODE = "de-de"
TIME_ZONE = os.environ.get("SKONTIO_TIME_ZONE", "Europe/Berlin")
USE_I18N = True
USE_TZ = True

ARCHIVE_DIR = Path(os.environ.get("SKONTIO_ARCHIVE_DIR", BASE_DIR.parent.parent / "var" / "archive"))
BACKUP_DIR = Path(os.environ.get("SKONTIO_BACKUP_DIR", BASE_DIR.parent.parent / "var" / "backups"))
BACKUP_KEEP = int(os.environ.get("SKONTIO_BACKUP_KEEP", "14"))
# daily jobs of the worker container (HH:MM local time, "off" disables)
WORKER_BACKUP_AT = os.environ.get("SKONTIO_BACKUP_AT", "02:30")
WORKER_RECURRING_AT = os.environ.get("SKONTIO_RECURRING_AT", "06:00")
# pg_dump/pg_restore/psql for Postgres backups; the image pins the client version here
PG_BIN_DIR = os.environ.get("SKONTIO_PG_BIN_DIR", "")

SMTP_BACKEND = "django.core.mail.backends.smtp.EmailBackend"


def mailers_from_env() -> dict:
    """Outgoing mail via your own SMTP server (Django 6.1 MAILERS; EMAIL_* settings are deprecated)."""
    backend = os.environ.get("SKONTIO_MAIL_BACKEND", SMTP_BACKEND)
    if backend != SMTP_BACKEND:  # e.g. console backend for development; takes no SMTP options
        return {"default": {"BACKEND": backend}}
    security = os.environ.get("SKONTIO_SMTP_SECURITY", "starttls")
    if security not in {"starttls", "ssl", "none"}:
        raise RuntimeError("SKONTIO_SMTP_SECURITY must be starttls, ssl or none")
    return {
        "default": {
            "BACKEND": SMTP_BACKEND,
            "OPTIONS": {
                "host": os.environ.get("SKONTIO_SMTP_HOST", ""),
                "port": int(os.environ.get("SKONTIO_SMTP_PORT", "465" if security == "ssl" else "587")),
                "username": os.environ.get("SKONTIO_SMTP_USER", ""),
                "password": read_secret("SKONTIO_SMTP_PASSWORD", "") or "",
                "use_tls": security == "starttls",
                "use_ssl": security == "ssl",
                "timeout": 30,
            },
        }
    }


MAILERS = mailers_from_env()


def receipt_mailbox_from_env() -> dict | None:
    """Beleg-Postfach: an own IMAP mailbox the worker reads; attachments go to the Belegeingang."""
    host = os.environ.get("SKONTIO_RECEIPT_IMAP_HOST", "").strip()
    if not host:
        return None
    security = os.environ.get("SKONTIO_RECEIPT_IMAP_SECURITY", "ssl")
    if security not in ("ssl", "starttls"):
        raise RuntimeError("SKONTIO_RECEIPT_IMAP_SECURITY must be ssl or starttls")
    company = os.environ.get("SKONTIO_RECEIPT_IMAP_COMPANY", "").strip()
    return {
        "host": host,
        "port": int(os.environ.get("SKONTIO_RECEIPT_IMAP_PORT", "993" if security == "ssl" else "143")),
        "security": security,
        "user": os.environ.get("SKONTIO_RECEIPT_IMAP_USER", ""),
        "password": read_secret("SKONTIO_RECEIPT_IMAP_PASSWORD", "") or "",
        "folder": os.environ.get("SKONTIO_RECEIPT_IMAP_FOLDER", "INBOX"),
        "done_folder": os.environ.get("SKONTIO_RECEIPT_IMAP_DONE_FOLDER", ""),
        "company": int(company) if company else None,
        "allowed_senders": [s.lower() for s in env_list("SKONTIO_RECEIPT_IMAP_ALLOWED_SENDERS")],
        "every_minutes": max(1, int(os.environ.get("SKONTIO_RECEIPT_IMAP_EVERY_MINUTES", "15"))),
    }


RECEIPT_MAILBOX = receipt_mailbox_from_env()  # read by the worker


def enable_banking_from_env() -> dict | None:
    """Kontoabruf über Enable Banking (PSD2): application ID and its private key (PEM file)."""
    app_id = os.environ.get("SKONTIO_ENABLEBANKING_APP_ID", "").strip()
    if not app_id:
        return None
    key_file = os.environ.get("SKONTIO_ENABLEBANKING_KEY_FILE", "")
    return {
        "app_id": app_id,
        "key_file": key_file,
        "api": os.environ.get("SKONTIO_ENABLEBANKING_API", "https://api.enablebanking.com").rstrip("/"),
        # PSD2 allows four unattended fetches per account and day
        "every_hours": max(6, int(os.environ.get("SKONTIO_ENABLEBANKING_EVERY_HOURS", "6"))),
        "days": min(180, max(1, int(os.environ.get("SKONTIO_ENABLEBANKING_DAYS", "180")))),
    }


ENABLE_BANKING = enable_banking_from_env()
# shown in the Belegeingang; the web container needs only this, not the IMAP access
RECEIPT_MAILBOX_ADDRESS = os.environ.get("SKONTIO_RECEIPT_IMAP_ADDRESS", "").strip()
DEFAULT_FROM_EMAIL = os.environ.get("SKONTIO_MAIL_FROM", "skontio@localhost")
SERVER_EMAIL = DEFAULT_FROM_EMAIL

STATIC_URL = "static/"
STATIC_ROOT = Path(os.environ.get("SKONTIO_STATIC_ROOT", BASE_DIR.parent.parent / "var" / "static"))

SESSION_COOKIE_SECURE = PUBLIC_URL.startswith("https://")
CSRF_COOKIE_SECURE = SESSION_COOKIE_SECURE
SESSION_COOKIE_HTTPONLY = True
# a stolen session cookie should not stay useful for two weeks (Django's default); a new login is one passkey tap
SESSION_COOKIE_AGE = int(os.environ.get("SKONTIO_SESSION_HOURS", "12")) * 3600
SESSION_COOKIE_SAMESITE = "Lax"
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"
X_FRAME_OPTIONS = "DENY"
# No inline scripts or styles; form-action must allow the IdP for RP-initiated logout redirects.
SECURE_CSP = {
    "default-src": [CSP.SELF],
    "img-src": [CSP.SELF, "data:"],
    "script-src": [CSP.SELF],
    "style-src": [CSP.SELF],
    "connect-src": [CSP.SELF],
    "frame-ancestors": [CSP.NONE],
    "base-uri": [CSP.SELF],
    "object-src": [CSP.NONE],
    "form-action": [CSP.SELF, *([os.environ["SKONTIO_OIDC_ISSUER"]] if os.environ.get("SKONTIO_OIDC_ISSUER") else [])],
}

# Skontio as OAuth 2.1 authorization server for /mcp (MCP authorization spec 2026-07-28).
MCP_SCOPES = {
    "catalog:read": "Leistungskatalog lesen",
    "catalog:write": "Leistungen anlegen und ändern",
    "customers:read": "Kunden suchen (gefilterte Felder)",
    "customers:write": "Kunden anlegen und ändern",
    "drafts:read": "Entwürfe prüfen und als Vorschau ansehen",
    "drafts:write": "Angebots- und Rechnungsentwürfe anlegen und ändern",
    "documents:read": "Rechnungen und offene Posten lesen",
    "reports:read": "Auswertungen lesen",
    "recurring:read": "Wiederkehrende Rechnungen und Ausgaben lesen",
    "recurring:write": "Wiederkehrende Rechnungen und Ausgaben anlegen, ändern und pausieren",
    "time:read": "Aufgaben und Zeiten lesen",
    "time:write": "Aufgaben notieren und Zeiten buchen",
}
# MCP privacy and abuse limits (plan §7.3): private customers pseudonymised unless switched off
MCP_PSEUDONYMISE_PERSONS = env_bool("SKONTIO_MCP_PSEUDONYMISE_PERSONS", True)
MCP_RATE_LIMIT_PER_MINUTE = int(os.environ.get("SKONTIO_MCP_RATE_LIMIT_PER_MINUTE", "120"))

# In-app assistant (plan §7.4): environment wins over the settings page
LLM_ENV = {
    "kind": os.environ.get("SKONTIO_LLM_PROVIDER", ""),
    "base_url": os.environ.get("SKONTIO_LLM_BASE_URL", ""),
    "model": os.environ.get("SKONTIO_LLM_MODEL", ""),
    "api_key": read_secret("SKONTIO_LLM_API_KEY") or "",
    "timeout": int(os.environ.get("SKONTIO_LLM_TIMEOUT", "300")),
}
ASSISTANT_SYNC = env_bool("SKONTIO_ASSISTANT_SYNC", False)  # tests: run inline instead of in a thread
MCP_ALLOWED_ORIGINS = env_list("SKONTIO_MCP_ALLOWED_ORIGINS")
OAUTH2_PROVIDER = {
    "SCOPES": MCP_SCOPES,
    "DEFAULT_SCOPES": ["catalog:read"],
    "PKCE_REQUIRED": True,
    "COMPLIANT_BCP_RFC9700_PKCE_METHOD": True,  # S256 only
    "REFRESH_TOKEN_REUSE_PROTECTION": True,  # a token used twice ends the whole family
    "ACCESS_TOKEN_EXPIRE_SECONDS": 900,
    "REFRESH_TOKEN_EXPIRE_SECONDS": 30 * 24 * 3600,
    "ROTATE_REFRESH_TOKEN": True,
    "AUTHORIZATION_CODE_EXPIRE_SECONDS": 60,
    "ALLOWED_REDIRECT_URI_SCHEMES": ["https", "http"],  # http only for loopback clients (RFC 8252)
    "COMPLIANT_BCP_RFC9700_TOKEN_STORAGE": True,  # store token hashes only
    "OIDC_ISS_ENDPOINT": PUBLIC_URL,
    "OAUTH2_PROTECTED_RESOURCE_IDENTIFIER": f"{PUBLIC_URL}/mcp",
    "OAUTH2_PROTECTED_RESOURCE_AUTHORIZATION_SERVERS": [PUBLIC_URL],
    "OAUTH2_PROTECTED_RESOURCE_NAME": "Skontio MCP",
    "RESOURCE_SERVER_TOKEN_RESOURCE_VALIDATOR": "skontio.mcp.auth.resource_matches_exactly",
    # Client ID Metadata Documents (MCP's recommended registration) only from allowlisted hosts;
    # Dynamic Client Registration stays off, other clients are registered with `skontio mcp_client`.
    "CIMD_ENABLED": env_bool("SKONTIO_MCP_CIMD", True),
    "CIMD_METADATA_FETCHER": "skontio.mcp.cimd.SkontioMetadataFetcher",
    "CIMD_REGISTRATION_PERMISSION_CLASSES": ("oauth2_provider.cimd.HostAllowlistCIMDPermission",),
    "CIMD_ALLOWED_HOSTS": env_list("SKONTIO_MCP_CIMD_HOSTS", "claude.ai,.claude.ai,claude.com,.claude.com"),
}

OIDC_ISSUER = os.environ.get("SKONTIO_OIDC_ISSUER", "")
OIDC_CLIENT_ID = os.environ.get("SKONTIO_OIDC_CLIENT_ID", "")
OIDC_CLIENT_SECRET = read_secret("SKONTIO_OIDC_CLIENT_SECRET", "")
OIDC_REQUIRED_GROUP = os.environ.get("SKONTIO_OIDC_REQUIRED_GROUP", "skontio")
OIDC_ADMIN_GROUP = os.environ.get("SKONTIO_OIDC_ADMIN_GROUP", "skontio-admin")
# Members may create customers, items and drafts, but never finalize, send, cancel or book money.
OIDC_DRAFTS_GROUP = os.environ.get("SKONTIO_OIDC_DRAFTS_GROUP", "skontio-entwurf")
# break-glass password login (plan §10): private networks only
LOCAL_LOGIN_NETWORKS = env_list(
    "SKONTIO_LOCAL_LOGIN_NETWORKS", "127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,::1/128,fc00::/7"
)
# Argon2id for local passwords; PBKDF2 stays to verify (and upgrade) existing hashes
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
]
# break-glass login needs a second factor (TOTP or recovery code) unless explicitly switched off
LOCAL_LOGIN_REQUIRE_2FA = env_bool("SKONTIO_LOCAL_LOGIN_REQUIRE_2FA", True)
LOGIN_URL = "/auth/login"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/"

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"plain": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "plain"}},
    "root": {"handlers": ["console"], "level": os.environ.get("SKONTIO_LOG_LEVEL", "INFO")},
    "loggers": {
        "weasyprint": {"level": "WARNING"},
        "fontTools": {"level": "WARNING"},
        "factur-x": {"level": "WARNING"},
    },
}
