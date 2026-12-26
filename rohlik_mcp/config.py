"""Configuration for the Rohlik MCP server.

Server-level settings come from the environment (:class:`ServerConfig`).
Shop credentials do **not** — they are supplied per request by the calling
client (see :mod:`rohlik_mcp.server`), so one server can serve many accounts,
on any Rohlík Group shop (see :func:`resolve_shop`).
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, replace
from http.cookies import CookieError

from rohlik_api import SITES, Site
from rohlik_api.session_auth import parse_session_cookie

DEFAULT_SITE = "cz"
DEFAULT_TIMEOUT = 30.0
DEFAULT_HOST = "0.0.0.0"  # bind all interfaces for containerised use
DEFAULT_PORT = 8000
DEFAULT_PATH = "/mcp/"
DEFAULT_CLIENT_TTL = 900.0  # 15 min, matching LibreChat's idle disconnect
DEFAULT_MAX_CLIENTS = 50
DEFAULT_INCLUDE_IMAGES = True

# A client in use is never reaped regardless of this value - the registry tracks
# that exactly - so this floor is only here to stop a pathologically small TTL
# from logging every account out between one tool call and the next.
MIN_CLIENT_TTL = 60.0

# Headers carrying the per-request credentials. ``get_http_headers`` lowercases
# header names, so these are compared in lowercase.
USERNAME_HEADER = "x-rohlik-username"
PASSWORD_HEADER = "x-rohlik-password"
# Alternative to the two above: the session cookie of a browser login (experimental).
SESSION_HEADER = "x-rohlik-session"
# Optional header choosing the shop for one request, e.g. ``de`` for Knuspr.de.
SITE_HEADER = "x-rohlik-site"

_SITE_CODES = ", ".join(SITES)


class InvalidSiteError(ValueError):
    """Raised for a shop code that is not in :data:`rohlik_api.SITES`."""


def _site_for_url(url: str) -> Site | None:
    """Return the shop whose own base URL ``url`` is (ignoring case and a trailing ``/``)."""
    normalised = url.strip().rstrip("/").lower()
    return next((site for site in SITES.values() if site.base_url == normalised), None)


def _lookup_site(code: str, source: str) -> Site:
    """Return the shop for ``code`` (case-insensitive), naming ``source`` on failure."""
    site = SITES.get(code.strip().lower())
    if site is None:
        raise InvalidSiteError(f"Unknown shop {code!r} in {source}; use one of: {_SITE_CODES}.")
    return site


_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


def _env_bool(name: str, default: bool) -> bool:
    """Read a boolean environment variable; empty or unset gives ``default``.

    Raises:
        ValueError: If the value is not one of the usual true/false spellings,
            so a typo fails at startup instead of silently picking a side.
    """
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise ValueError(f"{name} must be true or false, not {raw!r}.")


def _hash_parts(*parts: str) -> str:
    """Hash ``parts`` into one opaque key; the separator keeps them distinct."""
    digest = hashlib.sha256()
    for part in parts:
        digest.update(part.encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()


@dataclass(frozen=True, slots=True)
class Credentials:
    """One shop account's credentials, as supplied by a client."""

    username: str
    password: str

    def cache_key(self, base_url: str) -> str:
        """Return an opaque key identifying this account for client caching.

        The key covers the password as well as the username: keying on the
        username alone would hand an already authenticated session to anyone
        who supplied that username with *any* password. It is hashed so the
        plaintext never ends up in dict keys, reprs or logs.
        """
        return _hash_parts(self.username, self.password, base_url)

    def __repr__(self) -> str:  # pragma: no cover - trivial
        """Redact the password so an accidental log line cannot leak it."""
        return f"Credentials(username={self.username!r}, password=<redacted>)"


# A ``{{VARIABLE}}`` the MCP client left in place because the user has not set it.
_UNFILLED_PLACEHOLDER = re.compile(r"\{\{[^{}]*\}\}")


@dataclass(frozen=True, slots=True)
class SessionCookie:
    """The session cookie of a shop login made in a browser, as supplied by a client."""

    name: str
    value: str

    @classmethod
    def from_header(cls, header: str | None, shop: Site) -> SessionCookie | None:
        """Read the ``X-Rohlik-Session`` header; None when it is absent or not filled in.

        Accepts what a user may copy from a browser: the bare value, a
        ``name=value`` pair or a whole ``Cookie`` header.

        Raises:
            ValueError: If the header holds no usable session cookie. The
                message never contains the value.
        """
        text = (header or "").strip()
        if not text or _UNFILLED_PLACEHOLDER.fullmatch(text):
            return None
        # The shop's own cookie name is used here rather than left to rohlik-api,
        # which cannot tell the shop from a ``ROHLIK_BASE_URL`` pin.
        try:
            morsel = parse_session_cookie(text, shop.session_cookie)
        except CookieError:
            # Its message quotes the text, which may hold part of the cookie, so
            # the original error is not chained either.
            raise ValueError("The session cookie's name is not valid") from None
        return cls(name=morsel.key, value=morsel.value)

    def cache_key(self, base_url: str) -> str:
        """Return an opaque key identifying this session for client caching.

        The empty first part keeps it apart from every :class:`Credentials` key,
        as those start with a username.
        """
        return _hash_parts("", self.name, self.value, base_url)

    def __repr__(self) -> str:
        """Redact the value: it gives full access to the account."""
        return f"SessionCookie(name={self.name!r}, value=<redacted>)"


