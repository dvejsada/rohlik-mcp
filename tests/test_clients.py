"""Tests for per-account credential handling and client caching.

These exercise the registry in :mod:`rohlik_mcp.server` with a stub API client,
so no network access or real credentials are involved.
"""

import asyncio
import contextlib
import traceback

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from fastmcp.exceptions import ToolError
from rohlik_api import (
    SITES,
    APIRequestFailedError,
    InvalidCredentialsError,
    LoginBlockedError,
    RohlikAPI,
    SessionExpiredError,
)

from rohlik_mcp import server
from rohlik_mcp.config import (
    PASSWORD_HEADER,
    SESSION_HEADER,
    SITE_HEADER,
    USERNAME_HEADER,
    Credentials,
    ServerConfig,
    SessionCookie,
)


class FakeAPI:
    """Stand-in for RohlikAPI that records logins and closes."""

    # Credentials whose login should fail, shared across instances.
    invalid: set[tuple[str, str]] = set()
    # Premium payload per username in the login response (absent: no membership).
    premium: dict[str, dict] = {}
    # Error the next sign-ins raise, whatever the credentials.
    failure: Exception | None = None

    def __init__(self, username, password, base_url, timeout, auto_login):
        self.username = username
        self.password = password
        self.base_url = base_url
        self.timeout = timeout
        self.auto_login = auto_login
        self.is_logged_in = False
        self.login_calls = 0
        self.closed = False
        self.cookie = None

    @classmethod
    def from_session_cookie(cls, cookie, base_url, timeout, auto_login, session):
        client = cls(None, None, base_url, timeout, auto_login)
        client.cookie = cookie
        return client

    async def login(self):
        self.login_calls += 1
        # Yield control, so an unsynchronised caller would interleave here.
        await asyncio.sleep(0.01)
        if FakeAPI.failure is not None:
            # Like the library: an ended session resets the state, a failed check does not.
            if isinstance(FakeAPI.failure, SessionExpiredError):
                self.is_logged_in = False
            raise FakeAPI.failure
        if (self.username, self.password) in FakeAPI.invalid:
            raise InvalidCredentialsError("Invalid credentials")
        self.is_logged_in = True
        return {"data": {"user": {"premium": FakeAPI.premium.get(self.username)}}}

    async def close(self):
        self.closed = True
        self.is_logged_in = False


@pytest.fixture(autouse=True)
def registry(monkeypatch):
    """Give each test an empty registry, a stub API client and no real headers."""
    monkeypatch.setattr(server, "RohlikAPI", FakeAPI)
    monkeypatch.setattr(server, "_clients", server.OrderedDict())
    monkeypatch.setattr(server, "_pending_closes", set())
    monkeypatch.setattr(FakeAPI, "invalid", set())
    monkeypatch.setattr(FakeAPI, "premium", {})
    monkeypatch.setattr(FakeAPI, "failure", None)
    # Shop settings come from a clean environment, not the developer's shell.
    monkeypatch.delenv("ROHLIK_SITE", raising=False)
    monkeypatch.delenv("ROHLIK_BASE_URL", raising=False)
    server.get_config.cache_clear()
    yield server._clients
    server.get_config.cache_clear()


@pytest.fixture
def headers(monkeypatch):
    """Control what ``get_http_headers`` returns for the 'current request'."""
    current: dict[str, str] = {}
    monkeypatch.setattr(server, "get_http_headers", lambda: dict(current))

    def _set(username=None, password=None, site=None, session=None):
        current.clear()
        if username is not None:
            current[USERNAME_HEADER] = username
        if password is not None:
            current[PASSWORD_HEADER] = password
        if site is not None:
            current[SITE_HEADER] = site
        if session is not None:
            current[SESSION_HEADER] = session

    return _set


@contextlib.contextmanager
def lease():
    """Stand in for ClientLeaseMiddleware around a simulated tool call."""
    leased: list = []
    token = server._leased.set(leased)
    try:
        yield leased
    finally:
        server._leased.reset(token)
        for entry in leased:
            entry.in_flight -= 1


async def _drain_background_closes():
    """Wait for the fire-and-forget close tasks eviction schedules."""
    while server._pending_closes:
        await asyncio.gather(*list(server._pending_closes), return_exceptions=True)


