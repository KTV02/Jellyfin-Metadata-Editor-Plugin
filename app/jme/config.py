"""Configuration from JME_* environment variables (no secrets in the environment)."""
from __future__ import annotations

import os
import urllib.parse
from dataclasses import dataclass, field

OPERATIONS = ("update", "identify", "refresh", "refresh_bulk", "image_upload",
              "image_remote", "image_delete", "revert")

DEFAULT_IMAGE_HOSTS = ("image.tmdb.org", "artworks.thetvdb.com", "assets.fanart.tv",
                       "m.media-amazon.com")


def _bool(name, default):
    raw = os.environ.get(name)
    if raw is None:
        return default
    if raw.lower() in ("1", "true", "yes", "on"):
        return True
    if raw.lower() in ("0", "false", "no", "off"):
        return False
    raise SystemExit(f"{name} must be true or false")


def _int(name, default, lo, hi):
    raw = os.environ.get(name)
    value = default if raw is None else int(raw)
    if not lo <= value <= hi:
        raise SystemExit(f"{name} must be between {lo} and {hi}")
    return value


def _list(name, default=()):
    raw = os.environ.get(name)
    if raw is None:
        return tuple(default)
    return tuple(v.strip() for v in raw.split(",") if v.strip())


@dataclass(frozen=True)
class Config:
    jellyfin_url: str
    api_key_file: str
    data_dir: str
    public_origin: str
    socket_path: str | None = None
    listen_host: str = "127.0.0.1"
    listen_port: int = 0
    jellyfin_public_url: str = ""
    require_tailscale_identity: bool = True
    trust_proxy_headers: bool = False
    session_idle_seconds: int = 3600
    session_absolute_seconds: int = 12 * 3600
    token_revalidate_seconds: int = 60
    review_required_operations: frozenset = field(default_factory=frozenset)
    protected_tags: tuple = ()
    bulk_max_episodes: int = 600
    bulk_cooldown_seconds: int = 600
    bulk_refuse_while_transcoding: bool = True
    upload_max_bytes: int = 15 * 1024 * 1024
    remote_image_hosts: tuple = DEFAULT_IMAGE_HOSTS
    audit_retention_days: int = 1095
    security_retention_days: int = 180
    artwork_history_max_bytes: int = 256 * 1024 * 1024
    max_connections: int = 24
    jellyfin_concurrency: int = 4
    login_min_seconds: float = 1.0

    @property
    def public_host(self) -> str:
        return urllib.parse.urlsplit(self.public_origin).netloc

    @classmethod
    def from_env(cls) -> "Config":
        origin = os.environ.get("JME_PUBLIC_ORIGIN", "").rstrip("/")
        parts = urllib.parse.urlsplit(origin)
        if parts.scheme != "https" or not parts.netloc or parts.path:
            raise SystemExit("JME_PUBLIC_ORIGIN must be the exact https origin, e.g. https://metadata.example.com")
        jf = os.environ.get("JME_JELLYFIN_URL", "").rstrip("/")
        if urllib.parse.urlsplit(jf).scheme not in ("http", "https"):
            raise SystemExit("JME_JELLYFIN_URL must be an http(s) URL")
        review = frozenset(_list("JME_REVIEW_REQUIRED_OPERATIONS"))
        unknown = review - set(OPERATIONS)
        if unknown:
            raise SystemExit("Unknown operations in JME_REVIEW_REQUIRED_OPERATIONS: " + ", ".join(sorted(unknown)))
        return cls(
            jellyfin_url=jf,
            api_key_file=os.environ.get("JME_API_KEY_FILE", "/run/secrets/jellyfin_api_key"),
            data_dir=os.environ.get("JME_DATA_DIR", "/data"),
            public_origin=origin,
            socket_path=os.environ.get("JME_SOCKET") or None,
            listen_host=os.environ.get("JME_LISTEN_HOST", "127.0.0.1"),
            listen_port=_int("JME_LISTEN_PORT", 0, 0, 65535),
            jellyfin_public_url=os.environ.get("JME_JELLYFIN_PUBLIC_URL", "").rstrip("/"),
            require_tailscale_identity=_bool("JME_REQUIRE_TAILSCALE_IDENTITY", True),
            trust_proxy_headers=_bool("JME_TRUST_PROXY_HEADERS", False),
            session_idle_seconds=_int("JME_SESSION_IDLE_SECONDS", 3600, 300, 86400),
            session_absolute_seconds=_int("JME_SESSION_ABSOLUTE_SECONDS", 43200, 600, 7 * 86400),
            token_revalidate_seconds=_int("JME_TOKEN_REVALIDATE_SECONDS", 60, 10, 3600),
            review_required_operations=review,
            protected_tags=_list("JME_PROTECTED_TAGS"),
            bulk_max_episodes=_int("JME_BULK_MAX_EPISODES", 600, 1, 20000),
            bulk_cooldown_seconds=_int("JME_BULK_COOLDOWN_SECONDS", 600, 0, 86400),
            bulk_refuse_while_transcoding=_bool("JME_BULK_REFUSE_WHILE_TRANSCODING", True),
            upload_max_bytes=_int("JME_UPLOAD_MAX_BYTES", 15 * 1024 * 1024, 65536, 50 * 1024 * 1024),
            remote_image_hosts=_list("JME_REMOTE_IMAGE_HOSTS", DEFAULT_IMAGE_HOSTS),
            audit_retention_days=_int("JME_AUDIT_RETENTION_DAYS", 1095, 30, 36500),
            security_retention_days=_int("JME_SECURITY_RETENTION_DAYS", 180, 7, 36500),
            artwork_history_max_bytes=_int("JME_ARTWORK_HISTORY_MAX_BYTES", 256 * 1024 * 1024, 0, 8 * 1024 ** 3),
            max_connections=_int("JME_MAX_CONNECTIONS", 24, 2, 256),
            jellyfin_concurrency=_int("JME_JELLYFIN_CONCURRENCY", 4, 1, 32),
        )

    def read_api_key(self) -> str:
        with open(self.api_key_file, encoding="ascii") as f:
            key = f.read().strip()
        if not key or len(key) > 200 or not key.isalnum():
            raise SystemExit("Jellyfin API key file is empty or malformed")
        return key