@dataclass(slots=True)
class ServerConfig:
    """Runtime configuration, sourced from environment variables."""

    site: str = DEFAULT_SITE
    # Pins every request to this URL (e.g. a proxy) instead of the shop's own.
    base_url_override: str | None = None
    timeout: float = DEFAULT_TIMEOUT
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    path: str = DEFAULT_PATH
    client_ttl: float = DEFAULT_CLIENT_TTL
    max_clients: int = DEFAULT_MAX_CLIENTS
    # Whether tool results carry product/recipe image URLs (``image`` fields).
    include_images: bool = DEFAULT_INCLUDE_IMAGES

    @classmethod
    def from_env(cls) -> ServerConfig:
        """Build a :class:`ServerConfig` from environment variables.

        All are optional; defaults are the module-level ``DEFAULT_*`` values.

            ROHLIK_SITE         (default shop: cz, de, at, hu or ro; default cz)
            ROHLIK_BASE_URL     (pins every request to this URL; unset by default.
                                 A shop's own URL, e.g. https://www.knuspr.de, is
                                 read as ROHLIK_SITE for that shop, not a pin)
            ROHLIK_TIMEOUT      (seconds, default 30)
            ROHLIK_MCP_HOST     (default 0.0.0.0)
            ROHLIK_MCP_PORT     (default 8000)
            ROHLIK_MCP_PATH     (default /mcp/)
            ROHLIK_CLIENT_TTL   (seconds an idle account client is kept, default 900,
                                 floored at 60)
            ROHLIK_MAX_CLIENTS  (max cached account clients, default 50)
            ROHLIK_INCLUDE_IMAGES (true/false: return image URLs of products
                                 and recipes, default true)

        Note there are no credential variables: credentials arrive per request.

        Raises:
            InvalidSiteError: If ``ROHLIK_SITE`` is not a known shop code, or
                ``ROHLIK_BASE_URL`` is another shop's own URL.
            ValueError: If a numeric or boolean variable cannot be parsed.
        """
        # Empty counts as unset, so a blank line in an env file is harmless.
        site_code = os.environ.get("ROHLIK_SITE", "").strip()
        site = _lookup_site(site_code or DEFAULT_SITE, "ROHLIK_SITE")
        base_url = os.environ.get("ROHLIK_BASE_URL", "").strip() or None
        if base_url is not None and (known := _site_for_url(base_url)) is not None:
            # Before ROHLIK_SITE existed, ROHLIK_BASE_URL was the only way to pick
            # a sister shop. Read such a value as the shop it names rather than
            # as a pin, so the shop's name and currency stay right and the
            # X-Rohlik-Site header keeps working.
            if site_code and known != site:
                raise InvalidSiteError(
                    f"ROHLIK_BASE_URL is {known.name}'s address but ROHLIK_SITE is "
                    f"{site.code!r}; set one of them."
                )
            site, base_url = known, None
        timeout = float(os.environ.get("ROHLIK_TIMEOUT", str(DEFAULT_TIMEOUT)))
        ttl = float(os.environ.get("ROHLIK_CLIENT_TTL", str(DEFAULT_CLIENT_TTL)))
        return cls(
            site=site.code,
            base_url_override=base_url,
            timeout=timeout,
            host=os.environ.get("ROHLIK_MCP_HOST", DEFAULT_HOST),
            port=int(os.environ.get("ROHLIK_MCP_PORT", str(DEFAULT_PORT))),
            path=os.environ.get("ROHLIK_MCP_PATH", DEFAULT_PATH),
            client_ttl=max(ttl, MIN_CLIENT_TTL),
            max_clients=max(1, int(os.environ.get("ROHLIK_MAX_CLIENTS", str(DEFAULT_MAX_CLIENTS)))),
            include_images=_env_bool("ROHLIK_INCLUDE_IMAGES", DEFAULT_INCLUDE_IMAGES),
        )


def resolve_shop(config: ServerConfig, requested: str | None) -> Site:
    """Return the shop one request talks to.

    Args:
        config: The server configuration (default shop, optional URL pin).
        requested: The ``X-Rohlik-Site`` header value, or None/empty if absent.

    Returns:
        The requested shop, else the server default. With ``ROHLIK_BASE_URL``
        set, the default shop with its URL replaced by the pinned one.

    Raises:
        InvalidSiteError: If ``requested`` is not a known shop code, or names a
            shop other than the default while the server is pinned to one URL
            (the request could not be honoured).
    """
    default = SITES[config.site]
    if not requested or not requested.strip():
        site = default
    else:
        site = _lookup_site(requested, f"the {SITE_HEADER} header")
    if config.base_url_override is None:
        return site
    if site != default:
        raise InvalidSiteError(
            f"This server is pinned to {config.base_url_override} by ROHLIK_BASE_URL, "
            f"so it cannot serve {site.name}; remove the {SITE_HEADER} header."
        )
    # ``replace`` keeps every other field (currency, timezone, image CDN), so a
    # field added to ``Site`` later is carried over too.
    return replace(site, base_url=config.base_url_override)