class TestReadCredentials:
    def test_reads_both_headers(self, headers):
        headers("user@example.com", "secret")

        credentials = server.read_credentials(SITES["cz"])

        assert credentials.username == "user@example.com"
        assert credentials.password == "secret"

    def test_strips_whitespace_around_the_username(self, headers):
        headers("  user@example.com  ", "  secret  ")

        credentials = server.read_credentials(SITES["cz"])

        assert credentials.username == "user@example.com"
        # The password is taken verbatim - whitespace may be part of it.
        assert credentials.password == "  secret  "

    @pytest.mark.parametrize(
        ("username", "password"),
        [(None, "secret"), ("user@example.com", None), (None, None), ("", "secret")],
    )
    def test_missing_credentials_raise_an_actionable_error(self, headers, username, password):
        headers(username, password)

        with pytest.raises(ToolError, match=USERNAME_HEADER):
            server.read_credentials(SITES["cz"])

    def test_no_http_request_reports_missing_credentials(self, monkeypatch):
        """Over stdio there are no headers, so there is nothing to fall back to."""
        monkeypatch.setattr(server, "get_http_headers", dict)

        with pytest.raises(ToolError, match="No shop login credentials"):
            server.read_credentials(SITES["cz"])

    def test_session_cookie_replaces_username_and_password(self, headers):
        headers(session="abc123")

        assert server.read_credentials(SITES["cz"]) == SessionCookie("PHPSESSION", "abc123")

    def test_session_cookie_wins_over_a_password(self, headers):
        headers("user@example.com", "secret", session="abc123")

        assert isinstance(server.read_credentials(SITES["cz"]), SessionCookie)

    @pytest.mark.parametrize("session", ["", "  ", "{{ROHLIK_SESSION}}"])
    def test_an_unfilled_session_header_is_ignored(self, headers, session):
        """Clients may send an optional setting the user left empty."""
        headers("user@example.com", "secret", session=session)

        assert server.read_credentials(SITES["cz"]) == Credentials("user@example.com", "secret")

    def test_an_unusable_session_cookie_is_reported_without_its_value(self, headers):
        headers("user@example.com", "secret", session="foo=topsecret; bar=1")

        with pytest.raises(ToolError, match=SESSION_HEADER) as err:
            server.read_credentials(SITES["cz"])
        assert "topsecret" not in str(err.value)

    @pytest.mark.parametrize("session", ["PHPSESSION: top=secret", "PHPSESSION topsecret=="])
    def test_a_malformed_cookie_name_is_reported_without_its_text(self, headers, session):
        """http.cookies quotes the bad name in an error that is not a ValueError."""
        headers(session=session)

        with pytest.raises(ToolError, match=f"{SESSION_HEADER} header is not usable") as err:
            server.read_credentials(SITES["cz"])
        # The whole chain, as a server log would print it.
        chain = "".join(traceback.format_exception(err.value))
        assert "Illegal key" not in chain
        assert "top" not in str(err.value)


class TestGetClient:
    async def test_logs_in_once_and_caches_the_client(self, headers, registry):
        headers("user@example.com", "secret")

        first = await server.get_client()
        second = await server.get_client()

        assert first is second
        assert first.login_calls == 1
        assert len(registry) == 1

    async def test_passes_credentials_and_config_to_the_client(self, headers, monkeypatch):
        monkeypatch.setenv("ROHLIK_BASE_URL", "https://example.test")
        monkeypatch.setenv("ROHLIK_TIMEOUT", "12")
        server.get_config.cache_clear()
        headers("user@example.com", "secret")

        client = await server.get_client()

        assert (client.username, client.password) == ("user@example.com", "secret")
        assert client.base_url == "https://example.test"
        assert client.timeout == 12.0
        assert client.auto_login is False

    async def test_defaults_to_rohlik_cz(self, headers, monkeypatch):
        headers("user@example.com", "secret")

        assert (await server.get_client()).base_url == "https://www.rohlik.cz"

    async def test_site_header_picks_the_shop(self, headers, monkeypatch):
        monkeypatch.delenv("ROHLIK_BASE_URL", raising=False)
        headers("user@example.com", "secret", site="de")

        assert (await server.get_client()).base_url == "https://www.knuspr.de"

    async def test_one_login_on_two_shops_gets_two_sessions(self, headers, registry, monkeypatch):
        """The same email on Rohlik.cz and Knuspr.de are different accounts."""
        monkeypatch.delenv("ROHLIK_BASE_URL", raising=False)
        headers("user@example.com", "secret", site="cz")
        cz = await server.get_client()
        headers("user@example.com", "secret", site="de")
        de = await server.get_client()

        assert cz is not de
        assert len(registry) == 2

    async def test_unknown_site_header_is_an_actionable_error(self, headers, registry):
        headers("user@example.com", "secret", site="uk")

        with pytest.raises(ToolError, match="x-rohlik-site"):
            await server.get_client()
        assert len(registry) == 0

    async def test_login_failure_names_the_shop(self, headers, monkeypatch):
        monkeypatch.delenv("ROHLIK_BASE_URL", raising=False)
        FakeAPI.invalid.add(("user@example.com", "wrong"))
        headers("user@example.com", "wrong", site="at")

        with pytest.raises(ToolError, match="Gurkerl.at login failed"):
            await server.get_client()

    async def test_pinned_url_is_used_and_keys_the_cache(self, headers, registry, monkeypatch):
        monkeypatch.setenv("ROHLIK_BASE_URL", "https://proxy.test")
        headers("user@example.com", "secret")

        client = await server.get_client()

        assert client.base_url == "https://proxy.test"
        (key,) = registry
        assert key == server.Credentials("user@example.com", "secret").cache_key(
            "https://proxy.test"
        )

    async def test_pinned_url_refuses_another_shop(self, headers, registry, monkeypatch):
        monkeypatch.setenv("ROHLIK_BASE_URL", "https://proxy.test")
        headers("user@example.com", "secret", site="de")

        with pytest.raises(ToolError, match="pinned to https://proxy.test"):
            await server.get_client()
        assert len(registry) == 0

    async def test_legacy_shop_url_selects_that_shop(self, headers, registry, monkeypatch):
        """ROHLIK_BASE_URL=https://www.knuspr.de predates ROHLIK_SITE and must keep working."""
        monkeypatch.setenv("ROHLIK_BASE_URL", "https://www.knuspr.de/")
        headers("user@example.com", "secret")
        assert (await server.get_client()).base_url == "https://www.knuspr.de"

        # Not a pin: other shops stay reachable through the header.
        headers("user@example.com", "secret", site="cz")
        assert (await server.get_client()).base_url == "https://www.rohlik.cz"

    async def test_concurrent_first_calls_share_one_login(self, headers, registry):
        """A fanned-out tool must not fire one login per in-flight coroutine."""
        headers("user@example.com", "secret")

        clients = await asyncio.gather(*(server.get_client() for _ in range(10)))

        assert len({id(c) for c in clients}) == 1
        assert clients[0].login_calls == 1

    async def test_different_users_get_separate_clients(self, headers, registry):
        headers("a@example.com", "secret")
        first = await server.get_client()
        headers("b@example.com", "secret")
        second = await server.get_client()

        assert first is not second
        assert len(registry) == 2

    async def test_a_wrong_password_does_not_reuse_the_session(self, headers, registry):
        """Keying on the username alone would hand out an authenticated session."""
        headers("user@example.com", "secret")
        legitimate = await server.get_client()

        headers("user@example.com", "guess")
        other = await server.get_client()

        assert other is not legitimate
        assert len(registry) == 2

    async def test_a_changed_password_starts_a_fresh_session(self, headers, registry):
        headers("user@example.com", "old")
        await server.get_client()

        headers("user@example.com", "new")
        client = await server.get_client()

        assert client.password == "new"
        assert client.login_calls == 1

    async def test_login_failure_raises_and_drops_the_entry(self, headers, registry):
        FakeAPI.invalid.add(("user@example.com", "wrong"))
        headers("user@example.com", "wrong")

        with pytest.raises(ToolError, match="Invalid credentials"):
            await server.get_client()

        # Nothing cached, so correcting the password is not shadowed by a
        # client that can never log in.
        assert not registry
        await _drain_background_closes()

    async def test_missing_credentials_create_no_client(self, headers, registry):
        headers(None, None)

        with pytest.raises(ToolError):
            await server.get_client()

        assert not registry


class TestBrowserSession:
    async def test_checks_the_session_once_and_caches_the_client(self, headers, registry):
        headers(session="abc123")

        first = await server.get_client()
        second = await server.get_client()

        assert first is second
        assert first.cookie == "PHPSESSION=abc123"
        assert first.login_calls == 1
        assert first.auto_login is False

    async def test_the_same_cookie_copied_differently_is_one_session(self, headers, registry):
        for text in ("abc123", "PHPSESSION=abc123", "Cookie: x=1; PHPSESSION=abc123; y=2"):
            headers(session=text)
            await server.get_client()

        assert len(registry) == 1

    async def test_uses_the_shop_s_cookie_name_even_when_pinned(self, headers, monkeypatch):
        monkeypatch.setenv("ROHLIK_SITE", "de")
        monkeypatch.setenv("ROHLIK_BASE_URL", "https://proxy.test")
        headers(session="abc123")

        client = await server.get_client()

        assert client.cookie == "PHPSESSION_de-production=abc123"
        assert client.base_url == "https://proxy.test"

    @pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
    async def test_the_cookie_is_sent_to_a_pinned_ip_address(
        self, headers, registry, monkeypatch, host
    ):
        """With the real library: aiohttp drops cookies for IP addresses by default."""

        async def account(request):
            ok = request.cookies.get("PHPSESSION") == "abc123"
            return web.json_response({"data": {"user": {"id": 1} if ok else None}})

        app = web.Application()
        app.router.add_get("/services/frontend-service/user", account)
        async with TestServer(app) as shop:
            monkeypatch.setattr(server, "RohlikAPI", RohlikAPI)
            monkeypatch.setenv("ROHLIK_BASE_URL", f"http://{host}:{shop.port}")
            server.get_config.cache_clear()
            headers(session="abc123")

            client = await server.get_client()
            http_session = client.session

            assert client.user_id == 1
            await server._close_all_clients()
            assert http_session.closed

    async def test_is_checked_again_after_the_interval(self, headers, registry):
        headers(session="abc123")
        client = await server.get_client()
        next(iter(registry.values())).checked_at -= server._SESSION_CHECK_INTERVAL

        await server.get_client()
        await server.get_client()

        assert client.login_calls == 2

    async def test_a_password_login_is_not_checked_again(self, headers, registry):
        headers("user@example.com", "secret")
        client = await server.get_client()
        next(iter(registry.values())).checked_at -= 10_000

        await server.get_client()

        assert client.login_calls == 1

    async def test_an_ended_session_says_what_to_do_and_is_dropped(self, headers, registry):
        headers(session="abc123")
        await server.get_client()
        next(iter(registry.values())).checked_at -= server._SESSION_CHECK_INTERVAL
        FakeAPI.failure = SessionExpiredError("The session is not logged in.")

        for _ in range(2):
            with pytest.raises(ToolError, match=f"new session cookie in the {SESSION_HEADER}"):
                await server.get_client()

        assert not registry
        await _drain_background_closes()

    async def test_a_failed_check_keeps_the_client(self, headers, registry):
        """The shop being unreachable says nothing about the session."""
        headers(session="abc123")
        client = await server.get_client()
        next(iter(registry.values())).checked_at -= server._SESSION_CHECK_INTERVAL
        FakeAPI.failure = APIRequestFailedError("Could not check the session")

        with pytest.raises(ToolError, match="Could not check the session"):
            await server.get_client()

        FakeAPI.failure = None
        assert await server.get_client() is client
        assert not client.closed

    async def test_a_blocked_password_login_points_to_the_session(self, headers, registry):
        FakeAPI.failure = LoginBlockedError("The shop refused the login: turnstile")
        headers("user@example.com", "secret")

        with pytest.raises(ToolError, match=f"turnstile.*{SESSION_HEADER}"):
            await server.get_client()

        await _drain_background_closes()


class TestEviction:
    async def test_lru_eviction_closes_the_oldest_idle_client(self, headers, monkeypatch, registry):
        monkeypatch.setenv("ROHLIK_MAX_CLIENTS", "2")
        server.get_config.cache_clear()

        headers("a@example.com", "secret")
        oldest = await server.get_client()
        headers("b@example.com", "secret")
        await server.get_client()
        # Touching 'a' makes 'b' the least recently used.
        headers("a@example.com", "secret")
        await server.get_client()
        headers("c@example.com", "secret")
        await server.get_client()
        await _drain_background_closes()

        assert len(registry) == 2
        assert not oldest.closed
        assert [e.client.username for e in registry.values()] == ["a@example.com", "c@example.com"]

    async def test_a_leased_client_is_never_evicted(self, headers, monkeypatch, registry):
        """Closing a session mid-call would fail it, so the cap yields instead."""
        monkeypatch.setenv("ROHLIK_MAX_CLIENTS", "1")
        server.get_config.cache_clear()

        with lease():
            headers("a@example.com", "secret")
            busy = await server.get_client()
            # A second account arrives while the first call is still running.
            headers("b@example.com", "secret")
            await server.get_client()
            await _drain_background_closes()

            assert len(registry) == 2
            assert not busy.closed

    async def test_a_released_client_becomes_evictable(self, headers, monkeypatch, registry):
        monkeypatch.setenv("ROHLIK_MAX_CLIENTS", "1")
        server.get_config.cache_clear()

        with lease():
            headers("a@example.com", "secret")
            done = await server.get_client()
        # The lease is released, so the next arrival may now evict it.
        headers("b@example.com", "secret")
        await server.get_client()
        await _drain_background_closes()

        assert done.closed
        assert [e.client.username for e in registry.values()] == ["b@example.com"]

    async def test_the_lease_is_released_even_when_the_tool_raises(self, headers, registry):
        headers("a@example.com", "secret")
        entry_holder: list = []
        with contextlib.suppress(RuntimeError):
            with lease() as leased:
                await server.get_client()
                entry_holder.extend(leased)
                raise RuntimeError("tool blew up")

        assert entry_holder[0].in_flight == 0

    async def test_one_call_leasing_twice_counts_once(self, headers, registry):
        """Tools may resolve the client more than once; the lease must not leak."""
        headers("a@example.com", "secret")
        with lease() as leased:
            await server.get_client()
            await server.get_client()
            assert len(leased) == 1
            assert leased[0].in_flight == 1

        assert leased[0].in_flight == 0

    async def test_reaper_closes_idle_clients_only(self, headers, registry):
        headers("idle@example.com", "secret")
        idle = await server.get_client()
        headers("fresh@example.com", "secret")
        fresh = await server.get_client()
        # Age the first entry past the TTL.
        next(iter(registry.values())).last_used -= 120

        closed = await server._reap_once(ServerConfig(client_ttl=60.0))

        assert closed == 1
        assert idle.closed
        assert not fresh.closed
        assert [e.client.username for e in registry.values()] == ["fresh@example.com"]

    async def test_reaper_spares_a_leased_client_however_old(self, headers, registry):
        """A long call looks idle - it is only touched when the client is taken."""
        with lease():
            headers("slow@example.com", "secret")
            slow = await server.get_client()
            next(iter(registry.values())).last_used -= 10_000

            closed = await server._reap_once(ServerConfig(client_ttl=60.0))

            assert closed == 0
            assert not slow.closed
            assert len(registry) == 1

    async def test_close_all_clients_empties_the_registry(self, headers, registry):
        headers("a@example.com", "secret")
        first = await server.get_client()
        headers("b@example.com", "secret")
        second = await server.get_client()

        await server._close_all_clients()

        assert not registry
        assert first.closed and second.closed


class TestPremiumMembership:
    async def test_login_records_membership_per_account(self, headers, registry):
        FakeAPI.premium["member@example.com"] = {"active": True}

        headers("member@example.com", "pw")
        member = await server.get_client()
        headers("plain@example.com", "pw")
        plain = await server.get_client()

        assert server._premium_member(member) is True
        assert server._premium_member(plain) is False

    def test_unknown_client_is_unknown(self):
        assert server._premium_member(object()) is None
